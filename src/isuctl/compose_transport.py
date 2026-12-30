"""Docker Compose transport for the laptop loop.

SSH+Ansible stays the contest path. This module runs only when isucon.toml
has a ``[compose]`` table. Containers are reached with ``docker compose exec``
and ``docker compose cp`` (logs on stderr use ``docker compose logs``).
"""

from __future__ import annotations

import fnmatch
import importlib.resources
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from isuctl.bench_result import record_bench_result
from isuctl.build_id import resolve_build_id
from isuctl.config import (
    ComposeConfig,
    Host,
    IsuconConfig,
    load_config,
    save_config,
)
from isuctl.hostsutil import primary_host
from isuctl.log_sources import (
    SLOW_LOG_NAMES,
    _is_glob,
    _newest_match_script,
    access_candidates,
    host_log_path,
    log_hosts,
    require_distinct_host_dirs,
    slow_candidates,
)
from isuctl.paths import mark_ready, out_dir, refuse_if_local_work
from isuctl.probe import interpret_probe_stdout
from isuctl.remote import RemoteError
from isuctl.snapshot_tar import snapshot_name, snapshot_remote_command

# Same names sync-down drops on the SSH path.
SYNC_EXCLUDES = (
    ".git",
    "__pycache__",
    "node_modules",
    "vendor",
    "*.log",
    ".venv",
    "venv",
    "tmp",
)

# Build manifests and implementation files. SQL, shell, and static assets
# alone are auxiliary: a runtime image that has only those falls back to
# project_dir/source_dest. JS counts as Node source unless it sits only
# under static asset directories.
_MANIFEST_KINDS = {
    "go.mod": "go",
    "go.sum": "go",
    "package.json": "node",
    "package-lock.json": "node",
    "composer.json": "php",
    "composer.lock": "php",
    "Gemfile": "ruby",
    "Gemfile.lock": "ruby",
    "Cargo.toml": "rust",
    "Cargo.lock": "rust",
    "pyproject.toml": "python",
    "requirements.txt": "python",
    "Pipfile": "python",
    "setup.py": "python",
    "setup.cfg": "python",
    "pom.xml": "java",
    "build.gradle": "java",
    "build.gradle.kts": "java",
    "mix.exs": "elixir",
}
_IMPL_SUFFIX_KINDS = {
    ".go": "go",
    ".py": "python",
    ".rb": "ruby",
    ".php": "php",
    ".rs": "rust",
    ".java": "java",
    ".kt": "java",
    ".c": "native",
    ".cc": "native",
    ".cpp": "native",
    ".h": "native",
    ".hpp": "native",
    ".cs": "dotnet",
    ".ex": "elixir",
    ".exs": "elixir",
    ".erl": "erlang",
    ".ts": "node",
    ".tsx": "node",
    ".jsx": "node",
}
_JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs"})
_ASSET_DIR_NAMES = frozenset({"static", "public", "assets", "www", "dist"})
_SECRET_KEY_NAMES = frozenset({"id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"})
_READY_MARKER_NAME = ".isucon-ready"

COMPOSE_PROBE = """APP_DIR=""
for d in /home/isucon/webapp /home/isucon/isunum /home/isucon /src /app; do
  if [ -d "$d" ]; then APP_DIR="$d"; break; fi
done
printf '%s\\n' "$APP_DIR"
if command -v nginx >/dev/null 2>&1; then printf 'active\\n'; else printf 'inactive\\n'; fi
if command -v mysqld >/dev/null 2>&1 || command -v mariadbd >/dev/null 2>&1; then printf 'active\\n'; else printf 'inactive\\n'; fi
if command -v apache2 >/dev/null 2>&1 || command -v httpd >/dev/null 2>&1; then printf 'active\\n'; else printf 'inactive\\n'; fi
if command -v postgres >/dev/null 2>&1; then printf 'active\\n'; else printf 'inactive\\n'; fi
"""

_DETECT_WEB = (
    "if command -v nginx >/dev/null 2>&1; then echo nginx; "
    "elif command -v apache2 >/dev/null 2>&1 || command -v httpd >/dev/null 2>&1; "
    "then echo apache; else echo none; fi"
)
_DETECT_DB = (
    "if command -v mysqld >/dev/null 2>&1 || command -v mariadbd >/dev/null 2>&1; "
    "then echo mysql; "
    "elif command -v postgres >/dev/null 2>&1; then echo postgres; "
    "else echo none; fi"
)
_HTTP_PROBE = """url=$1
if command -v curl >/dev/null 2>&1; then
  curl -sS -o /dev/null -w '%{http_code}' --max-time 3 "$url" || echo fail
elif command -v wget >/dev/null 2>&1; then
  wget -q -O /dev/null --timeout=3 "$url" && echo 200 || echo fail
else
  echo skip
fi
"""
_URL_RE = re.compile(r"^https?://[A-Za-z0-9_.:/-]+$")
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_TIME_DIVISOR = {"ms": 1000.0, "us": 1_000_000.0}


def resolve_project_dir(compose: ComposeConfig, config_path: Path) -> Path:
    """``project_dir`` is relative to the config file unless absolute."""
    raw = Path(compose.project_dir).expanduser()
    if raw.is_absolute():
        return raw
    return (config_path.parent / raw).resolve()


def ensure_compose_config(config: IsuconConfig) -> ComposeConfig:
    if config.compose is None:
        raise ValueError("compose transport には [compose] が必要です")
    if not config.hosts:
        raise ValueError("config にホストが1つ以上必要です")
    explicit_ssh = [host.name for host in config.hosts if host.transport == "ssh"]
    if explicit_ssh:
        raise ValueError(
            "compose 設定と transport=ssh が混在しています: " + ", ".join(explicit_ssh)
        )
    missing = [host.name for host in config.hosts if not host.service]
    if missing:
        raise ValueError(
            "compose の host には service が必要です: " + ", ".join(missing)
        )
    return config.compose


def convert_ltsv_request_time(text: str, unit: str) -> str:
    """Rewrite ``request_time`` into seconds for alp."""
    if unit == "s":
        return text
    divisor = _TIME_DIVISOR.get(unit)
    if divisor is None:
        raise ValueError(f"access_time_unit が不正です: {unit}")
    ends_nl = text.endswith("\n")
    rewritten_lines: list[str] = []
    for line in text.splitlines():
        fields: list[str] = []
        for field in line.split("\t"):
            prefix = "request_time:"
            if field.startswith(prefix):
                raw = field[len(prefix) :]
                try:
                    seconds = float(raw) / divisor
                except ValueError:
                    fields.append(field)
                else:
                    fields.append(f"{prefix}{seconds:.6f}")
            else:
                fields.append(field)
        rewritten_lines.append("\t".join(fields))
    body = "\n".join(rewritten_lines)
    if ends_nl and body:
        body += "\n"
    return body


def parse_running_services(stdout: str) -> set[str]:
    """Service names whose ``docker compose ps --format json`` row is running."""
    text = stdout.strip()
    if not text:
        return set()
    try:
        if text.startswith("["):
            rows = json.loads(text)
        else:
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    except json.JSONDecodeError as exc:
        raise RemoteError(f"docker compose ps の JSON を読めません: {exc}") from exc
    if not isinstance(rows, list):
        raise RemoteError("docker compose ps の JSON が配列ではありません")
    running: set[str] = set()
    for row in rows:
        if isinstance(row, dict) and _row_running(row):
            service = str(row.get("Service") or "")
            if service:
                running.add(service)
    return running


def _row_running(row: dict[str, object]) -> bool:
    state = str(row.get("State") or "").lower()
    status = str(row.get("Status") or "").lower()
    return state.startswith("running") or status.startswith("up")


def _docker_run(
    args: list[str],
    *,
    input_text: str | None = None,
    capture: bool = True,
    echo: bool = False,
) -> subprocess.CompletedProcess[str]:
    try:
        if echo:
            return _docker_run_echo(args, input_text=input_text)
        if capture:
            return subprocess.run(
                args,
                text=True,
                capture_output=True,
                check=False,
                input=input_text,
            )
        return subprocess.run(args, text=True, check=False, input=input_text)
    except FileNotFoundError as exc:
        raise RemoteError(
            "docker が PATH にありません。Docker Compose v2 (`docker compose`) が必要です。"
        ) from exc


def _docker_run_echo(
    args: list[str], *, input_text: str | None
) -> subprocess.CompletedProcess[str]:
    """Stream combined output to the terminal and keep a copy for the score."""
    proc = subprocess.Popen(
        args,
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if input_text is not None and proc.stdin is not None:
        proc.stdin.write(input_text)
        proc.stdin.close()
    chunks: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        chunks.append(line)
    return subprocess.CompletedProcess(
        args, proc.wait(), stdout="".join(chunks), stderr=""
    )


def _local_run(
    args: list[str],
    **kwargs: object,
) -> subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=False, **kwargs)  # type: ignore[arg-type]


class ComposeClient:
    def __init__(self, compose: ComposeConfig, project_dir: Path) -> None:
        self.compose = compose
        self.project_dir = project_dir
        self.base = _compose_base(compose, project_dir)

    def run(
        self,
        args: list[str],
        *,
        check: bool = True,
        input_text: str | None = None,
        capture: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        proc = _docker_run(
            [*self.base, *args], input_text=input_text, capture=capture
        )
        if check and proc.returncode != 0:
            raise RemoteError(_failure_detail(proc, [*self.base, *args]))
        return proc

    def exec_service(
        self,
        host: Host,
        command: str | list[str],
        *,
        check: bool = True,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        if isinstance(command, str):
            remote = ["sh", "-c", command]
        else:
            remote = list(command)
        args = ["exec", "-T"]
        if host.exec_user:
            args.extend(["-u", host.exec_user])
        args.append(host.service)
        args.extend(remote)
        return self.run(args, check=check, input_text=input_text)

    def cp_from(self, service: str, remote: str, local: Path) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        self.run(["cp", f"{service}:{remote}", str(local)])

    def cp_to(self, local: Path, service: str, remote: str) -> None:
        self.run(["cp", str(local), f"{service}:{remote}"])


def _compose_base(compose: ComposeConfig, project_dir: Path) -> list[str]:
    cmd = ["docker", "compose", "--project-directory", str(project_dir)]
    if compose.file:
        file_path = Path(compose.file)
        if not file_path.is_absolute():
            file_path = project_dir / file_path
        cmd.extend(["-f", str(file_path)])
    if compose.project_name:
        cmd.extend(["-p", compose.project_name])
    return cmd


def _failure_detail(proc: subprocess.CompletedProcess[str], cmd: list[str]) -> str:
    detail = (proc.stderr or proc.stdout or "").strip()
    if detail:
        return detail
    return f"docker compose が失敗しました (exit {proc.returncode}): {' '.join(cmd)}"


def _client_for(config: IsuconConfig, config_path: Path) -> ComposeClient:
    compose = ensure_compose_config(config)
    return ComposeClient(compose, resolve_project_dir(compose, config_path))


def _filter_hosts(hosts: list[Host], limit: str | None) -> list[Host]:
    if limit is None or not limit.strip():
        return list(hosts)
    wanted = {part.strip() for part in limit.split(",") if part.strip()}
    known = {host.name for host in hosts} | {host.service for host in hosts}
    unknown = wanted - known
    if unknown:
        raise ValueError(
            "--limit に一致するホストがありません: " + ", ".join(sorted(unknown))
        )
    return [
        host for host in hosts if host.name in wanted or host.service in wanted
    ]


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _pick(configured: list[str], selected: list[Host], *, limited: bool) -> list[str]:
    if not limited:
        return _dedupe(configured)
    allowed = {host.service for host in selected}
    return _dedupe([name for name in configured if name in allowed])


def _template_path(name: str) -> Path:
    root = importlib.resources.files("isuctl")
    return Path(str(root / "templates" / name))


def _last_line(stdout: str | None) -> str:
    lines = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _remote_exists(client: ComposeClient, host: Host, remote_path: str) -> bool:
    result = client.exec_service(
        host, f"test -e {shlex.quote(remote_path)}", check=False
    )
    return result.returncode == 0


def _resolve_remote(client: ComposeClient, host: Host, pattern: str) -> str | None:
    if _is_glob(pattern):
        result = client.exec_service(
            host, ["bash", "-c", _newest_match_script(pattern)], check=False
        )
        if result.returncode != 0:
            return None
        return _last_line(result.stdout) or None
    if _remote_exists(client, host, pattern):
        return pattern
    return None


def _host_has_slow(pulled: set[tuple[str, str]], host_name: str) -> bool:
    return any(
        name == host_name and local_name in SLOW_LOG_NAMES
        for name, local_name in pulled
    )


def _looks_like_slow(text: str) -> bool:
    return "duration:" in text or "Query_time:" in text


def _stderr_local_name(host: Host, text: str) -> str:
    if host.db_kind == "mysql":
        return "mysql-slow.log"
    if host.db_kind == "postgres":
        return "slow.log"
    if "Query_time:" in text and "duration:" not in text:
        return "mysql-slow.log"
    return "slow.log"


def _pull_stderr(
    client: ComposeClient,
    host: Host,
    raw_dir: Path,
    pulled: set[tuple[str, str]],
    *,
    require_marker: bool,
) -> None:
    result = client.run(
        ["logs", "--no-color", "--no-log-prefix", host.service], check=False
    )
    text = result.stdout or ""
    if not text.strip():
        return
    if require_marker and not _looks_like_slow(text):
        return
    local_name = _stderr_local_name(host, text)
    key = (host.name, local_name)
    if key in pulled:
        return
    dest = host_log_path(raw_dir, host.name, local_name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    pulled.add(key)


def pull_compose(config_path: Path) -> Path:
    config = load_config(config_path)
    ensure_compose_config(config)
    client = _client_for(config, config_path)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    raw_dir = out_dir() / "raw" / timestamp
    raw_dir.mkdir(parents=True, exist_ok=True)

    pulled: set[tuple[str, str]] = set()
    web_hosts, db_hosts = log_hosts(config)
    require_distinct_host_dirs([*web_hosts, *db_hosts])
    for host in web_hosts:
        for pattern, local_name in access_candidates(host):
            key = (host.name, local_name)
            if key in pulled:
                break
            remote = _resolve_remote(client, host, pattern)
            if remote is None:
                continue
            dest = host_log_path(raw_dir, host.name, local_name)
            client.cp_from(host.service, remote, dest)
            if host.access_time_unit != "s":
                original = dest.read_text(encoding="utf-8", errors="replace")
                dest.write_text(
                    convert_ltsv_request_time(original, host.access_time_unit),
                    encoding="utf-8",
                )
            pulled.add(key)
            break

    for host in db_hosts:
        if host.slow_log_via == "stderr":
            _pull_stderr(client, host, raw_dir, pulled, require_marker=False)
            continue
        for pattern, local_name in slow_candidates(host):
            key = (host.name, local_name)
            if key in pulled:
                continue
            remote = _resolve_remote(client, host, pattern)
            if remote is None:
                continue
            dest = host_log_path(raw_dir, host.name, local_name)
            client.cp_from(host.service, remote, dest)
            pulled.add(key)
        if not _host_has_slow(pulled, host.name):
            _pull_stderr(client, host, raw_dir, pulled, require_marker=True)

    if not pulled:
        if raw_dir.is_dir():
            shutil.rmtree(raw_dir)
        print(
            "警告: コンテナにログが見つかりません。取得ファイル数は 0 です",
            file=sys.stderr,
        )
        raise ValueError(
            "ログを1つも取得できませんでした。コンテナのパスと slow_log_via を確認してください"
        )
    return raw_dir


def discover_compose(config_path: Path) -> IsuconConfig:
    config = load_config(config_path)
    ensure_compose_config(config)
    client = _client_for(config, config_path)
    for host in config.hosts:
        if not host.transport:
            host.transport = "compose"
        result = client.exec_service(host, COMPOSE_PROBE)
        updates = interpret_probe_stdout(result.stdout)
        roles = updates["role"]
        if not isinstance(roles, list):
            raise RemoteError(f"{host.name} の probe 結果が不正です")
        host.role = [str(role) for role in roles]
        if "remote_app_dir" in updates:
            host.remote_app_dir = str(updates["remote_app_dir"])
    save_config(config_path, config)
    return config


def _is_secret_name(name: str) -> bool:
    lower = name.lower()
    if lower == ".env" or lower.startswith(".env."):
        return True
    if lower.endswith(".pem"):
        return True
    return lower in _SECRET_KEY_NAMES


def _excluded_name(name: str) -> bool:
    names = {item for item in SYNC_EXCLUDES if "*" not in item}
    patterns = [item for item in SYNC_EXCLUDES if "*" in item]
    if name in names or _is_secret_name(name):
        return True
    return any(fnmatch.fnmatch(name, pattern) for pattern in patterns)


def _prune(root: Path) -> None:
    if not root.exists():
        return
    paths = sorted(root.rglob("*"), key=lambda path: len(path.parts), reverse=True)
    for path in paths:
        if not path.exists() or path == root:
            continue
        if not _excluded_name(path.name):
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)


def _under_asset_dir(dir_parts: tuple[str, ...]) -> bool:
    return any(part.lower() in _ASSET_DIR_NAMES for part in dir_parts)


def _file_source_kinds(path: Path, dir_parts: tuple[str, ...]) -> set[str]:
    kinds: set[str] = set()
    manifest = _MANIFEST_KINDS.get(path.name)
    if manifest:
        kinds.add(manifest)
    suffix = path.suffix.lower()
    impl = _IMPL_SUFFIX_KINDS.get(suffix)
    if impl:
        kinds.add(impl)
    if suffix in _JS_SUFFIXES and not _under_asset_dir(dir_parts):
        kinds.add("node")
    return kinds


def _source_kinds(root: Path) -> set[str]:
    kinds: set[str] = set()
    if not root.is_dir():
        return kinds
    for path in root.rglob("*"):
        if any(_excluded_name(part) for part in path.relative_to(root).parts):
            continue
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        dir_parts = path.relative_to(root).parts[:-1]
        kinds.update(_file_source_kinds(path, dir_parts))
    return kinds


def _tree_has_source(root: Path, hint: Path | None = None) -> bool:
    kinds = _source_kinds(root)
    if not kinds:
        return False
    if hint is not None:
        hint_kinds = _source_kinds(hint)
        if hint_kinds and kinds.isdisjoint(hint_kinds):
            return False
    return True


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _clear_dir_contents(path: Path) -> None:
    if not path.exists():
        return
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)


def _copy_host_source(src: Path, dest: Path, project: Path) -> None:
    """Copy ``src`` into ``dest`` without following links that leave ``project``."""
    if not _is_within(src, project):
        raise RemoteError("compose.source_dest は project_dir の内側にしてください")
    dest.mkdir(parents=True, exist_ok=True)
    src_resolved = src.resolve()
    for dirpath, dirnames, filenames in os.walk(src_resolved, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for name in dirnames:
            child = current / name
            if _excluded_name(name):
                continue
            if child.is_symlink():
                rel = child.relative_to(src_resolved).as_posix()
                print(f"シンボリックリンクをスキップしました: {rel}")
                continue
            if not _is_within(child, project):
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        rel = current.relative_to(src_resolved)
        target_dir = dest / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in filenames:
            if _excluded_name(name):
                continue
            src_file = current / name
            if src_file.is_symlink() and not _is_within(src_file, project):
                continue
            if not src_file.is_file():
                continue
            if not _is_within(src_file, project):
                continue
            shutil.copy2(src_file, target_dir / name, follow_symlinks=True)


def _host_source_dir(compose: ComposeConfig, project: Path) -> Path | None:
    if not compose.source_dest.strip():
        return None
    dest = _source_dest(project, compose.source_dest)
    if dest.is_dir() and _is_within(dest, project):
        return dest
    return None


def _missing_source_error(host: Host, compose: ComposeConfig) -> RemoteError:
    source_hint = compose.source_dest.strip() or "(未設定)"
    return RemoteError(
        "ソースが見つかりません。"
        f"コンテナ {host.service}:{host.remote_app_dir} に編集できるソースが無く、"
        f"project_dir の source_dest ({source_hint}) にもソースがありません。"
        "コンテナにソースがあるなら remote_app_dir をそのディレクトリにしてください。"
        "マルチステージでバイナリだけのイメージなら、"
        "[compose] source_dest を project_dir 内のソースディレクトリ"
        "（deploy が git archive を置く場所）に設定してください。"
    )


def _ensure_git_repo(local_dir: Path, message: str = "リモートからの初回同期") -> None:
    if (local_dir / ".git").exists():
        return
    subprocess.run(
        ["git", "init"], cwd=local_dir, check=True, capture_output=True, text=True
    )
    subprocess.run(
        ["git", "add", "-A"], cwd=local_dir, check=True, capture_output=True, text=True
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=isucon@localhost",
            "-c",
            "user.name=isucon",
            "commit",
            "-m",
            message,
        ],
        cwd=local_dir,
        check=True,
        capture_output=True,
        text=True,
    )


def _sync_optional(client: ComposeClient, host: Host, local_dir: Path) -> None:
    if _remote_exists(client, host, "/home/isucon/env.sh"):
        client.cp_from(
            host.service, "/home/isucon/env.sh", local_dir.parent / "env.sh"
        )
    sql_remote = f"{host.remote_app_dir.rstrip('/')}/sql"
    if _remote_exists(client, host, sql_remote):
        dest = local_dir / "sql"
        dest.mkdir(parents=True, exist_ok=True)
        client.cp_from(host.service, sql_remote.rstrip("/") + "/.", dest)
        _prune(dest)
        return
    schema_remote = f"{host.remote_app_dir.rstrip('/')}/schema.sql"
    if _remote_exists(client, host, schema_remote):
        client.cp_from(host.service, schema_remote, local_dir / "schema.sql")


def sync_down_compose(config_path: Path) -> Path:
    config = load_config(config_path)
    compose = ensure_compose_config(config)
    project = resolve_project_dir(compose, config_path)
    client = ComposeClient(compose, project)
    host = primary_host(config.hosts)
    local_dir = (Path.cwd() / config.project.local_dir).resolve()
    refuse_if_local_work(local_dir)
    local_dir.mkdir(parents=True, exist_ok=True)
    origin = ""
    copied_from_container = False
    remote = host.remote_app_dir.rstrip("/") + "/."
    try:
        client.cp_from(host.service, remote, local_dir)
        copied_from_container = True
    except RemoteError:
        copied_from_container = False
    host_src: Path | None = None
    if compose.source_dest.strip():
        try:
            host_src = _host_source_dir(compose, project)
        except RemoteError:
            host_src = None
    if copied_from_container:
        _prune(local_dir)
        if _tree_has_source(local_dir, hint=host_src):
            origin = f"コンテナ {host.service}:{host.remote_app_dir}"
    if not origin:
        _clear_dir_contents(local_dir)
        if compose.source_dest.strip():
            host_src = _host_source_dir(compose, project)
        if host_src is not None and _tree_has_source(host_src):
            before = _project_fingerprint(project)
            _copy_host_source(host_src, local_dir, project)
            _prune(local_dir)
            if _project_fingerprint(project) != before:
                _clear_dir_contents(local_dir)
                raise RemoteError("sync-down が project_dir を変更したので中止しました")
            if _tree_has_source(local_dir):
                origin = (
                    f"{project / compose.source_dest} "
                    "（コンテナにソースが無いため project_dir の source_dest）"
                )
    if not origin:
        _clear_dir_contents(local_dir)
        raise _missing_source_error(host, compose)
    if origin.startswith("コンテナ "):
        _sync_optional(client, host, local_dir)
    message = (
        "リモートからの初回同期"
        if origin.startswith("コンテナ ")
        else "project_dir からの初回同期"
    )
    _ensure_git_repo(local_dir, message)
    mark_ready(local_dir)
    print(f"ソースの取得元: {origin}")
    return local_dir


def _project_fingerprint(project: Path) -> tuple[tuple[str, int, int], ...]:
    """Snapshot file identities under project_dir so sync-down can prove it did not write."""
    if not project.is_dir():
        return ()
    rows: list[tuple[str, int, int]] = []
    for dirpath, dirnames, filenames in os.walk(project, followlinks=False):
        dirnames[:] = [name for name in dirnames if name != ".git"]
        current = Path(dirpath)
        for name in filenames:
            path = current / name
            try:
                stat = path.lstat()
            except OSError:
                continue
            rel = path.relative_to(project).as_posix()
            rows.append((rel, stat.st_mtime_ns, stat.st_size))
        for name in dirnames:
            path = current / name
            if path.is_symlink():
                try:
                    stat = path.lstat()
                except OSError:
                    continue
                rel = path.relative_to(project).as_posix()
                rows.append((rel, stat.st_mtime_ns, stat.st_size))
    rows.sort()
    return tuple(rows)


def snapshot_compose(config_path: Path, label: str | None = None) -> str:
    config = load_config(config_path)
    ensure_compose_config(config)
    client = _client_for(config, config_path)
    host = primary_host(config.hosts)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = snapshot_name(timestamp, label)
    remote_path = f"/home/isucon/snapshots/{name}"
    app_rel = host.remote_app_dir.lstrip("/")
    client.exec_service(host, snapshot_remote_command(remote_path, app_rel))
    local = out_dir() / "snapshots" / name
    client.cp_from(host.service, remote_path, local)
    return str(local)


def _detect(client: ComposeClient, host: Host, script: str) -> str:
    result = client.exec_service(host, script, check=False)
    if result.returncode != 0:
        return "none"
    return _last_line(result.stdout) or "none"


# Alpine nginx includes /etc/nginx/http.d from the http context.
# /etc/nginx/conf.d is included from the root context there (and the
# directory may be missing). Debian/Ubuntu include conf.d from http.
_NGINX_LTSV_PATHS = (
    "/etc/nginx/http.d/isuctl_ltsv.conf",
    "/etc/nginx/conf.d/isuctl_ltsv.conf",
)


def _bootstrap_nginx(client: ComposeClient, host: Host) -> None:
    local = _template_path("nginx_ltsv.conf")
    candidates = [
        path
        for path in _NGINX_LTSV_PATHS
        if _remote_exists(client, host, str(Path(path).parent))
    ]
    if not candidates:
        # Directory not created yet: keep the Debian/Ubuntu default path.
        candidates = ["/etc/nginx/conf.d/isuctl_ltsv.conf"]
    errors: list[str] = []
    for remote in candidates:
        client.cp_to(local, host.service, remote)
        result = client.exec_service(
            host,
            "touch /var/log/nginx/access.ltsv.log && nginx -t && nginx -s reload",
            check=False,
        )
        if result.returncode == 0:
            print(f"{host.name}: nginx LTSV → /var/log/nginx/access.ltsv.log ({remote})")
            return
        client.exec_service(host, f"rm -f {shlex.quote(remote)}", check=False)
        detail = (result.stderr or result.stdout or "").strip()
        errors.append(f"{remote}: {detail or f'exit {result.returncode}'}")
    raise RemoteError("nginx LTSV を入れられませんでした: " + "; ".join(errors))


def _bootstrap_apache(
    client: ComposeClient, host: Host, config: IsuconConfig, config_path: Path
) -> None:
    kind = _detect(
        client,
        host,
        "if command -v httpd >/dev/null 2>&1 && ! command -v apache2 >/dev/null 2>&1; "
        "then echo httpd; else echo apache2; fi",
    )
    if kind == "httpd":
        remote_conf = "/etc/httpd/conf.d/isuctl-ltsv.conf"
        access_log = "/var/log/httpd/access_log"
    else:
        remote_conf = "/etc/apache2/conf-enabled/isuctl-ltsv.conf"
        access_log = "/var/log/apache2/access.log"
    text = (
        _template_path("apache_ltsv.conf")
        .read_text(encoding="utf-8")
        .replace("__ACCESS_LOG__", access_log)
    )
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".conf", delete=False) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        client.cp_to(tmp_path, host.service, remote_conf)
    finally:
        tmp_path.unlink(missing_ok=True)
    client.exec_service(
        host,
        "touch "
        + shlex.quote(access_log)
        + " && (apache2ctl graceful || apachectl graceful || httpd -k graceful)",
    )
    if host.access_time_unit == "s":
        host.access_time_unit = "us"
        save_config(config_path, config)
    print(
        f"{host.name}: Apache LTSV → {access_log} "
        "(request_time はマイクロ秒。pull が秒に直します)"
    )


def _bootstrap_mysql(client: ComposeClient, host: Host) -> None:
    client.cp_to(
        _template_path("mysql_slow.cnf"),
        host.service,
        "/etc/mysql/conf.d/isuctl_slow.cnf",
    )
    client.run(["restart", host.service])
    client.exec_service(
        host, "touch /var/log/mysql/mysql-slow.log || true", check=False
    )
    print(f"{host.name}: MySQL slow log → /var/log/mysql/mysql-slow.log (long_query_time=0.2)")


def _psql(
    client: ComposeClient,
    host: Host,
    user: str,
    database: str,
    sql: str,
    *,
    check: bool,
) -> subprocess.CompletedProcess[str]:
    return client.exec_service(
        host,
        ["psql", "-v", "ON_ERROR_STOP=1", "-U", user, "-d", database, "-f", "-"],
        check=check,
        input_text=sql,
    )


def _bootstrap_postgres(client: ComposeClient, host: Host, compose: ComposeConfig) -> None:
    statements = [
        f"ALTER SYSTEM SET log_min_duration_statement = '{compose.slow_threshold}';",
        "ALTER SYSTEM SET log_line_prefix = '%m [%p] %q%u@%d ';",
    ]
    needs_restart = False
    directory = ""
    if host.slow_log_via == "stderr" or not host.slow_log or _is_glob(host.slow_log):
        statements.append("ALTER SYSTEM SET log_destination = 'stderr';")
        statements.append("SELECT pg_reload_conf();")
    else:
        if not _SAFE_PATH_RE.fullmatch(host.slow_log):
            raise ValueError(f"slow_log のパスが不正です: {host.slow_log}")
        directory = str(Path(host.slow_log).parent)
        filename = Path(host.slow_log).name
        statements.extend(
            [
                "ALTER SYSTEM SET log_destination = 'stderr';",
                "ALTER SYSTEM SET logging_collector = on;",
                f"ALTER SYSTEM SET log_directory = '{directory}';",
                f"ALTER SYSTEM SET log_filename = '{filename}';",
            ]
        )
        needs_restart = True
    _psql(
        client,
        host,
        compose.db_user,
        compose.db_name,
        "\n".join(statements) + "\n",
        check=True,
    )
    if needs_restart:
        client.exec_service(host, f"mkdir -p {shlex.quote(directory)}", check=False)
        client.run(["restart", host.service])
    _try_pg_stat_statements(client, host, compose)
    where = "stderr" if not needs_restart else host.slow_log
    print(
        f"{host.name}: PostgreSQL log_min_duration_statement={compose.slow_threshold} ({where})"
    )


def _try_pg_stat_statements(
    client: ComposeClient, host: Host, compose: ComposeConfig
) -> None:
    available = _psql(
        client,
        host,
        compose.db_user,
        compose.db_name,
        "SELECT name FROM pg_available_extensions WHERE name = 'pg_stat_statements';\n",
        check=False,
    )
    if available.returncode != 0 or "pg_stat_statements" not in (available.stdout or ""):
        print(f"{host.name}: pg_stat_statements は入っていないのでスキップしました")
        return
    preload = _psql(
        client,
        host,
        compose.db_user,
        compose.db_name,
        "SHOW shared_preload_libraries;\n",
        check=False,
    )
    if preload.returncode != 0 or "pg_stat_statements" not in (preload.stdout or ""):
        print(
            f"{host.name}: pg_stat_statements はパッケージにありますが "
            "shared_preload_libraries に無いので有効化していません"
        )
        return
    created = _psql(
        client,
        host,
        compose.db_user,
        compose.db_name,
        "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;\n",
        check=False,
    )
    if created.returncode != 0:
        detail = (created.stderr or created.stdout or "").strip()
        print(f"{host.name}: CREATE EXTENSION pg_stat_statements に失敗したので続行します: {detail}")
        return
    print(f"{host.name}: pg_stat_statements を有効にしました")


def _web_kind(client: ComposeClient, host: Host) -> str:
    detected = _detect(client, host, _DETECT_WEB)
    if detected in {"nginx", "apache"}:
        return detected
    if "apache" in host.access_log or "httpd" in host.access_log:
        return "apache"
    if "nginx" in host.access_log:
        return "nginx"
    return "none"


def _db_kind(client: ComposeClient, host: Host) -> str:
    if host.db_kind in {"mysql", "postgres"}:
        return host.db_kind
    detected = _detect(client, host, _DETECT_DB)
    if detected in {"mysql", "postgres"}:
        return detected
    return "none"


def bootstrap_compose(config_path: Path) -> None:
    config = load_config(config_path)
    compose = ensure_compose_config(config)
    client = _client_for(config, config_path)
    web_hosts = [host for host in config.hosts if "web" in host.role]
    db_hosts = [host for host in config.hosts if "db" in host.role]
    if not web_hosts and not db_hosts:
        web_hosts = list(config.hosts)
        db_hosts = list(config.hosts)
    print("コンテナへログ設定を入れます。web / db を作り直したら bootstrap を再実行してください。")
    for host in web_hosts:
        kind = _web_kind(client, host)
        if kind == "nginx":
            _bootstrap_nginx(client, host)
        elif kind == "apache":
            _bootstrap_apache(client, host, config, config_path)
        else:
            print(f"{host.name}: web サーバが見つからないので LTSV はスキップしました")
    for host in db_hosts:
        kind = _db_kind(client, host)
        if kind == "mysql":
            _bootstrap_mysql(client, host)
        elif kind == "postgres":
            _bootstrap_postgres(client, host, compose)
        else:
            print(f"{host.name}: DB サーバが見つからないので slow log はスキップしました")


def _source_dest(project: Path, source_dest: str) -> Path:
    raw = source_dest.strip()
    if not raw:
        raise RemoteError(
            "compose.source_dest を設定してください。"
            "deploy は Dockerfile を残したまま、そのサブディレクトリへソースを置きます。"
        )
    rel = Path(raw)
    if rel.is_absolute() or ".." in rel.parts:
        raise RemoteError("compose.source_dest は project_dir 内の相対パスにしてください")
    dest = (project / rel).resolve()
    project_resolved = project.resolve()
    if dest == project_resolved or project_resolved not in dest.parents:
        raise RemoteError("compose.source_dest は project_dir のサブディレクトリにしてください")
    return dest


def _porcelain_path(line: str) -> str:
    if len(line) < 4:
        return line.strip()
    path = line[3:]
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return path


def _warn_dirty(local_dir: Path) -> None:
    if not (local_dir / ".git").exists():
        return
    result = _local_run(
        ["git", "-C", str(local_dir), "status", "--porcelain"],
        text=True,
        capture_output=True,
    )
    stdout = result.stdout if isinstance(result.stdout, str) else ""
    dirty = [
        line
        for line in stdout.splitlines()
        if line.strip() and _porcelain_path(line) != _READY_MARKER_NAME
    ]
    if dirty:
        print(
            "警告: 未コミットの変更はイメージに入りません。"
            "コミットしてから、その ref を --branch に渡してください。",
            file=sys.stderr,
        )


def _preserve_copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        if src.is_symlink():
            if dest.exists() or dest.is_symlink():
                dest.unlink()
            os.symlink(os.readlink(src), dest)
            return
        if src.is_dir():
            if dest.exists():
                shutil.rmtree(dest)
            shutil.copytree(src, dest, symlinks=True)
            return
        shutil.copy2(src, dest, follow_symlinks=False)
    except PermissionError as exc:
        raise RemoteError(f"除外ファイルを読めません: {src}") from exc
    except shutil.Error as exc:
        path = src
        details = exc.args[0] if exc.args else []
        if details and isinstance(details[0], tuple) and details[0]:
            path = details[0][0]
        raise RemoteError(f"除外ファイルを読めません: {path}") from exc


def _walk_readable(root: Path) -> Iterator[tuple[str, list[str], list[str]]]:
    def onerror(err: OSError) -> None:
        path = err.filename or str(root)
        raise RemoteError(f"読めません: {path}") from err

    yield from os.walk(root, followlinks=False, onerror=onerror)


def _collect_modes(root: Path) -> dict[str, int]:
    modes: dict[str, int] = {}
    if not root.exists():
        return modes
    try:
        modes["."] = root.stat().st_mode
    except PermissionError as exc:
        raise RemoteError(f"読めません: {root}") from exc
    for dirpath, dirnames, _filenames in _walk_readable(root):
        current = Path(dirpath)
        for name in dirnames:
            child = current / name
            if child.is_dir() and not child.is_symlink():
                try:
                    modes[child.relative_to(root).as_posix()] = child.stat().st_mode
                except PermissionError as exc:
                    raise RemoteError(f"読めません: {child}") from exc
    return modes


def _apply_modes(root: Path, modes: dict[str, int]) -> None:
    for rel, mode in modes.items():
        path = root if rel == "." else root / rel
        if path.exists() and not path.is_symlink():
            os.chmod(path, mode)


def _stash_skipped(dest: Path, stash: Path) -> None:
    if not dest.exists():
        return
    for dirpath, dirnames, filenames in _walk_readable(dest):
        current = Path(dirpath)
        for name in list(dirnames):
            child = current / name
            rel = child.relative_to(dest)
            if child.is_symlink() or _excluded_name(name):
                _preserve_copy(child, stash / rel)
                dirnames.remove(name)
        for name in filenames:
            child = current / name
            rel = child.relative_to(dest)
            if child.is_symlink() or any(_excluded_name(part) for part in rel.parts):
                _preserve_copy(child, stash / rel)


def _restore_skipped(stash: Path, dest: Path) -> None:
    if not stash.exists():
        return
    for dirpath, dirnames, filenames in _walk_readable(stash):
        current = Path(dirpath)
        rel_dir = current.relative_to(stash)
        target_dir = dest / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in list(dirnames):
            child = current / name
            if child.is_symlink() or _excluded_name(name):
                _preserve_copy(child, target_dir / name)
                dirnames.remove(name)
        for name in filenames:
            _preserve_copy(current / name, target_dir / name)


def _archive_has_source(local_dir: Path, ref: str) -> bool:
    archive = _local_run(
        ["git", "-C", str(local_dir), "archive", "--format=tar", ref],
        capture_output=True,
    )
    if archive.returncode != 0:
        raise RemoteError(f"git archive {ref} に失敗しました: {_process_text(archive.stderr)}")
    payload = archive.stdout if isinstance(archive.stdout, bytes) else b""
    try:
        tmp_dir = tempfile.TemporaryDirectory()
    except PermissionError as exc:
        raise RemoteError("一時ディレクトリを作れません") from exc
    with tmp_dir as tmp:
        extracted = _local_run(
            ["tar", "-x", "-C", tmp],
            input=payload,
            capture_output=True,
        )
        if extracted.returncode != 0:
            raise RemoteError(
                "作業ツリーの確認に失敗しました: " + _process_text(extracted.stderr)
            )
        return _tree_has_source(Path(tmp))


def _process_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace").strip()
    return value.strip()


def _rename_or_raise(src: Path, dest: Path, message: str) -> None:
    try:
        src.rename(dest)
    except PermissionError as exc:
        raise RemoteError(message) from exc


def _swap_source_dest(dest: Path, new_tree: Path, backup: Path) -> None:
    moved = False
    if dest.exists() or dest.is_symlink():
        _rename_or_raise(dest, backup, f"source_dest を退避できません: {dest}")
        moved = True
    try:
        _rename_or_raise(new_tree, dest, f"source_dest を入れ替えできません: {dest}")
    except BaseException:
        if moved and not dest.exists() and backup.exists():
            backup.rename(dest)
        raise


def _cleanup_staging(staging: Path) -> None:
    try:
        shutil.rmtree(staging)
        return
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(staging, topdown=False, followlinks=False):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            if path.is_symlink():
                continue
            try:
                os.chmod(path, 0o700, follow_symlinks=False)
            except OSError:
                pass
        if Path(dirpath).is_symlink():
            continue
        try:
            os.chmod(dirpath, 0o700, follow_symlinks=False)
        except OSError:
            pass
    try:
        shutil.rmtree(staging)
    except OSError:
        print(f"一時ディレクトリを消せませんでした: {staging}", file=sys.stderr)


def _install_interrupt_handlers() -> dict[int, signal.Handlers]:
    previous: dict[int, signal.Handlers] = {}

    def _raise_interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, _raise_interrupt)
    return previous


def _restore_interrupt_handlers(previous: dict[int, signal.Handlers]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)


def _export_ref(local_dir: Path, ref: str, dest: Path, project: Path) -> None:
    if not (local_dir / ".git").exists():
        raise RemoteError(
            f"git リポジトリではありません: {local_dir}。"
            "先に sync-down するか、アプリの checkout を local_dir に置いてください。"
        )
    if not _archive_has_source(local_dir, ref):
        raise RemoteError(
            "作業ツリーにソースがありません。source_dest は変更していません。"
        )
    archive = _local_run(
        ["git", "-C", str(local_dir), "archive", "--format=tar", ref],
        capture_output=True,
    )
    if archive.returncode != 0:
        raise RemoteError(f"git archive {ref} に失敗しました: {_process_text(archive.stderr)}")
    modes = _collect_modes(dest)
    try:
        staging = Path(
            tempfile.mkdtemp(prefix=".isuctl-deploy-", dir=str(project.parent))
        )
    except PermissionError as exc:
        raise RemoteError(f"一時ディレクトリを作れません: {project.parent}") from exc
    os.chmod(staging, 0o700)
    new_tree = staging / "new"
    backup = staging / "old"
    keep_staging = False
    previous_handlers = _install_interrupt_handlers()
    try:
        new_tree.mkdir()
        payload = archive.stdout if isinstance(archive.stdout, bytes) else b""
        extracted = _local_run(
            ["tar", "-x", "-C", str(new_tree)],
            input=payload,
            capture_output=True,
        )
        if extracted.returncode != 0:
            raise RemoteError(
                "build context への展開に失敗しました: " + _process_text(extracted.stderr)
            )
        _restore_skipped_from(dest, new_tree)
        _apply_modes(new_tree, modes)
        try:
            _swap_source_dest(dest, new_tree, backup)
        except BaseException:
            if not dest.exists() and backup.exists():
                try:
                    backup.rename(dest)
                except OSError:
                    keep_staging = True
                    print(
                        f"ロールバックに失敗したのでバックアップを残しました: {backup}",
                        file=sys.stderr,
                    )
            raise
    except BaseException:
        if not dest.exists() and backup.exists():
            try:
                backup.rename(dest)
            except OSError:
                keep_staging = True
                print(
                    f"ロールバックに失敗したのでバックアップを残しました: {backup}",
                    file=sys.stderr,
                )
        raise
    finally:
        _restore_interrupt_handlers(previous_handlers)
        if not keep_staging:
            _cleanup_staging(staging)


def _restore_skipped_from(original: Path, new_tree: Path) -> None:
    stash = new_tree.parent / "skipped"
    stash.mkdir()
    os.chmod(stash, 0o700)
    _stash_skipped(original, stash)
    _restore_skipped(stash, new_tree)


def _project_or_raise(compose: ComposeConfig, config_path: Path) -> Path:
    project = resolve_project_dir(compose, config_path)
    if not project.is_dir():
        raise RemoteError(f"compose.project_dir がありません: {project}")
    return project


def deploy_compose(config_path: Path, *, branch: str, limit: str | None = None) -> None:
    branch = branch.strip()
    if not branch:
        raise RemoteError("branch が空です。--branch を指定してください。")
    config = load_config(config_path)
    compose = ensure_compose_config(config)
    project = _project_or_raise(compose, config_path)
    limited = bool(limit and limit.strip())
    selected = _filter_hosts(config.hosts, limit)
    build_services = _pick(compose.build, selected, limited=limited)
    up_pool = compose.up or [host.service for host in config.hosts]
    up_services = _pick(up_pool, selected, limited=limited)
    client = ComposeClient(compose, project)
    if build_services:
        dest = _source_dest(project, compose.source_dest)
        local_dir = (Path.cwd() / config.project.local_dir).resolve()
        _warn_dirty(local_dir)
        _export_ref(local_dir, branch, dest, project)
        client.run(["build", *build_services])
    if not up_services:
        raise RemoteError("up する service がありません")
    client.run(["up", "-d", "--wait", *up_services])
    print(
        "compose deploy "
        f"branch={branch} build={','.join(build_services) or '-'} "
        f"up={','.join(up_services)}"
    )


def provision_compose(config_path: Path, *, limit: str | None = None) -> None:
    config = load_config(config_path)
    compose = ensure_compose_config(config)
    project = _project_or_raise(compose, config_path)
    limited = bool(limit and limit.strip())
    selected = _filter_hosts(config.hosts, limit)
    up_pool = compose.up or [host.service for host in config.hosts]
    services = _pick(up_pool, selected, limited=limited)
    if not services:
        raise RemoteError("up する service がありません")
    ComposeClient(compose, project).run(["up", "-d", "--build", "--wait", *services])
    print(f"compose provision up={','.join(services)}")


def _http_probe(client: ComposeClient, host: Host, url: str) -> str:
    if not _URL_RE.fullmatch(url):
        return "skip"
    result = client.exec_service(host, ["sh", "-c", _HTTP_PROBE, "probe", url], check=False)
    return _last_line(result.stdout) or "fail"


def check_compose(config_path: Path, *, limit: str | None = None) -> None:
    config = load_config(config_path)
    compose = ensure_compose_config(config)
    client = _client_for(config, config_path)
    selected = _filter_hosts(config.hosts, limit)
    ps = client.run(["ps", "--all", "--format", "json"])
    running = parse_running_services(ps.stdout or "")
    probe_host = next((host for host in selected if "web" in host.role), None)
    if probe_host is None:
        probe_host = next((host for host in selected if "app" in host.role), None)
    down: list[str] = []
    for host in selected:
        up = host.service in running
        bits = [
            f"host={host.name}",
            f"service={host.service}",
            f"running={'yes' if up else 'no'}",
        ]
        if not up:
            down.append(host.service)
        elif "web" in host.role:
            web = client.exec_service(
                host,
                "if command -v nginx >/dev/null 2>&1; then nginx -t >/dev/null; "
                "elif command -v apache2ctl >/dev/null 2>&1; then apache2ctl -t >/dev/null; "
                "elif command -v apachectl >/dev/null 2>&1; then apachectl -t >/dev/null; "
                "else echo skip; fi",
                check=False,
            )
            bits.append(f"web_config_rc={web.returncode}")
        if up and probe_host is host:
            bits.append(f"http={_http_probe(client, host, compose.http_url)}")
        print(" ".join(bits))
    if down:
        raise RemoteError("起動していない service があります: " + ", ".join(down))


def run_bench(config_path: Path) -> None:
    if not config_path.is_file():
        raise ValueError(
            "isuctl bench は [compose] のときだけ実行します。"
            "競技サーバではベンチを起動しません。"
        )
    config = load_config(config_path)
    if config.compose is None and not any(host.transport == "compose" for host in config.hosts):
        raise ValueError(
            "isuctl bench は [compose] のときだけ実行します。"
            "競技サーバではベンチを起動しません。"
        )
    compose = ensure_compose_config(config)
    if not compose.bench_service or not compose.bench_command:
        raise ValueError("compose.bench_service と compose.bench_command を設定してください")
    project = _project_or_raise(compose, config_path)
    client = ComposeClient(compose, project)
    base = client.base
    if compose.bench_profile:
        base = ["docker", "compose", "--profile", compose.bench_profile, *base[2:]]
    cmd = [
        *base,
        "run",
        "--rm",
        "--no-deps",
        compose.bench_service,
        *compose.bench_command,
    ]
    proc = _docker_run(cmd, capture=False, echo=True)
    # Record before raising so a failed run still shows up in pack.md.
    record_bench_result(
        proc.stdout or "",
        returncode=proc.returncode,
        transport="compose",
        build=resolve_build_id(config_path=config_path),
    )
    if proc.returncode != 0:
        raise RemoteError(f"bench が失敗しました (exit {proc.returncode})")
