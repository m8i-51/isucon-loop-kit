from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from isuctl.cli import app
from isuctl.config import Host, IsuconConfig, ProjectConfig, save_config
from isuctl.reboot_check import (
    POLL_INTERVAL_SECONDS,
    reboot_orders,
    resolve_unit_name,
    run_reboot_check,
)
from isuctl.remote import RemoteError

runner = CliRunner()


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "isucon.toml"
    save_config(
        path,
        IsuconConfig(
            project=ProjectConfig(name="t", local_dir="./work"),
            hosts=[
                Host(name="app1", host="10.0.0.1"),
                Host(name="app2", host="10.0.0.2"),
                Host(name="db1", host="10.0.0.3", role=["db"]),
            ],
        ),
    )
    return path


class FakeFleet:
    def __init__(self) -> None:
        self.boot = {"app1": "boot-a", "app2": "boot-a", "db1": "boot-a"}
        self.reboot_rc = 0
        self.reboot_stderr = ""
        self.delay_boot = 0
        self.pending: dict[str, int] = {}
        self.unit = {"app1": "active", "app2": "active", "db1": "skip"}
        self.http = {"app1": "200", "app2": "200", "db1": "skip"}
        self.seen: list[tuple[str, str]] = []

    def __call__(self, ssh, host, command, check=True):
        self.seen.append((host.name, command))
        if command == "sudo -n reboot":
            if self.reboot_rc == 0:
                if self.delay_boot:
                    self.pending[host.name] = self.delay_boot
                else:
                    self.boot[host.name] = self.boot[host.name] + "-next"
            return SimpleNamespace(
                returncode=self.reboot_rc,
                stderr=self.reboot_stderr,
                stdout="",
            )
        if "boot_id" in command or "/proc/uptime" in command:
            left = self.pending.get(host.name, 0)
            if left:
                self.pending[host.name] = left - 1
                if self.pending[host.name] == 0:
                    self.boot[host.name] = self.boot[host.name] + "-next"
            return SimpleNamespace(
                returncode=0, stderr="", stdout=self.boot[host.name] + "\n"
            )
        if "unit=" in command or "is-active" in command or "curl" in command:
            return SimpleNamespace(
                returncode=0,
                stderr="",
                stdout=f"unit={self.unit[host.name]}\nhttp={self.http[host.name]}\n",
            )
        return SimpleNamespace(returncode=0, stderr="", stdout="")


def test_reboot_orders_are_two_different_sequences():
    hosts = [
        Host(name="app1", host="10.0.0.1"),
        Host(name="app2", host="10.0.0.2"),
    ]
    first, second = reboot_orders(hosts)
    assert [h.name for h in first] == ["app1", "app2"]
    assert [h.name for h in second] == ["app2", "app1"]


def test_reboot_check_default_is_dry_run_and_does_not_ssh(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("ssh")

    monkeypatch.setattr("isuctl.reboot_check.run_ssh", boom)
    lines = run_reboot_check(path, confirm=False)
    text = "\n".join(lines)
    assert "dry-run" in text
    assert "再起動していません" in text
    assert "app1 → app2 → db1" in text
    assert "db1 → app2 → app1" in text


def test_cli_reboot_check_without_confirm_prints_checklist(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("ssh")

    monkeypatch.setattr("isuctl.remote.run_ssh", boom)
    result = runner.invoke(app, ["reboot-check", "--config", str(path)])
    assert result.exit_code == 0, result.stdout
    assert "確認なしでは再起動しません" in result.stdout
    assert "dry-run" in result.stdout


def test_reboot_check_confirm_reboots_in_two_orders_with_fake_ssh(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)
    fleet = FakeFleet()
    checks: list[int] = []
    lines = run_reboot_check(
        path,
        confirm=True,
        wait_seconds=1,
        sleeper=lambda _s: None,
        ssh_runner=fleet,
        check_runner=lambda: checks.append(1),
    )
    reboot_hosts = [name for name, command in fleet.seen if command == "sudo -n reboot"]
    assert reboot_hosts == ["app1", "app2", "db1", "db1", "app2", "app1"]
    assert checks == [1, 1]
    assert "2順序の再起動確認が終わりました" in "\n".join(lines)


def test_reboot_check_fails_when_app_does_not_come_back(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)
    fleet = FakeFleet()
    fleet.unit["app1"] = "inactive"
    fleet.http["app1"] = "000"
    with pytest.raises(RemoteError, match="app1") as caught:
        run_reboot_check(
            path,
            confirm=True,
            wait_seconds=1,
            sleeper=lambda _s: None,
            ssh_runner=fleet,
            check_runner=lambda: None,
        )
    message = str(caught.value)
    assert "unit" in message
    assert "active ではありません" in message


def test_cli_reboot_check_health_failure_is_nonzero(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)
    fleet = FakeFleet()
    fleet.http["app1"] = "000"
    fleet.unit["app1"] = "active"
    monkeypatch.setattr("isuctl.reboot_check.run_ssh", fleet)
    monkeypatch.setattr("isuctl.reboot_check.run_check", lambda **_k: None)
    result = runner.invoke(
        app, ["reboot-check", "--config", str(path), "--confirm", "--wait", "1"]
    )
    assert result.exit_code != 0
    assert "app1" in result.stdout
    assert "HTTP probe" in result.stdout


def test_reboot_check_fails_when_reboot_does_not_happen(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)
    fleet = FakeFleet()
    fleet.reboot_rc = 1
    fleet.reboot_stderr = "sudo: a password is required"
    with pytest.raises(RemoteError, match="app1") as caught:
        run_reboot_check(
            path,
            confirm=True,
            wait_seconds=0.2,
            sleeper=lambda _s: None,
            ssh_runner=fleet,
            check_runner=lambda: None,
        )
    message = str(caught.value)
    assert "boot_id" in message
    assert "再起動コマンドは失敗" in message


def test_reboot_check_waits_out_delayed_reboot(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)
    fleet = FakeFleet()
    fleet.delay_boot = 3
    lines = run_reboot_check(
        path,
        confirm=True,
        wait_seconds=2,
        sleeper=lambda _s: None,
        ssh_runner=fleet,
        check_runner=lambda: None,
    )
    assert "2順序の再起動確認が終わりました" in "\n".join(lines)
    assert fleet.boot["app1"] != "boot-a"


def test_resolve_unit_name_renders_default_all_yml(tmp_path: Path, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    source = repo / "ansible" / "inventory" / "group_vars" / "all.yml"
    dest = tmp_path / "ansible" / "inventory" / "group_vars"
    dest.mkdir(parents=True)
    dest.joinpath("all.yml").write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    text = dest.joinpath("all.yml").read_text(encoding="utf-8")
    assert 'unit_name: "{{ app_name }}.service"' in text
    assert resolve_unit_name() == "isucon-app.service"


def test_reboot_check_uses_rendered_unit_and_quotes_it(tmp_path: Path, monkeypatch):
    repo = Path(__file__).resolve().parents[1]
    source = repo / "ansible" / "inventory" / "group_vars" / "all.yml"
    dest = tmp_path / "ansible" / "inventory" / "group_vars"
    dest.mkdir(parents=True)
    dest.joinpath("all.yml").write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)
    fleet = FakeFleet()
    run_reboot_check(
        path,
        confirm=True,
        wait_seconds=1,
        sleeper=lambda _s: None,
        ssh_runner=fleet,
        check_runner=lambda: None,
    )
    health = [command for _name, command in fleet.seen if "is-active" in command]
    assert health
    for command in health:
        assert "is-active {{" not in command
        assert "is-active 'isucon-app.service'" in command
        assert "is-active {{ app_name }}" not in command


def test_reboot_check_polls_with_a_sensible_interval(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)
    fleet = FakeFleet()
    fleet.reboot_rc = 1
    fleet.reboot_stderr = "denied"
    sleeps: list[float] = []
    with pytest.raises(RemoteError):
        run_reboot_check(
            path,
            confirm=True,
            wait_seconds=0.2,
            sleeper=sleeps.append,
            ssh_runner=fleet,
            check_runner=lambda: None,
        )
    assert sleeps
    assert all(interval == POLL_INTERVAL_SECONDS for interval in sleeps)
    assert POLL_INTERVAL_SECONDS >= 1


def test_http_failure_status_is_readable(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = _config(tmp_path)
    fleet = FakeFleet()
    fleet.unit["app1"] = "active"
    fleet.http["app1"] = "000000"
    with pytest.raises(RemoteError, match="app1") as caught:
        run_reboot_check(
            path,
            confirm=True,
            wait_seconds=1,
            sleeper=lambda _s: None,
            ssh_runner=fleet,
            check_runner=lambda: None,
        )
    message = str(caught.value)
    assert "HTTP probe" in message
    assert "000000" not in message
    assert "接続できず" in message
