"""Endgame reboot check.

Default is a printed checklist (dry-run). Hosts are rebooted only when the
caller passes ``confirm=True``. Two different orders are used so a start
order dependency shows up. After each order, apps must come back without a
manual start; the bench itself is left to the operator.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from pathlib import Path

from isuctl.config import Host, IsuconConfig, load_config, uses_compose
from isuctl.deploy import run_check
from isuctl.remote import RemoteError, run_ssh

CHECKLIST_TITLE = "終盤の再起動確認（残りおおよそ40分）"
REBOOT_COMMAND = "sudo -n reboot"
BOOT_ID_COMMAND = (
    "if [ -r /proc/sys/kernel/random/boot_id ]; then "
    "cat /proc/sys/kernel/random/boot_id; "
    "else awk '{print $1}' /proc/uptime; fi"
)
_JINJA_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_HTTP_OK = {"200", "301", "302", "404"}
POLL_INTERVAL_SECONDS = 2.0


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
        "3. 手で起動しなくてもアプリが戻ることを確認する（unit と HTTP）",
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
    if not math.isfinite(wait_seconds) or wait_seconds <= 0:
        raise ValueError("待ち秒数は正の有限な数にしてください")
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
    unit_name = resolve_unit_name()
    for label, order in (("A", first), ("B", second)):
        _reboot_ssh_order(
            config,
            order,
            wait_seconds=wait_seconds,
            sleeper=sleeper,
            ssh_runner=runner,
            unit_name=unit_name,
        )
        checker()
        lines.append(f"順序{label}のあと、再起動と復帰の確認が終わりました。ベンチは手元で実行してください。")
    lines.append("2順序の再起動確認が終わりました。")
    return lines


def resolve_unit_name(cwd: Path | None = None) -> str:
    start = (cwd or Path.cwd()).resolve()
    for path in [start, *start.parents]:
        group_vars = path / "ansible" / "inventory" / "group_vars" / "all.yml"
        if not group_vars.is_file():
            continue
        values = _read_simple_vars(group_vars)
        app_name = values.get("app_name") or "isucon-app"
        unit = values.get("unit_name") or f"{app_name}.service"
        rendered = _render_jinja(unit, {**values, "app_name": app_name})
        if "{{" in rendered or "}}" in rendered:
            raise ValueError(
                f"unit_name を解決できません: {unit}。"
                "ansible/inventory/group_vars/all.yml の値を確認してください。"
            )
        return rendered
    return "isucon-app.service"


def _read_simple_vars(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line or line.startswith("-"):
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if not key or not value:
            continue
        if (value.startswith('"') and value.endswith('"')) or (
            value.startswith("'") and value.endswith("'")
        ):
            value = value[1:-1]
        values[key] = value
    return values


def _render_jinja(template: str, values: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            return match.group(0)
        return values[name]

    rendered = template
    for _ in range(5):
        next_value = _JINJA_RE.sub(replace, rendered)
        if next_value == rendered:
            break
        rendered = next_value
    return rendered


def _reboot_ssh_order(
    config: IsuconConfig,
    order: list[Host],
    *,
    wait_seconds: float,
    sleeper: Callable[[float], None],
    ssh_runner: Callable[..., object],
    unit_name: str,
) -> None:
    for host in order:
        old_boot = _read_boot_id(config, host, ssh_runner=ssh_runner)
        reboot_result = ssh_runner(
            config.ssh, host, REBOOT_COMMAND, check=False
        )
        reboot_rc = getattr(reboot_result, "returncode", 1)
        reboot_err = (getattr(reboot_result, "stderr", "") or "").strip()
        _wait_for_new_boot(
            config,
            host,
            old_boot=old_boot,
            wait_seconds=wait_seconds,
            sleeper=sleeper,
            ssh_runner=ssh_runner,
            reboot_rc=reboot_rc,
            reboot_err=reboot_err,
        )
        _assert_app_back(
            config, host, ssh_runner=ssh_runner, unit_name=unit_name
        )


def _read_boot_id(
    config: IsuconConfig,
    host: Host,
    *,
    ssh_runner: Callable[..., object],
) -> str:
    try:
        result = ssh_runner(config.ssh, host, BOOT_ID_COMMAND, check=False)
    except RemoteError as exc:
        raise RemoteError(
            f"{host.name} の boot_id を読めません: {exc}"
        ) from exc
    returncode = getattr(result, "returncode", 1)
    stdout = (getattr(result, "stdout", "") or "").strip()
    if returncode != 0 or not stdout:
        detail = (getattr(result, "stderr", "") or "").strip() or f"exit {returncode}"
        raise RemoteError(f"{host.name} の boot_id を読めません: {detail}")
    return stdout.splitlines()[-1].strip()


def _wait_for_new_boot(
    config: IsuconConfig,
    host: Host,
    *,
    old_boot: str,
    wait_seconds: float,
    sleeper: Callable[[float], None],
    ssh_runner: Callable[..., object],
    reboot_rc: int,
    reboot_err: str,
) -> None:
    deadline = time.monotonic() + wait_seconds
    last_error = ""
    saw_ssh = False
    while time.monotonic() < deadline:
        try:
            new_boot = _read_boot_id(config, host, ssh_runner=ssh_runner)
        except RemoteError as exc:
            last_error = str(exc)
            sleeper(POLL_INTERVAL_SECONDS)
            continue
        saw_ssh = True
        if new_boot != old_boot:
            return
        last_error = "boot_id が再起動前と同じです"
        sleeper(POLL_INTERVAL_SECONDS)
    reboot_note = ""
    if reboot_rc != 0:
        detail = reboot_err or f"exit {reboot_rc}"
        reboot_note = f" 再起動コマンドは失敗しています（{detail}）。"
    if not saw_ssh:
        raise RemoteError(
            f"{host.name} が再起動後に SSH で戻りませんでした: {last_error}.{reboot_note}"
        )
    raise RemoteError(
        f"{host.name} の再起動を確認できませんでした。"
        f"boot_id が変わりません（待った結果: {last_error}）。{reboot_note}"
    )


def _health_command(host: Host, unit_name: str) -> str:
    roles = set(host.role)
    check_unit = "app" in roles or not roles
    check_http = bool(roles & {"app", "web"}) or not roles
    quoted_unit = "'" + unit_name.replace("'", "'\"'\"'") + "'"
    unit_expr = (
        f"$(systemctl is-active {quoted_unit} 2>/dev/null || echo inactive)"
        if check_unit
        else "skip"
    )
    http_expr = (
        "$(code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 3 "
        "http://127.0.0.1/ 2>/dev/null || true); "
        'if [ -z "$code" ] || [ "$code" = "000" ]; then echo 接続できず; '
        'else echo "$code"; fi)'
        if check_http
        else "skip"
    )
    return f'printf "unit=%s\\nhttp=%s\\n" "{unit_expr}" "{http_expr}"'


def _assert_app_back(
    config: IsuconConfig,
    host: Host,
    *,
    ssh_runner: Callable[..., object],
    unit_name: str,
) -> None:
    command = _health_command(host, unit_name)
    try:
        result = ssh_runner(config.ssh, host, command, check=False)
    except RemoteError as exc:
        raise RemoteError(
            f"{host.name} の復帰確認に失敗しました: {exc}"
        ) from exc
    stdout = getattr(result, "stdout", "") or ""
    values = _parse_health(stdout)
    roles = set(host.role)
    check_unit = "app" in roles or not roles
    check_http = bool(roles & {"app", "web"}) or not roles
    if check_unit and values.get("unit") != "active":
        state = values.get("unit") or "不明"
        raise RemoteError(
            f"{host.name} のアプリ unit が active ではありません"
            f"（probe=unit, state={state}）"
        )
    if check_http and values.get("http") not in _HTTP_OK:
        code = _normalize_http_status(values.get("http") or "")
        raise RemoteError(
            f"{host.name} の HTTP probe が失敗しました（probe=http, status={code}）"
        )


def _normalize_http_status(code: str) -> str:
    text = code.strip()
    if not text or text in {"000", "000000"} or set(text) <= {"0"}:
        return "接続できず"
    return text


def _parse_health(stdout: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    return values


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
