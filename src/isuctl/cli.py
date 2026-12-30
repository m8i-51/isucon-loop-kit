from collections.abc import Callable
from pathlib import Path

import typer

from isuctl import __version__
from isuctl.analyze import run_analyze
from isuctl.bench_note import (
    compare_score,
    format_comparison_lines,
    format_history_lines,
    read_scores,
    run_bench_note,
)
from isuctl.bootstrap import run_bootstrap
from isuctl.compose_transport import run_bench
from isuctl.config import (
    Host,
    IsuconConfig,
    ProjectConfig,
    SshConfig,
    config_uses_compose,
    default_config_path,
    save_config,
)
from isuctl.deploy import DeployBlockedError, run_check, run_deploy, run_provision
from isuctl.discover import run_discover
from isuctl.ensure_access import run_ensure_access
from isuctl.pack import run_pack
from isuctl.plateau import (
    DEFAULT_PLATEAU_MINUTES,
    check_plateau,
    format_plateau_lines,
    write_plateau_marker,
)
from isuctl.pull import run_pull
from isuctl.reboot_check import run_reboot_check
from isuctl.remote import RemoteError
from isuctl.rollback import run_rollback
from isuctl.snapshot import run_snapshot
from isuctl.ssh_bench import run_ssh_bench_record
from isuctl.stop_check import format_stop_lines, run_stop_check
from isuctl.sync_down import run_sync_down

app = typer.Typer(add_completion=False, no_args_is_help=True)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


def _compose_config(path: Path) -> Path | None:
    """Return path when it selects the compose transport.

    A missing file stays on the SSH+Ansible path. A file that exists but cannot
    be parsed raises, so a broken compose config cannot fall through to ansible.
    """
    if not path.is_file():
        return None
    try:
        if config_uses_compose(path):
            return path
    except (OSError, ValueError) as exc:
        raise RemoteError(f"設定を読めません: {path}: {exc}") from exc
    return None


def _cli_call[T](fn: Callable[..., T], *args: object, **kwargs: object) -> T:
    try:
        return fn(*args, **kwargs)
    except (typer.Exit, SystemExit):
        # typer.Exit is a RuntimeError. Re-raise it before the handler below
        # so a deliberate exit is not printed and replaced.
        raise
    except (DeployBlockedError, RemoteError, ValueError, RuntimeError, OSError) as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(1) from exc


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True
    ),
) -> None:
    """ISUCON 計測→改善ループ用キット。デプロイは ansible（isuctl deploy/check/provision）。"""


@app.command("init-config")
def init_config(
    name: str = typer.Option("isucon", help="プロジェクト名"),
    host: str = typer.Option(..., help="プライマリホストの IP / DNS"),
    user: str = typer.Option("isucon", help="SSH ユーザー"),
    key: str = typer.Option("~/.ssh/id_ed25519", help="SSH 秘密鍵パス"),
    bootstrap_user: str = typer.Option(
        "ubuntu", help="AMI 初期ユーザー（ensure-access で鍵をコピーする元）"
    ),
) -> None:
    """isucon.toml を新規作成する。"""
    path = default_config_path()
    if path.exists():
        typer.secho(f"すでに存在します: {path}", fg=typer.colors.RED)
        raise typer.Exit(1)
    cfg = IsuconConfig(
        project=ProjectConfig(name=name, local_dir="./work"),
        ssh=SshConfig(user=user, key=key, bootstrap_user=bootstrap_user),
        hosts=[Host(name="app1", host=host, role=["app", "web", "db"])],
    )
    save_config(path, cfg)
    typer.echo(f"作成しました: {path}")


@app.command("ensure-access")
def ensure_access(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
) -> None:
    """bootstrap_user (ubuntu) の SSH 鍵を競技ユーザー (isucon) へコピーする。"""
    if _cli_call(_compose_config, config) is not None:
        typer.echo("compose transport では SSH の鍵配布は不要です")
        return
    _cli_call(run_ensure_access, config)


@app.command("discover")
def discover(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
) -> None:
    """リモートを探索して roles / remote_app_dir を埋める。"""
    cfg = _cli_call(run_discover, config)
    for h in cfg.hosts:
        roles = ", ".join(h.role) or "(なし)"
        typer.echo(
            f"{h.name} ({h.host}): roles=[{roles}] remote_app_dir={h.remote_app_dir}"
        )
    typer.echo(f"更新しました: {config}")


@app.command("sync-down")
def sync_down(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
) -> None:
    """EC2 から手元へコードを取得する。"""
    local_dir = _cli_call(run_sync_down, config)
    typer.echo(f"同期先: {local_dir}")


@app.command("deploy")
def deploy(
    branch: str = typer.Option(
        ..., "--branch", "-b", help="デプロイする git branch / SHA"
    ),
    limit: str | None = typer.Option(
        None, "--limit", help="Ansible --limit (例: s1,s2)"
    ),
    config: Path = typer.Option(
        default_config_path(),
        "--config",
        "-c",
        help="isucon.toml（[compose] のとき compose deploy。無ければ ansible）",
    ),
) -> None:
    """ansible/playbooks/deploy.yml、または compose build + up でデプロイする。"""
    compose_path = _cli_call(_compose_config, config)
    if compose_path is None:
        _cli_call(run_deploy, None, branch=branch, limit=limit)
    else:
        _cli_call(run_deploy, compose_path, branch=branch, limit=limit)
    typer.echo(f"デプロイ完了 branch={branch}")


@app.command("check")
def check(
    limit: str | None = typer.Option(None, "--limit", help="Ansible --limit / compose の host 名"),
    config: Path = typer.Option(
        default_config_path(),
        "--config",
        "-c",
        help="isucon.toml（[compose] のときだけ使う）",
    ),
) -> None:
    """ansible/playbooks/check.yml、または compose の稼働確認。"""
    compose_path = _cli_call(_compose_config, config)
    if compose_path is None:
        _cli_call(run_check, limit=limit)
    else:
        _cli_call(run_check, limit=limit, config_path=compose_path)
    typer.echo("check 完了")


@app.command("provision")
def provision(
    limit: str | None = typer.Option(None, "--limit", help="Ansible --limit / compose の host 名"),
    config: Path = typer.Option(
        default_config_path(),
        "--config",
        "-c",
        help="isucon.toml（[compose] のときだけ使う）",
    ),
) -> None:
    """ansible/playbooks/init.yml、または compose up --build。"""
    compose_path = _cli_call(_compose_config, config)
    if compose_path is None:
        _cli_call(run_provision, limit=limit)
    else:
        _cli_call(run_provision, limit=limit, config_path=compose_path)
    typer.echo("provision 完了")


@app.command("rollback")
def rollback(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
    git_ref: str = typer.Option("HEAD~1", "--ref", help="戻す git ref"),
    limit: str | None = typer.Option(None, "--limit", help="Ansible --limit"),
    force: bool = typer.Option(False, "--force", help="ready / dirty ガードを無視する"),
) -> None:
    """work/ を git reset したあと、その SHA を ansible deploy する。"""
    _cli_call(run_rollback, config, git_ref=git_ref, force=force, limit=limit)
    typer.echo(f"{git_ref} へロールバックしてデプロイしました")


@app.command("bootstrap")
def bootstrap(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
) -> None:
    """nginx LTSV / MySQL slow / alp / pt-query-digest などを初期配備する。"""
    _cli_call(run_bootstrap, config)
    typer.echo("bootstrap 完了")


@app.command("snapshot")
def snapshot(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
    label: str | None = typer.Option(
        None, "--label", "-l", help="任意のスナップショット名"
    ),
) -> None:
    """リモートに復元ポイントを作る。"""
    remote_path = _cli_call(run_snapshot, config, label=label)
    typer.echo(f"snapshot: {remote_path}")


@app.command("pull")
def pull(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
) -> None:
    """リモートからログを取得する。"""
    raw_dir = _cli_call(run_pull, config)
    typer.echo(f"取得先: {raw_dir}")


@app.command("analyze")
def analyze(
    raw_dir: Path | None = typer.Option(
        None, "--raw-dir", help="生ログディレクトリ（省略時は最新の out/raw/*）"
    ),
    host: str | None = typer.Option(
        None,
        "--host",
        help="このホストのログだけを集計する。省略時は全 web / db",
    ),
) -> None:
    """alp / slow 解析を実行する。"""
    out = _cli_call(run_analyze, raw_dir, host=host)
    typer.echo(f"解析結果: {out}")


@app.command("pack")
def pack(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
    analyze_dir: Path | None = typer.Option(
        None,
        "--analyze-dir",
        help="解析結果ディレクトリ（省略時は最新の全ホスト解析。無ければ raw から再集計）",
    ),
    host: str | None = typer.Option(
        None,
        "--host",
        help="このホストの集計だけを pack する。省略時は全 web / db",
    ),
) -> None:
    """Cursor 用の分析パックを作る。"""
    path = _cli_call(run_pack, config, analyze_dir, host=host)
    typer.echo(f"パック出力: {path}")


@app.command("bench")
def bench(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
    score: int | None = typer.Option(
        None, "--score", help="SSH のとき記録するスコア。ベンチは起動しない"
    ),
    output_file: Path | None = typer.Option(
        None,
        "--output-file",
        help="SSH のときベンチ出力を読むファイル。- で標準入力",
    ),
    build: str | None = typer.Option(
        None, "--build", help="記録に付けるビルド / commit id。省略時は git HEAD"
    ),
    passed: bool | None = typer.Option(
        None, "--passed/--failed", help="SSH のとき成否。省略時は出力から読む"
    ),
) -> None:
    """compose ではベンチを実行して記録する。SSH では起動せず結果だけ記録する。

    記録は pack がどちらの transport でも読む。行にはビルド id が付く。
    """
    compose_path = _cli_call(_compose_config, config)
    if compose_path is not None:
        _cli_call(run_bench, compose_path)
        typer.echo("bench 完了")
        return
    path = _cli_call(
        run_ssh_bench_record,
        score=score,
        output_file=output_file,
        passed=passed,
        build=build,
        config_path=config if config.is_file() else None,
    )
    typer.echo(f"記録しました: {path}")


@app.command("stop-check")
def stop_check(
    remaining: float = typer.Option(
        ..., "--remaining", help="残り時間（分）"
    ),
    run: float = typer.Option(
        ..., "--run", help="1回のベンチに要する時間（分）"
    ),
    build: str | None = typer.Option(
        None, "--build", help="対象ビルド。省略時は git HEAD"
    ),
    last_score: int | None = typer.Option(
        None, "--last-score", help="最後のスコア。省略時は記録の末尾"
    ),
    scores: str | None = typer.Option(
        None, "--scores", help="カンマ区切りのスコア。省略時は bench-runs.jsonl"
    ),
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
) -> None:
    """同じビルドの点の振れと残り時間から、もう一度回すか止めるかを出す。"""
    parsed_scores = None
    if scores is not None:
        try:
            parsed_scores = [int(part.strip()) for part in scores.split(",") if part.strip()]
        except ValueError as exc:
            typer.secho("スコアは整数のカンマ区切りです", fg=typer.colors.RED)
            raise typer.Exit(1) from exc
    decision = _cli_call(
        run_stop_check,
        remaining_seconds=remaining * 60.0,
        run_seconds=run * 60.0,
        build=build,
        scores=parsed_scores,
        last_score=last_score,
        config_path=config if config.is_file() else None,
    )
    for line in format_stop_lines(decision):
        if "飛ばしました" in line or "標本が1件" in line:
            typer.secho(line, fg=typer.colors.YELLOW)
        else:
            typer.echo(line)


@app.command("plateau-check")
def plateau_check(
    minutes: float = typer.Option(
        DEFAULT_PLATEAU_MINUTES,
        "--minutes",
        help="ベストがこの分数動かなければ見直しを促す",
    ),
) -> None:
    """ベストが止まっているときだけ、新鮮な目での見直しを促す。毎手の門ではない。"""
    status = _cli_call(check_plateau, minutes=minutes)
    write_plateau_marker(status)
    for line in format_plateau_lines(status):
        if (
            (status.triggered and line.startswith("ベストの点"))
            or "飛ばしました" in line
        ):
            typer.secho(line, fg=typer.colors.YELLOW)
        else:
            typer.echo(line)


@app.command("reboot-check")
def reboot_check(
    config: Path = typer.Option(
        default_config_path(), "--config", "-c", help="isucon.toml のパス"
    ),
    confirm: bool = typer.Option(
        False,
        "--confirm",
        help="付けるとホストを再起動する。省略時は手順の印刷だけ",
    ),
    wait: float = typer.Option(
        180, "--wait", help="再起動後に SSH が戻るまで待つ秒数"
    ),
) -> None:
    """終盤の再起動確認。既定は dry-run。--confirm なしでは再起動しない。"""
    lines = _cli_call(
        run_reboot_check, config, confirm=confirm, wait_seconds=wait
    )
    for line in lines:
        typer.echo(line)


@app.command("bench-note")
def bench_note(
    score: int | None = typer.Argument(
        None, help="ベンチマークスコア（省略時は対話入力）"
    ),
    note: str = typer.Option("", "--note", "-n", help="任意メモ"),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="低下時の確認プロンプトをスキップする"
    ),
) -> None:
    """ベンチ後のスコアをユーザー報告として履歴に残す。"""
    history = read_scores()
    for line in format_history_lines(history):
        typer.echo(line)

    if score is None:
        score = typer.prompt("ベンチ後のスコアを入力してください", type=int)

    comparison = compare_score(score, history)
    for line in format_comparison_lines(comparison):
        if line.startswith("注意:"):
            typer.secho(line, fg=typer.colors.YELLOW)
        else:
            typer.echo(line)

    if (
        comparison.is_regression_vs_previous
        and not yes
        and not typer.confirm("前回より低いスコアを記録しますか?", default=True)
    ):
        typer.echo("記録をキャンセルしました")
        raise typer.Exit(1)

    path = run_bench_note(score, note=note)
    typer.echo(f"記録先: {path}")
