from pathlib import Path
from types import SimpleNamespace

from typer.testing import CliRunner

from isuctl.cli import app
from isuctl.config import Host, IsuconConfig, ProjectConfig, save_config
from isuctl.reboot_check import reboot_orders, run_reboot_check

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
    seen: list[tuple[str, str]] = []

    def fake_ssh(ssh, host, command, check=True):
        seen.append((host.name, command))
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    checks: list[int] = []

    lines = run_reboot_check(
        path,
        confirm=True,
        wait_seconds=1,
        sleeper=lambda _s: None,
        ssh_runner=fake_ssh,
        check_runner=lambda: checks.append(1),
    )
    reboot_hosts = [name for name, command in seen if command == "sudo -n reboot"]
    assert reboot_hosts == ["app1", "app2", "db1", "db1", "app2", "app1"]
    assert checks == [1, 1]
    assert "2順序の再起動確認が終わりました" in "\n".join(lines)
