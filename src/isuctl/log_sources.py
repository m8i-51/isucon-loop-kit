"""Remote log paths shared by the SSH pull and the compose transport.

Pulled files land in ``out/raw/<timestamp>/<host>/`` so two web hosts do not
share one ``access.log``, and two DB hosts do not share one slow log.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from isuctl.config import Host, IsuconConfig
from isuctl.hostsutil import primary_host

# First existing path for each local name wins, per host. nginx / MySQL stay
# ahead of Apache / PostgreSQL so the old loop still prefers those logs.
REMOTE_LOG_PATHS: list[tuple[str, str]] = [
    ("/var/log/nginx/access.ltsv.log", "access.log"),
    ("/var/log/nginx/access.log", "access.log"),
    ("/var/log/apache2/access.log", "access.log"),
    ("/var/log/httpd/access_log", "access.log"),
    ("/var/log/httpd/access.log", "access.log"),
    ("/var/log/mysql/mysql-slow.log", "mysql-slow.log"),
    ("/tmp/mysql-slow.log", "mysql-slow.log"),
    # log_min_duration_statement is written to the server log, not a separate file.
    ("/var/log/postgresql/*.log", "slow.log"),
    ("/var/lib/postgresql/*/main/log/*.log", "slow.log"),
    ("/var/lib/pgsql/data/log/*.log", "slow.log"),
    ("/var/lib/pgsql/*/data/log/*.log", "slow.log"),
]

ACCESS_LOG_NAME = "access.log"
SLOW_LOG_NAMES = ("mysql-slow.log", "slow.log")
PULL_STATUS_NAME = "pull-status.json"

_GLOB_META_RE = re.compile(r"[*?]")
_GLOB_SAFE_RE = re.compile(r"^[A-Za-z0-9_./*?-]+$")
_HOST_DIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _is_glob(pattern: str) -> bool:
    return _GLOB_META_RE.search(pattern) is not None


def _newest_match_script(pattern: str) -> str:
    """Bash script that prints the newest file matching pattern, or nothing."""
    if not _GLOB_SAFE_RE.fullmatch(pattern):
        raise ValueError(f"unsafe log glob: {pattern}")
    return (
        "shopt -s nullglob; "
        "newest=; newest_mtime=-1; "
        f"for f in {pattern}; do "
        '[ -f "$f" ] || continue; '
        'm=$(stat -c %Y "$f" 2>/dev/null || stat -f %m "$f" 2>/dev/null || echo -1); '
        'if [ "$m" -gt "$newest_mtime" ]; then newest=$f; newest_mtime=$m; fi; '
        "done; "
        'printf "%s\\n" "$newest"'
    )


def host_dirname(name: str) -> str:
    """Directory name for one host's logs. Must match ``isuctl analyze --host``."""
    if not _HOST_DIR_RE.fullmatch(name):
        raise ValueError(f"ホスト名をログディレクトリにできません: {name}")
    return name


def require_distinct_host_dirs(hosts: list[Host]) -> None:
    seen: dict[str, str] = {}
    for host in hosts:
        dirname = host_dirname(host.name)
        previous = seen.get(dirname)
        if previous is not None and previous != host.host:
            raise ValueError(f"ログを分けるホスト名が重複しています: {host.name}")
        seen[dirname] = host.host


def log_hosts(config: IsuconConfig) -> tuple[list[Host], list[Host]]:
    """Web hosts contribute access logs; DB hosts contribute slow logs.

    When no host is tagged web or db, the primary host stands in for both.
    That keeps a single ``role = ["app"]`` box on the old pull path.
    """
    web = [host for host in config.hosts if "web" in host.role or host.access_log]
    db = [
        host
        for host in config.hosts
        if "db" in host.role or host.slow_log or host.slow_log_via == "stderr"
    ]
    if not web and not db:
        primary = primary_host(config.hosts)
        return [primary], [primary]
    return web, db


def access_candidates(host: Host) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if host.access_log:
        items.append((host.access_log, ACCESS_LOG_NAME))
    items.extend(
        (pattern, name) for pattern, name in REMOTE_LOG_PATHS if name == ACCESS_LOG_NAME
    )
    return items


def slow_local_name(host: Host, pattern: str) -> str:
    if host.db_kind == "mysql" or "mysql" in pattern:
        return "mysql-slow.log"
    if host.db_kind == "postgres" or "postgres" in pattern or "pgsql" in pattern:
        return "slow.log"
    return "slow.log"


def slow_candidates(host: Host) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if host.slow_log:
        items.append((host.slow_log, slow_local_name(host, host.slow_log)))
    items.extend(
        (pattern, name) for pattern, name in REMOTE_LOG_PATHS if name != ACCESS_LOG_NAME
    )
    return items


def host_log_path(raw_dir: Path, host_name: str, local_name: str) -> Path:
    return raw_dir / host_dirname(host_name) / local_name


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def iter_host_logs(raw_dir: Path) -> dict[str, dict[str, Path]]:
    """Map a host directory name to the log files saved for that host.

    Files written directly under ``raw_dir`` are the older single-file layout.
    When the same filename also exists under a host directory, only the
    per-host copies are returned so a flat ``access.log`` cannot be counted
    twice.
    """
    names = (ACCESS_LOG_NAME, *SLOW_LOG_NAMES)
    per_host: dict[str, dict[str, Path]] = {}
    if raw_dir.is_dir():
        for child in sorted(path for path in raw_dir.iterdir() if path.is_dir()):
            found = {
                name: child / name for name in names if _nonempty(child / name)
            }
            if found:
                per_host[child.name] = found
    legacy = {
        name: raw_dir / name
        for name in names
        if _nonempty(raw_dir / name)
        and not any(name in files for files in per_host.values())
    }
    if legacy:
        per_host[""] = legacy
    return per_host


def read_pull_status(raw_dir: Path) -> dict[str, object] | None:
    """Return pull-status.json when present. Missing file means a complete pull."""
    path = raw_dir / PULL_STATUS_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def pull_is_complete(raw_dir: Path) -> bool:
    status = read_pull_status(raw_dir)
    if status is None:
        return True
    return status.get("complete") is not False


def unreachable_hosts(raw_dir: Path) -> list[str]:
    status = read_pull_status(raw_dir)
    if status is None:
        return []
    raw = status.get("unreachable")
    if not isinstance(raw, list):
        return []
    return [name for name in raw if isinstance(name, str) and name]


def format_unknown_host(host: str, known: list[str], *, kind: str) -> str:
    """Error text for ``--host`` that always names the valid hosts."""
    names = sorted({name for name in known if name})
    listed = ", ".join(names) if names else "(なし)"
    return f"ホスト {host} の{kind}がありません。あるホスト: {listed}"


def select_host_logs(
    index: dict[str, dict[str, Path]], host: str | None
) -> dict[str, dict[str, Path]]:
    if host is None:
        return index
    if host in index:
        return {host: index[host]}
    known = [name for name in index if name]
    message = format_unknown_host(host, known, kind="ログ")
    if not known:
        message += "。ホスト別ディレクトリが無いので、--host なしで解析してください"
    raise ValueError(message)
