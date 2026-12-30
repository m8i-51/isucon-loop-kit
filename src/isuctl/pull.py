from __future__ import annotations

import json
import shlex
import shutil
import sys
from datetime import datetime
from pathlib import Path

from isuctl.compose_transport import pull_compose
from isuctl.config import Host, SshConfig, load_config, uses_compose
from isuctl.log_sources import (
    PULL_STATUS_NAME,
    _is_glob,
    _newest_match_script,
    access_candidates,
    host_log_path,
    log_hosts,
    require_distinct_host_dirs,
    slow_candidates,
)
from isuctl.paths import out_dir
from isuctl.remote import RemoteError, rsync_file_from_remote, run_ssh

_SSH_TRANSPORT_MARKERS = (
    "Connection timed out",
    "Connection refused",
    "No route to host",
    "Could not resolve hostname",
    "Permission denied (publickey",
    "Connection closed",
    "Network is unreachable",
    "Operation timed out",
    "Connection reset",
)


def ssh_unreachable(result) -> bool:
    """True when SSH itself failed, not when a remote command returned non-zero."""
    if result.returncode == 0:
        return False
    if result.returncode == 255:
        return True
    text = f"{result.stderr or ''}{result.stdout or ''}"
    return any(marker in text for marker in _SSH_TRANSPORT_MARKERS)


def _probe_host(ssh: SshConfig, host: Host) -> str | None:
    """Return an error string when the host cannot be reached, else None."""
    result = run_ssh(ssh, host, "true", check=False)
    if result.returncode == 0:
        return None
    if ssh_unreachable(result):
        detail = (result.stderr or result.stdout or "").strip()
        return detail or f"ssh exit {result.returncode}"
    return None


def _remote_newest_match(ssh, host: Host, pattern: str) -> str | None:
    script = _newest_match_script(pattern)
    quoted = shlex.quote(script)
    # Quote the script so the outer shell does not expand the glob. Try the
    # login user first, then sudo, because PostgreSQL logs are often root-owned.
    for command in (f"bash -c {quoted}", f"sudo bash -c {quoted}"):
        result = run_ssh(ssh, host, command, check=False)
        if ssh_unreachable(result):
            raise RemoteError(
                f"{host.name} に接続できません: {(result.stderr or '').strip()}"
            )
        if result.returncode != 0:
            continue
        lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return None


def _resolve_remote_log(ssh, host: Host, pattern: str) -> str | None:
    if _is_glob(pattern):
        return _remote_newest_match(ssh, host, pattern)
    if _remote_exists(ssh, host, pattern):
        return pattern
    return None


def _remote_exists(ssh, host: Host, remote_path: str) -> bool:
    quoted = shlex.quote(remote_path)
    result = run_ssh(ssh, host, f"test -e {quoted}", check=False)
    if ssh_unreachable(result):
        raise RemoteError(
            f"{host.name} に接続できません: {(result.stderr or '').strip()}"
        )
    if result.returncode == 0:
        return True
    # Logs are often root-owned; probe with sudo as a fallback.
    sudo_result = run_ssh(ssh, host, f"sudo test -e {quoted}", check=False)
    if ssh_unreachable(sudo_result):
        raise RemoteError(
            f"{host.name} に接続できません: {(sudo_result.stderr or '').strip()}"
        )
    return sudo_result.returncode == 0


def _pull_one(ssh, host: Host, remote_path: str, local_file: Path) -> None:
    try:
        rsync_file_from_remote(ssh, host, remote_path, local_file)
        return
    except RemoteError as exc:
        if "Permission denied" not in str(exc):
            raise
    # Fallback: copy via sudo to a readable temp path, then rsync.
    quoted = shlex.quote(remote_path)
    tmp_remote = f"/tmp/isuctl-pull-{local_file.name}"
    tmp_quoted = shlex.quote(tmp_remote)
    result = run_ssh(
        ssh,
        host,
        f"sudo cp {quoted} {tmp_quoted} && sudo chmod 644 {tmp_quoted} && sudo chown {shlex.quote(ssh.user)} {tmp_quoted}",
        check=False,
    )
    if result.returncode != 0:
        raise RemoteError(
            f"failed to copy {remote_path} via sudo: {result.stderr.strip()}"
        )
    try:
        rsync_file_from_remote(ssh, host, tmp_remote, local_file)
    finally:
        run_ssh(ssh, host, f"rm -f {tmp_quoted}", check=False)


def _pull_candidates(
    config_ssh: SshConfig,
    host: Host,
    raw_dir: Path,
    candidates: list[tuple[str, str]],
    pulled: set[tuple[str, str]],
    *,
    stop_on_hit: bool,
) -> None:
    for pattern, local_name in candidates:
        key = (host.name, local_name)
        if key in pulled:
            if stop_on_hit:
                break
            continue
        remote_path = _resolve_remote_log(config_ssh, host, pattern)
        if remote_path is None:
            continue
        local_file = host_log_path(raw_dir, host.name, local_name)
        _pull_one(config_ssh, host, remote_path, local_file)
        pulled.add(key)
        if stop_on_hit:
            break


def _unique_hosts(hosts: list[Host]) -> list[Host]:
    seen: set[str] = set()
    ordered: list[Host] = []
    for host in hosts:
        if host.name in seen:
            continue
        seen.add(host.name)
        ordered.append(host)
    return ordered


def _host_pulled(pulled: set[tuple[str, str]], host_name: str) -> bool:
    return any(name == host_name for name, _ in pulled)


def _discard_raw_dir(raw_dir: Path) -> None:
    if raw_dir.is_dir():
        shutil.rmtree(raw_dir)


def _write_pull_status(
    raw_dir: Path,
    *,
    expected: list[str],
    pulled_hosts: list[str],
    unreachable: list[str],
    no_logs: list[str],
) -> None:
    payload = {
        "complete": not unreachable,
        "expected": expected,
        "pulled": pulled_hosts,
        "unreachable": unreachable,
        "no_logs": no_logs,
    }
    (raw_dir / PULL_STATUS_NAME).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def run_pull(config_path: Path) -> Path:
    config = load_config(config_path)
    if uses_compose(config):
        return pull_compose(config_path)
    if not config.hosts:
        raise ValueError("config にホストが1つ以上必要です")

    web_hosts, db_hosts = log_hosts(config)
    require_distinct_host_dirs([*web_hosts, *db_hosts])
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    raw_dir = out_dir() / "raw" / timestamp
    raw_dir.mkdir(parents=True, exist_ok=True)

    web_names = {host.name for host in web_hosts}
    db_names = {host.name for host in db_hosts}
    targets = _unique_hosts([*web_hosts, *db_hosts])
    pulled: set[tuple[str, str]] = set()
    unreachable: list[str] = []
    no_logs: list[str] = []

    for host in targets:
        probe_error = _probe_host(config.ssh, host)
        if probe_error is not None:
            unreachable.append(host.name)
            print(
                f"エラー: {host.name} に接続できません: {probe_error}",
                file=sys.stderr,
            )
            continue
        try:
            if host.name in web_names:
                _pull_candidates(
                    config.ssh,
                    host,
                    raw_dir,
                    access_candidates(host),
                    pulled,
                    stop_on_hit=True,
                )
            if host.name in db_names:
                _pull_candidates(
                    config.ssh,
                    host,
                    raw_dir,
                    slow_candidates(host),
                    pulled,
                    stop_on_hit=False,
                )
        except RemoteError as exc:
            unreachable.append(host.name)
            print(
                f"エラー: {host.name} に接続できません: {exc}",
                file=sys.stderr,
            )
            continue
        if not _host_pulled(pulled, host.name):
            no_logs.append(host.name)
            print(
                f"警告: {host.name} にログがありません",
                file=sys.stderr,
            )

    pulled_hosts = [host.name for host in targets if _host_pulled(pulled, host.name)]
    expected = [host.name for host in targets]

    if not pulled:
        _discard_raw_dir(raw_dir)
        if unreachable:
            names = ", ".join(unreachable)
            raise ValueError(f"接続できないホストがあります: {names}")
        print(
            "警告: リモートにログが見つかりません。取得ファイル数は 0 です",
            file=sys.stderr,
        )
        raise ValueError(
            "ログを1つも取得できませんでした。リモートのパスと権限を確認してください"
        )

    _write_pull_status(
        raw_dir,
        expected=expected,
        pulled_hosts=pulled_hosts,
        unreachable=unreachable,
        no_logs=no_logs,
    )

    if unreachable:
        names = ", ".join(unreachable)
        raise ValueError(
            f"接続できないホストがあります: {names}。"
            f"取得できたログは {raw_dir} に残しています"
        )

    return raw_dir
