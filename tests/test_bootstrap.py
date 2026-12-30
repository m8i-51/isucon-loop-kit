from pathlib import Path
from unittest.mock import patch

import pytest

from isuctl.bootstrap import (
    MYSQL_REMOTE_SNIPPET,
    MYSQL_SYSTEM_PATH,
    NGINX_REMOTE_SNIPPET,
    NGINX_SYSTEM_PATH,
    REMOTE_ISUCTL_DIR,
    run_bootstrap,
    template_path,
)
from isuctl.config import Host, IsuconConfig, ProjectConfig, SshConfig, save_config


def _write_config(tmp_path: Path, *, hosts: list[Host]) -> Path:
    cfg_path = tmp_path / "isucon.toml"
    save_config(
        cfg_path,
        IsuconConfig(
            project=ProjectConfig(name="t", local_dir="./work"),
            ssh=SshConfig(user="isucon", key="/tmp/k"),
            hosts=hosts,
        ),
    )
    return cfg_path


def _probe_line(*, nginx=0, apache=0, mysql=0, postgres=0, httpd=0) -> str:
    return (
        f"nginx={nginx} apache={apache} mysql={mysql} "
        f"postgres={postgres} httpd={httpd}\n"
    )


def test_template_files_exist_and_match_brief():
    nginx = template_path("nginx_ltsv.conf").read_text(encoding="utf-8")
    mysql = template_path("mysql_slow.cnf").read_text(encoding="utf-8")
    assert "log_format ltsv" in nginx
    assert "access_log /var/log/nginx/access.ltsv.log ltsv" in nginx
    assert "size:$body_bytes_sent" in nginx
    assert "slow_query_log = 1" in mysql
    assert "slow_query_log_file = /var/log/mysql/mysql-slow.log" in mysql
    assert "long_query_time = 0.2" in mysql


def test_run_bootstrap_uploads_snippets_and_runs_ssh(tmp_path: Path):
    cfg_path = _write_config(
        tmp_path,
        hosts=[Host(name="app1", host="10.0.0.1", role=["app", "web", "db"])],
    )
    rsync_calls: list[tuple[Path, str]] = []
    ssh_calls: list[tuple[str, bool]] = []

    def fake_rsync_file(ssh, host, local_file, remote_file):
        rsync_calls.append((local_file, remote_file))

    def fake_ssh(ssh, host, cmd, check=True):
        ssh_calls.append((cmd, check))

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        if "nginx=" in cmd or "command -v nginx" in cmd:
            R.stdout = _probe_line(nginx=1, mysql=1)
        return R()

    with (
        patch("isuctl.bootstrap.rsync_file_to_remote", side_effect=fake_rsync_file),
        patch("isuctl.bootstrap.run_ssh", side_effect=fake_ssh),
    ):
        run_bootstrap(cfg_path)

    remote_files = [remote for _, remote in rsync_calls]
    assert NGINX_REMOTE_SNIPPET in remote_files
    assert MYSQL_REMOTE_SNIPPET in remote_files

    mkdir_cmds = [cmd for cmd, _ in ssh_calls if "mkdir" in cmd]
    assert mkdir_cmds
    assert REMOTE_ISUCTL_DIR in mkdir_cmds[0]
    assert "/var/log/nginx" in mkdir_cmds[0]
    assert "/var/log/mysql" in mkdir_cmds[0]

    assert any(NGINX_SYSTEM_PATH in cmd for cmd, _ in ssh_calls)
    assert any(MYSQL_SYSTEM_PATH in cmd for cmd, _ in ssh_calls)
    assert any("nginx" in cmd and "reload" in cmd for cmd, _ in ssh_calls)
    assert any("chmod 644" in cmd for cmd, _ in ssh_calls)
    assert any("restart mysql" in cmd or "restart mysqld" in cmd for cmd, _ in ssh_calls)
    assert any("alp" in cmd for cmd, _ in ssh_calls)
    assert any("pt-query-digest" in cmd or "percona-toolkit" in cmd for cmd, _ in ssh_calls)


def test_run_bootstrap_configures_every_host(tmp_path: Path):
    cfg_path = _write_config(
        tmp_path,
        hosts=[
            Host(name="web1", host="10.0.0.1", role=["app"]),
            Host(name="web2", host="10.0.0.2", role=["app"]),
            Host(name="db1", host="10.0.0.3", role=["app"]),
        ],
    )
    seen_hosts: list[str] = []
    probes = {
        "10.0.0.1": _probe_line(nginx=1),
        "10.0.0.2": _probe_line(nginx=1),
        "10.0.0.3": _probe_line(mysql=1),
    }

    def fake_rsync_file(ssh, host, local_file, remote_file):
        seen_hosts.append(host.host)

    def fake_ssh(ssh, host, cmd, check=True):
        seen_hosts.append(host.host)

        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        if "command -v nginx" in cmd:
            R.stdout = probes[host.host]
        return R()

    with (
        patch("isuctl.bootstrap.rsync_file_to_remote", side_effect=fake_rsync_file),
        patch("isuctl.bootstrap.run_ssh", side_effect=fake_ssh),
    ):
        run_bootstrap(cfg_path)

    assert set(seen_hosts) == {"10.0.0.1", "10.0.0.2", "10.0.0.3"}


def test_run_bootstrap_touches_only_present_service_logs(tmp_path: Path):
    cfg_path = _write_config(
        tmp_path,
        hosts=[
            Host(name="web1", host="10.0.0.1", role=["web"]),
            Host(name="db1", host="10.0.0.3", role=["db"]),
        ],
    )
    cmds: dict[str, list[str]] = {"10.0.0.1": [], "10.0.0.3": []}
    probes = {
        "10.0.0.1": _probe_line(nginx=1),
        "10.0.0.3": _probe_line(mysql=1),
    }

    def fake_ssh(ssh, host, cmd, check=True):
        cmds[host.host].append(cmd)

        class R:
            returncode = 0
            stdout = probes[host.host] if "command -v nginx" in cmd else ""
            stderr = ""

        return R()

    with (
        patch("isuctl.bootstrap.rsync_file_to_remote"),
        patch("isuctl.bootstrap.run_ssh", side_effect=fake_ssh),
    ):
        run_bootstrap(cfg_path)

    web_text = "\n".join(cmds["10.0.0.1"])
    db_text = "\n".join(cmds["10.0.0.3"])
    assert "/var/log/nginx" in web_text
    assert "access.ltsv.log" in web_text
    assert "/var/log/apache2" not in web_text
    assert "/var/log/httpd" not in web_text
    assert "mysql-slow.log" not in web_text
    assert "/var/log/mysql" in db_text
    assert "mysql-slow.log" in db_text
    assert "/var/log/nginx" not in db_text
    assert "access.ltsv.log" not in db_text
    assert "/var/log/apache2" not in db_text
    assert "/var/log/httpd" not in db_text


def test_run_bootstrap_names_failed_host(tmp_path: Path, capsys):
    cfg_path = _write_config(
        tmp_path,
        hosts=[
            Host(name="web1", host="10.0.0.1", role=["web"]),
            Host(name="web2", host="10.0.0.2", role=["web"]),
        ],
    )

    def fake_ssh(ssh, host, cmd, check=True):
        class R:
            returncode = 0
            stdout = ""
            stderr = ""

        if host.name == "web2":
            R.returncode = 255
            R.stderr = "Connection refused"
            return R()
        if "command -v nginx" in cmd:
            R.stdout = _probe_line(nginx=1)
        return R()

    with (
        patch("isuctl.bootstrap.rsync_file_to_remote"),
        patch("isuctl.bootstrap.run_ssh", side_effect=fake_ssh),
        pytest.raises(ValueError, match="web2"),
    ):
        run_bootstrap(cfg_path)

    out = capsys.readouterr().out
    assert "web1:" in out
    assert "web2: 失敗" in out


def test_run_bootstrap_requires_hosts(tmp_path: Path):
    cfg_path = _write_config(tmp_path, hosts=[])
    with pytest.raises(ValueError, match="ホストが1つ以上"):
        run_bootstrap(cfg_path)


def test_run_bootstrap_prints_log_targets(tmp_path: Path, capsys):
    cfg_path = _write_config(
        tmp_path,
        hosts=[Host(name="app1", host="10.0.0.1", role=["app"])],
    )

    def fake_ssh(ssh, host, cmd, check=True):
        class R:
            returncode = 0
            stdout = _probe_line(nginx=1, mysql=1) if "command -v nginx" in cmd else ""
            stderr = ""

        return R()

    with (
        patch("isuctl.bootstrap.rsync_file_to_remote"),
        patch("isuctl.bootstrap.run_ssh", side_effect=fake_ssh),
    ):
        run_bootstrap(cfg_path)

    out = capsys.readouterr().out
    assert MYSQL_REMOTE_SNIPPET in out
    assert "access.ltsv.log" in out
    assert "mysql" in out.lower()
    assert "app1:" in out


def test_cli_bootstrap_command(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    from isuctl.cli import app

    monkeypatch.chdir(tmp_path)
    cfg_path = _write_config(
        tmp_path,
        hosts=[Host(name="app1", host="10.0.0.1", role=["app"])],
    )

    with patch("isuctl.cli.run_bootstrap") as run_bootstrap_mock:
        result = CliRunner().invoke(app, ["bootstrap", "--config", str(cfg_path)])

    assert result.exit_code == 0
    run_bootstrap_mock.assert_called_once_with(cfg_path)
    assert "bootstrap 完了" in result.stdout


def test_run_bootstrap_rerun_is_safe(tmp_path: Path):
    cfg_path = _write_config(
        tmp_path,
        hosts=[Host(name="app1", host="10.0.0.1", role=["app"])],
    )

    def fake_ssh(ssh, host, cmd, check=True):
        class R:
            returncode = 0
            stdout = _probe_line(nginx=1, mysql=1) if "command -v nginx" in cmd else ""
            stderr = ""

        return R()

    with (
        patch("isuctl.bootstrap.rsync_file_to_remote"),
        patch("isuctl.bootstrap.run_ssh", side_effect=fake_ssh),
    ):
        run_bootstrap(cfg_path)
        run_bootstrap(cfg_path)
