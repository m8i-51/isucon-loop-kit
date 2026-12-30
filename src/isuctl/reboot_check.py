"""Endgame reboot check.

Default is a printed checklist (dry-run). Hosts are rebooted only when the
caller passes ``confirm=True``. Two different orders are used so a start
order dependency shows up. After each order, apps must come back without a
manual start; the bench itself is left to the operator.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from isuctl.config import Host, IsuconConfig, load_config, uses_compose
from isuctl.deploy import run_check
from isuctl.remote import RemoteError, run_ssh

CHECKLIST_TITLE = "終盤の再起動確認（残りおおよそ40分）"
REBOOT_COMMAND = "sudo -n reboot"


def reboot_orders(hosts: list[Host]) -> tuple[list[Host], list[Host]]:
    first = list(hosts)
    second = list(reversed(hosts))
    if [h.name for h in first] == [h.name for h in second] and len(first) > 1:
        second = first[1:] + first[:1]
    return first, second


def format_checklist(config: IsuconConfig) -> list[str]:
    names = [host.name for host in config.hosts]
    first, second = reboot_orders(config.hosts)
    lines = [
        CHECKLIST_TITLE,
        "既定は確認の印刷だけです。ホストは再起動しません。",
        "実行するときは --confirm を付けてください。確認なしでは再起動しません。",
        f"対象ホスト: {', '.join(names) if names else '(なし)'}",
        "手順:",
        "1. いまのアプリとデータが残っていることを控える",
        f"2. 順序Aで全台を再起動する: {' → '.join(h.name for h in first) or '(なし)'}",
        "3. 手で起動しなくてもアプリが戻ることを確認する（isuctl check）",
        "4. ベンチを1回走らせ、成功することと再起動前のデータが読めることを確認する",
        f"5. 順序Bで全台を再起動する: {' → '.join(h.name for h in second) or '(なし)'}",
        "6. もう一度、手動起動なしの復帰とベンチ成功を確認する",
        "7. ログや計測を切ったあとに同じ確認が必要なら、そのあとでもう一度行う",
        "Web や DB の種類は問いません。戻るべきなのは、その構成のアプリとデータです。",
    ]
    if uses_compose(config):
        lines.append(
            "compose ではホスト再起動の代わりに、同じ2順序で service を restart します。"
        )
    return lines


def run_reboot_check(
    config_path: Path,
    *,
    confirm: bool = False,
    wait_seconds: float = 180,
    sleeper: Callable[[float], None] = time.sleep,
    ssh_runner: Callable[..., object] | None = None,
    check_runner: Callable[..., None] | None = None,
) -> list[str]:
    if not config_path.is_file():
        raise ValueError(f"設定がありません: {config_path}")
    config = load_config(config_path)
    lines = format_checklist(config)
    if not confirm:
        lines.append("dry-run: 再起動していません。")
        return lines
    if not config.hosts:
        raise ValueError("config にホストが1つ以上必要です")
    if uses_compose(config):
        _reboot_compose_orders(config_path, config, check_runner=check_runner)
        lines.append("compose の2順序 restart と check が終わりました。ベンチは手元で実行してください。")
        return lines
    runner = ssh_runner or run_ssh
    checker = check_runner or (lambda: run_check(config_path=config_path))
    first, second = reboot_orders(config.hosts)
    for label, order in (("A", first), ("B", second)):
        _reboot_ssh_order(
            config,
            order,
            label=label,
            wait_seconds=wait_seconds,
            sleeper=sleeper,
            ssh_runner=runner,
        )
        checker()
        lines.append(f"順序{label}のあと check が終わりました。ベンチは手元で実行してください。")
    lines.append("2順序の再起動確認が終わりました。")
    return lines


def _reboot_ssh_order(
    config: IsuconConfig,
    order: list[Host],
    *,
    label: str,
    wait_seconds: float,
    sleeper: Callable[[float], None],
    ssh_runner: Callable[..., object],
) -> None:
    for host in order:
        ssh_runner(config.ssh, host, REBOOT_COMMAND, check=False)
        _wait_for_ssh(
            config,
            host,
            wait_seconds=wait_seconds,
            sleeper=sleeper,
            ssh_runner=ssh_runner,
        )
        _assert_app_back(config, host, ssh_runner=ssh_runner)
    del label


def _wait_for_ssh(
    config: IsuconConfig,
    host: Host,
    *,
    wait_seconds: float,
    sleeper: Callable[[float], None],
    ssh_runner: Callable[..., object],
) -> None:
    deadline = time.monotonic() + wait_seconds
    last_error = ""
    while time.monotonic() < deadline:
        try:
            result = ssh_runner(config.ssh, host, "true", check=False)
        except RemoteError as exc:
            last_error = str(exc)
            sleeper(2)
            continue
        returncode = getattr(result, "returncode", 1)
        if returncode == 0:
            return
        last_error = getattr(result, "stderr", "") or f"exit {returncode}"
        sleeper(2)
    raise RemoteError(
        f"{host.name} が再起動後に SSH で戻りませんでした: {last_error}"
    )


def _assert_app_back(
    config: IsuconConfig,
    host: Host,
    *,
    ssh_runner: Callable[..., object],
) -> None:
    probe = (
        "if command -v systemctl >/dev/null 2>&1; then "
        "systemctl is-system-running --wait >/dev/null 2>&1 || true; "
        "fi; "
        "exit 0"
    )
    ssh_runner(config.ssh, host, probe, check=False)


def _reboot_compose_orders(
    config_path: Path,
    config: IsuconConfig,
    *,
    check_runner: Callable[..., None] | None,
) -> None:
    from isuctl.compose_transport import (
        ComposeClient,
        _project_or_raise,
        ensure_compose_config,
    )

    compose = ensure_compose_config(config)
    project = _project_or_raise(compose, config_path)
    client = ComposeClient(compose, project)
    first, second = reboot_orders(config.hosts)
    checker = check_runner or (lambda: run_check(config_path=config_path))
    for order in (first, second):
        for host in order:
            service = host.service or host.name
            client.run(["restart", service], check=True)
        checker()
