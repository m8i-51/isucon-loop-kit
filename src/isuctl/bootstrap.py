from __future__ import annotations

import importlib.resources
import shlex
import tempfile
from pathlib import Path

from isuctl.compose_transport import bootstrap_compose
from isuctl.config import Host, IsuconConfig, load_config, save_config, uses_compose
from isuctl.remote import RemoteError, rsync_file_to_remote, run_ssh

REMOTE_ISUCTL_DIR = "/home/isucon/isuctl"
NGINX_REMOTE_SNIPPET = f"{REMOTE_ISUCTL_DIR}/nginx_ltsv.conf"
MYSQL_REMOTE_SNIPPET = f"{REMOTE_ISUCTL_DIR}/mysql_slow.cnf"
APACHE_REMOTE_SNIPPET = f"{REMOTE_ISUCTL_DIR}/apache_ltsv.conf"
NGINX_SYSTEM_PATH = "/etc/nginx/conf.d/isuctl_ltsv.conf"
NGINX_HTTP_D_PATH = "/etc/nginx/http.d/isuctl_ltsv.conf"
MYSQL_SYSTEM_PATH = "/etc/mysql/conf.d/isuctl_slow.cnf"
ALP_VERSION = "1.0.21"
ALP_INSTALL_DIR = "/home/isucon/local/bin"
ACCESS_LTSV_LOG = "/var/log/nginx/access.ltsv.log"
ACCESS_LOG = "/var/log/nginx/access.log"
SLOW_LOG = "/var/log/mysql/mysql-slow.log"
PG_SLOW_THRESHOLD = "200ms"

SERVICE_PROBE = """
nginx=0; apache=0; mysql=0; postgres=0; httpd=0
command -v nginx >/dev/null 2>&1 && nginx=1
if command -v apache2 >/dev/null 2>&1; then apache=1; fi
if command -v httpd >/dev/null 2>&1; then httpd=1; apache=1; fi
if command -v mysqld >/dev/null 2>&1 || command -v mariadbd >/dev/null 2>&1; then mysql=1; fi
if [ "$mysql" != 1 ]; then
  mysql_status=$(systemctl is-active mysql 2>/dev/null || true)
  mysqld_status=$(systemctl is-active mysqld 2>/dev/null || true)
  if [ "$mysql_status" = active ] || [ "$mysqld_status" = active ]; then mysql=1; fi
fi
if command -v psql >/dev/null 2>&1; then postgres=1; fi
if [ "$postgres" != 1 ]; then
  postgres_status=$(systemctl is-active postgresql 2>/dev/null || true)
  if [ "$postgres_status" = active ]; then postgres=1; fi
fi
printf 'nginx=%s apache=%s mysql=%s postgres=%s httpd=%s\\n' "$nginx" "$apache" "$mysql" "$postgres" "$httpd"
"""


def template_path(name: str) -> Path:
    root = importlib.resources.files("isuctl")
    return Path(str(root / "templates" / name))


def _ssh_ok(ssh, host: Host, cmd: str) -> tuple[bool, str]:
    result = run_ssh(ssh, host, cmd, check=False)
    if result.returncode == 0:
        return True, (result.stdout or "").strip()
    detail = (result.stderr or result.stdout or "").strip()
    return False, detail or f"exit {result.returncode}"


def _log_dirs_for(services: dict[str, bool]) -> list[str]:
    dirs: list[str] = []
    if services["nginx"]:
        dirs.append("/var/log/nginx")
    if services["apache"]:
        dirs.append("/var/log/httpd" if services["httpd"] else "/var/log/apache2")
    if services["mysql"]:
        dirs.append("/var/log/mysql")
    return dirs


def _ensure_remote_dirs(ssh, host: Host, services: dict[str, bool]) -> None:
    log_dirs = _log_dirs_for(services)
    mkdir_logs = ""
    if log_dirs:
        joined = " ".join(log_dirs)
        mkdir_logs = f" && (sudo mkdir -p {joined} || mkdir -p {joined} || true)"
    cmd = f"mkdir -p {REMOTE_ISUCTL_DIR}{mkdir_logs}"
    ok, detail = _ssh_ok(ssh, host, cmd)
    if not ok:
        raise RemoteError(detail)


def _upload_if(ssh, host: Host, local_name: str, remote_file: str) -> None:
    rsync_file_to_remote(ssh, host, template_path(local_name), remote_file)


def _deploy_nginx(ssh, host: Host) -> str:
    dest = NGINX_SYSTEM_PATH
    parent_ok, _ = _ssh_ok(ssh, host, "test -d /etc/nginx/conf.d")
    http_d_ok, _ = _ssh_ok(ssh, host, "test -d /etc/nginx/http.d")
    if not parent_ok and http_d_ok:
        dest = NGINX_HTTP_D_PATH
    cmd = (
        f"sudo mkdir -p {shlex.quote(str(Path(dest).parent))} && "
        f"sudo cp {NGINX_REMOTE_SNIPPET} {shlex.quote(dest)} && "
        f"sudo touch {ACCESS_LTSV_LOG} && "
        "sudo nginx -t && sudo systemctl reload nginx"
    )
    ok, detail = _ssh_ok(ssh, host, cmd)
    if not ok:
        raise RemoteError(f"nginx LTSV を入れられませんでした: {detail}")
    return f"nginx LTSV → {ACCESS_LTSV_LOG} ({dest})"


def _apache_paths(httpd: bool) -> tuple[str, str]:
    if httpd:
        return "/etc/httpd/conf.d/isuctl-ltsv.conf", "/var/log/httpd/access_log"
    return "/etc/apache2/conf-enabled/isuctl-ltsv.conf", "/var/log/apache2/access.log"


def _deploy_apache(ssh, host: Host) -> str:
    apache2_ok, _ = _ssh_ok(ssh, host, "test -d /etc/apache2")
    remote_conf, access_log = _apache_paths(httpd=not apache2_ok)
    text = (
        template_path("apache_ltsv.conf")
        .read_text(encoding="utf-8")
        .replace("__ACCESS_LOG__", access_log)
    )
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".conf", delete=False
    ) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        rsync_file_to_remote(ssh, host, tmp_path, APACHE_REMOTE_SNIPPET)
    finally:
        tmp_path.unlink(missing_ok=True)
    quoted_conf = shlex.quote(remote_conf)
    quoted_log = shlex.quote(access_log)
    cmd = (
        f"sudo mkdir -p {shlex.quote(str(Path(remote_conf).parent))} && "
        f"sudo cp {APACHE_REMOTE_SNIPPET} {quoted_conf} && "
        f"sudo touch {quoted_log} && "
        "(sudo apache2ctl graceful || sudo apachectl graceful || sudo httpd -k graceful)"
    )
    ok, detail = _ssh_ok(ssh, host, cmd)
    if not ok:
        raise RemoteError(f"Apache LTSV を入れられませんでした: {detail}")
    return f"Apache LTSV → {access_log} (request_time はマイクロ秒)"


def _deploy_mysql(ssh, host: Host) -> str:
    cmd = (
        f"sudo mkdir -p /etc/mysql/conf.d && "
        f"sudo cp {MYSQL_REMOTE_SNIPPET} {MYSQL_SYSTEM_PATH} && "
        "(sudo systemctl restart mysql || sudo systemctl restart mysqld) && "
        f"(sudo touch {SLOW_LOG} || true) && "
        f"(sudo chmod 644 {SLOW_LOG} || true)"
    )
    ok, detail = _ssh_ok(ssh, host, cmd)
    if not ok:
        raise RemoteError(f"MySQL slow log を入れられませんでした: {detail}")
    return f"MySQL slow log → {SLOW_LOG} (long_query_time=0.2)"


def _deploy_postgres(ssh, host: Host) -> str:
    sql = (
        f"ALTER SYSTEM SET log_min_duration_statement = '{PG_SLOW_THRESHOLD}'; "
        "SELECT pg_reload_conf();"
    )
    cmd = f"sudo -u postgres psql -v ON_ERROR_STOP=1 -c {shlex.quote(sql)}"
    ok, detail = _ssh_ok(ssh, host, cmd)
    if not ok:
        raise RemoteError(f"PostgreSQL slow log を入れられませんでした: {detail}")
    return f"PostgreSQL log_min_duration_statement={PG_SLOW_THRESHOLD}"


def _fix_log_permissions(ssh, host: Host, services: dict[str, bool]) -> None:
    dirs = _log_dirs_for(services)
    files: list[str] = []
    if services["nginx"]:
        files.extend([ACCESS_LTSV_LOG, ACCESS_LOG])
    if services["apache"]:
        files.append(
            "/var/log/httpd/access_log"
            if services["httpd"]
            else "/var/log/apache2/access.log"
        )
    if services["mysql"]:
        files.append(SLOW_LOG)
    if not dirs and not files:
        return
    parts: list[str] = []
    if dirs:
        parts.append(f"sudo chmod 755 {' '.join(dirs)} 2>/dev/null || true")
    if files:
        joined = " ".join(files)
        parts.append(f"sudo touch {joined} 2>/dev/null || true")
        parts.append(f"sudo chmod 644 {joined} 2>/dev/null || true")
    run_ssh(ssh, host, "; ".join(parts), check=False)


def _install_alp(ssh, host: Host) -> None:
    cmd = (
        f"if command -v alp >/dev/null 2>&1 || [ -x {ALP_INSTALL_DIR}/alp ]; then exit 0; fi; "
        "ARCH=$(uname -m); "
        "case \"$ARCH\" in "
        "x86_64) ALP_ARCH=amd64 ;; "
        "aarch64|arm64) ALP_ARCH=arm64 ;; "
        "*) echo \"bootstrap: alp 非対応アーキテクチャ: $ARCH\"; exit 0 ;; "
        "esac; "
        f"URL=\"https://github.com/tkuchiki/alp/releases/download/v{ALP_VERSION}/alp_linux_${{ALP_ARCH}}.tar.gz\"; "
        "TMP=$(mktemp -d); "
        "if curl -fsSL \"$URL\" -o \"$TMP/alp.tar.gz\"; then "
        f"mkdir -p {ALP_INSTALL_DIR} && "
        "tar xzf \"$TMP/alp.tar.gz\" -C \"$TMP\" && "
        f"install \"$TMP/alp\" {ALP_INSTALL_DIR}/alp; "
        "else "
        f"echo \"bootstrap: alp のダウンロード失敗: $URL\"; "
        "fi; "
        "rm -rf \"$TMP\""
    )
    run_ssh(ssh, host, cmd, check=False)


def _install_pt_query_digest(ssh, host: Host) -> None:
    cmd = (
        "if command -v pt-query-digest >/dev/null 2>&1; then exit 0; fi; "
        "if command -v apt-get >/dev/null 2>&1; then "
        "sudo apt-get update -qq >/tmp/isuctl-apt-update.log 2>&1 || true; "
        "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y percona-toolkit >/tmp/isuctl-pt-install.log 2>&1 || "
        "echo 'bootstrap: apt install percona-toolkit 失敗 (/tmp/isuctl-pt-install.log を確認)'; "
        "else "
        "echo 'bootstrap: pt-query-digest がなく apt-get も使えません'; "
        "fi"
    )
    run_ssh(ssh, host, cmd, check=False)


def _parse_probe(stdout: str) -> dict[str, bool]:
    flags = {"nginx": False, "apache": False, "mysql": False, "postgres": False, "httpd": False}
    line = ""
    for raw in stdout.splitlines():
        if "nginx=" in raw:
            line = raw.strip()
    if not line:
        return flags
    for part in line.split():
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key in flags:
            flags[key] = value.strip() == "1"
    return flags


def _bootstrap_one(
    config: IsuconConfig, host: Host, config_path: Path
) -> list[str]:
    ssh = config.ssh
    probe = run_ssh(ssh, host, SERVICE_PROBE, check=False)
    if probe.returncode != 0:
        detail = (probe.stderr or probe.stdout or "").strip() or (
            f"exit {probe.returncode}"
        )
        raise RemoteError(f"サービス確認に失敗しました: {detail}")
    services = _parse_probe(probe.stdout or "")
    notes: list[str] = []
    _ensure_remote_dirs(ssh, host, services)

    if services["nginx"]:
        _upload_if(ssh, host, "nginx_ltsv.conf", NGINX_REMOTE_SNIPPET)
        notes.append(_deploy_nginx(ssh, host))
        _install_alp(ssh, host)
    elif services["apache"]:
        notes.append(_deploy_apache(ssh, host))
        if host.access_time_unit == "s":
            host.access_time_unit = "us"
            save_config(config_path, config)
        _install_alp(ssh, host)
    else:
        notes.append("web サーバが見つからないので LTSV はスキップしました")

    if services["mysql"]:
        _upload_if(ssh, host, "mysql_slow.cnf", MYSQL_REMOTE_SNIPPET)
        notes.append(_deploy_mysql(ssh, host))
        _install_pt_query_digest(ssh, host)
    elif services["postgres"]:
        notes.append(_deploy_postgres(ssh, host))
    else:
        notes.append("DB サーバが見つからないので slow log はスキップしました")

    _fix_log_permissions(ssh, host, services)
    return notes


def run_bootstrap(config_path: Path) -> None:
    config = load_config(config_path)
    if uses_compose(config):
        bootstrap_compose(config_path)
        return
    if not config.hosts:
        raise ValueError("config にホストが1つ以上必要です")

    print(
        f"MySQL slow query snippet 先: {MYSQL_REMOTE_SNIPPET}\n"
        f"Nginx LTSV アクセスログ先: {ACCESS_LTSV_LOG}"
    )
    failed: list[str] = []
    for host in config.hosts:
        try:
            notes = _bootstrap_one(config, host, config_path)
        except (RemoteError, OSError, ValueError) as exc:
            failed.append(host.name)
            print(f"{host.name}: 失敗 ({exc})")
            continue
        print(f"{host.name}: " + " / ".join(notes))

    if failed:
        raise ValueError("bootstrap に失敗したホスト: " + ", ".join(failed))
