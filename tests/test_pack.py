import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from isuctl.bench_result import record_bench_result
from isuctl.cli import app
from isuctl.config import (
    ComposeConfig,
    Host,
    IsuconConfig,
    ProjectConfig,
    SshConfig,
    save_config,
)
from isuctl.pack import (
    SQL_DISPLAY_MAX_CHARS,
    _extract_sql_lines,
    _find_candidate_files,
    _find_schema_file,
    _format_top_sqls,
    normalize_alp_entry,
    run_pack,
)

REQUIRED_HEADINGS = [
    "# ISUCON 分析パック",
    "## ベンチ",
    "## 遅いエンドポイント",
    "## 遅い SQL",
    "## 候補コード位置",
    "## スキーマ抜粋",
    "## 次の仮説",
]


def _write_config(tmp_path: Path, local_dir: Path) -> Path:
    cfg_path = tmp_path / "isucon.toml"
    save_config(
        cfg_path,
        IsuconConfig(
            project=ProjectConfig(name="t", local_dir=str(local_dir)),
            ssh=SshConfig(user="isucon", key="/tmp/k"),
            hosts=[Host(name="app1", host="10.0.0.1", role=["app"])],
        ),
    )
    return cfg_path


def test_normalize_alp_entry_python_fallback_shape():
    entry = {"uri": "/api/foo", "count": 2, "sum_time": 1.2, "avg_time": 0.6}
    normalized = normalize_alp_entry(entry)
    assert normalized["uri"] == "/api/foo"
    assert normalized["count"] == 2
    assert normalized["sum_time"] == pytest.approx(1.2)
    assert normalized["avg_time"] == pytest.approx(0.6)


def test_normalize_alp_entry_alp_native_shape():
    entry = {"uri": "/api/bar", "count": 5, "sum": 2.5, "avg": 0.5}
    normalized = normalize_alp_entry(entry)
    assert normalized["uri"] == "/api/bar"
    assert normalized["count"] == 5
    assert normalized["sum_time"] == pytest.approx(2.5)
    assert normalized["avg_time"] == pytest.approx(0.5)


def test_run_pack_writes_required_headings(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    (work / "main.go").write_text(
        "package main\nfunc fooHandler() {}\nfunc usersQuery() {}",
        encoding="utf-8",
    )
    schema_dir = work / "sql"
    schema_dir.mkdir(parents=True)
    (schema_dir / "schema.sql").write_text(
        "CREATE TABLE users (id INT PRIMARY KEY);\nCREATE TABLE items (id INT);",
        encoding="utf-8",
    )

    analyze_dir = tmp_path / "out" / "analyze" / "20260809-130000"
    analyze_dir.mkdir(parents=True)
    alp_data = [
        {"uri": "/api/foo", "count": 2, "sum_time": 1.2, "avg_time": 0.6},
        {"uri": "/api/bar", "count": 1, "sum_time": 0.4, "avg_time": 0.4},
    ]
    (analyze_dir / "alp.json").write_text(json.dumps(alp_data), encoding="utf-8")
    (analyze_dir / "slow.txt").write_text(
        "SELECT * FROM users WHERE id = 1;\nSELECT * FROM items WHERE user_id = 1;",
        encoding="utf-8",
    )
    (analyze_dir / "summary.md").write_text("# 解析サマリ\n", encoding="utf-8")

    cfg_path = _write_config(tmp_path, work)
    pack_path = run_pack(cfg_path, analyze_dir)

    assert pack_path == tmp_path / "out" / "pack.md"
    content = pack_path.read_text(encoding="utf-8")
    for heading in REQUIRED_HEADINGS:
        assert heading in content
    assert "/api/foo" in content
    assert "users" in content
    assert "main.go" in content
    assert "CREATE TABLE users" in content
    assert "- [ ]" in content


def test_run_pack_uses_latest_analyze_dir(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()

    older = tmp_path / "out" / "analyze" / "20260809-100000"
    newer = tmp_path / "out" / "analyze" / "20260809-120000"
    for d in (older, newer):
        d.mkdir(parents=True)
        (d / "alp.json").write_text("[]", encoding="utf-8")
        (d / "slow.txt").write_text("", encoding="utf-8")
        (d / "summary.md").write_text("# 解析サマリ\n", encoding="utf-8")

    alp_data = [{"uri": "/only-new", "count": 1, "sum_time": 9.9, "avg_time": 9.9}]
    (newer / "alp.json").write_text(json.dumps(alp_data), encoding="utf-8")

    cfg_path = _write_config(tmp_path, work)
    pack_path = run_pack(cfg_path, None)
    content = pack_path.read_text(encoding="utf-8")
    assert "/only-new" in content


def test_run_pack_requires_analyze_dir(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    cfg_path = _write_config(tmp_path, work)
    with pytest.raises(ValueError, match="analyze ディレクトリがありません"):
        run_pack(cfg_path, None)


def test_run_pack_rejects_missing_analyze_dir(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    cfg_path = _write_config(tmp_path, work)
    missing = tmp_path / "out" / "analyze" / "missing"
    with pytest.raises(ValueError, match="analyze ディレクトリがありません"):
        run_pack(cfg_path, missing)


def test_run_pack_rejects_non_directory_analyze_dir(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    cfg_path = _write_config(tmp_path, work)
    not_dir = tmp_path / "out" / "analyze.txt"
    not_dir.parent.mkdir(parents=True)
    not_dir.write_text("not a dir", encoding="utf-8")
    with pytest.raises(ValueError, match="ディレクトリではありません"):
        run_pack(cfg_path, not_dir)


def test_run_pack_resolves_relative_local_dir_from_cwd(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    schema_dir = work / "sql"
    schema_dir.mkdir(parents=True)
    (schema_dir / "schema.sql").write_text(
        "CREATE TABLE users (id INT PRIMARY KEY);",
        encoding="utf-8",
    )

    analyze_dir = tmp_path / "out" / "analyze" / "20260809-130000"
    analyze_dir.mkdir(parents=True)
    (analyze_dir / "alp.json").write_text("[]", encoding="utf-8")
    (analyze_dir / "slow.txt").write_text("", encoding="utf-8")
    (analyze_dir / "summary.md").write_text("# 解析サマリ\n", encoding="utf-8")

    cfg_path = _write_config(tmp_path, Path("./work"))
    pack_path = run_pack(cfg_path, analyze_dir)
    content = pack_path.read_text(encoding="utf-8")
    assert "CREATE TABLE users" in content


def test_cli_pack_command(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg_path = tmp_path / "isucon.toml"
    analyze_dir = tmp_path / "out" / "analyze" / "20260809-130000"

    with patch("isuctl.cli.run_pack") as run_pack_mock:
        run_pack_mock.return_value = tmp_path / "out" / "pack.md"
        result = CliRunner().invoke(
            app,
            ["pack", "--config", str(cfg_path), "--analyze-dir", str(analyze_dir)],
        )

    assert result.exit_code == 0
    run_pack_mock.assert_called_once_with(cfg_path, analyze_dir, host=None)
    assert "パック出力" in result.stdout


def test_run_pack_aggregates_by_default_and_filters_host(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    analyze_dir = tmp_path / "out" / "analyze" / "20260809-130000"
    analyze_dir.mkdir(parents=True)
    (analyze_dir / "alp.json").write_text(
        json.dumps(
            [{"uri": "/api/foo", "count": 3, "sum_time": 3.0, "avg_time": 1.0}]
        ),
        encoding="utf-8",
    )
    (analyze_dir / "alp-by-host.json").write_text(
        json.dumps(
            {
                "web1": [
                    {"uri": "/api/foo", "count": 1, "sum_time": 1.0, "avg_time": 1.0}
                ],
                "web2": [
                    {"uri": "/api/foo", "count": 2, "sum_time": 2.0, "avg_time": 1.0}
                ],
            }
        ),
        encoding="utf-8",
    )
    (analyze_dir / "slow.txt").write_text(
        "# file: db1/mysql-slow.log\n\nSELECT * FROM alpha;\n"
        "# file: db2/mysql-slow.log\n\nSELECT * FROM beta;\n",
        encoding="utf-8",
    )
    (analyze_dir / "slow-by-host.json").write_text(
        json.dumps(
            {
                "db1": "SELECT * FROM alpha;\n",
                "db2": "SELECT * FROM beta;\n",
            }
        ),
        encoding="utf-8",
    )
    cfg_path = _write_config(tmp_path, work)
    content = run_pack(cfg_path, analyze_dir).read_text(encoding="utf-8")
    assert "対象ホスト: すべて" in content
    assert "`web1`" in content
    assert "`web2`" in content
    assert "| 1 | `/api/foo` | 3 |" in content
    assert "alpha" in content
    assert "beta" in content

    one = run_pack(cfg_path, analyze_dir, host="web1").read_text(encoding="utf-8")
    assert "対象ホスト: `web1`" in one
    assert "| 1 | `/api/foo` | 1 |" in one
    assert "alpha" not in one
    assert "beta" not in one

    db_only = run_pack(cfg_path, analyze_dir, host="db2").read_text(encoding="utf-8")
    assert "beta" in db_only
    assert "alpha" not in db_only
    with pytest.raises(ValueError, match="web9"):
        run_pack(cfg_path, analyze_dir, host="web9")


def test_find_schema_file_accepts_numbered_schema(tmp_path: Path):
    sql_dir = tmp_path / "sql"
    sql_dir.mkdir()
    schema = sql_dir / "1-schema.sql"
    schema.write_text("CREATE TABLE users (id INT);\n", encoding="utf-8")
    (sql_dir / "2-master-data.sql").write_text("INSERT INTO users VALUES (1);\n", encoding="utf-8")
    found = _find_schema_file(tmp_path)
    assert found == schema


def test_find_candidate_files_ignores_dot_git(tmp_path: Path):
    (tmp_path / "app.go").write_text("func nearbyChairs() {}\n", encoding="utf-8")
    git_obj = tmp_path / ".git" / "objects" / "ab"
    git_obj.mkdir(parents=True)
    (git_obj / "cdef").write_text("nearbyChairs binary garbage\n", encoding="utf-8")
    node = tmp_path / "node_modules" / "pkg"
    node.mkdir(parents=True)
    (node / "index.js").write_text("nearbyChairs()\n", encoding="utf-8")

    matches = _find_candidate_files(tmp_path, ["nearbyChairs"])
    assert matches == ["app.go"]


def test_extract_sql_lines_truncates_giant_inserts():
    giant = "INSERT INTO `chair_locations` VALUES " + ("('x')," * 5000)
    sqls = _extract_sql_lines(giant + "\nSELECT * FROM rides WHERE id = 1;\n")
    assert sqls == ["SELECT * FROM rides WHERE id = 1"]
    formatted = _format_top_sqls(sqls)
    assert "SELECT * FROM rides WHERE id = 1" in formatted
    assert len(formatted) < 2000


def test_extract_sql_lines_fingerprints_literals():
    text = "\n".join(
        [
            "SELECT * FROM chair_locations WHERE chair_id = 'aaa' ORDER BY created_at DESC LIMIT 1;",
            "SELECT * FROM chair_locations WHERE chair_id = 'bbb' ORDER BY created_at DESC LIMIT 1;",
            "SELECT * FROM rides WHERE id = 1;",
        ]
    )
    sqls = _extract_sql_lines(text)
    assert len(sqls) == 2
    assert "chair_locations" in sqls[0]
    assert "rides" in sqls[1]



def test_extract_sql_lines_from_postgres_duration_summary():
    text = "\n".join(
        [
            "# PostgreSQL slow log。duration 合計順（log_min_duration_statement）",
            "# 手元ツールなし。行単位で集計しました",
            "",
            "1. calls=21 total_ms=36398.667 mean_ms=1733.270",
            "LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE;",
            "",
            "2. calls=8 total_ms=1541.845 mean_ms=192.731",
            "SELECT id FROM users WHERE id=$1 AND status='active' FOR NO KEY UPDATE;",
        ]
    )
    sqls = _extract_sql_lines(text)
    assert sqls[0] == "LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE"
    assert "FOR NO KEY UPDATE" in sqls[1]
    formatted = _format_top_sqls(sqls)
    assert "LOCK TABLE users" in formatted
    assert "FOR NO KEY UPDATE" in formatted


def _write_analyze(
    path: Path,
    *,
    uri: str,
    summary: str,
    scope: dict | None = None,
) -> None:
    path.mkdir(parents=True)
    rows = [{"uri": uri, "count": 1, "sum_time": 1.0, "avg_time": 1.0}]
    (path / "alp.json").write_text(json.dumps(rows), encoding="utf-8")
    (path / "slow.txt").write_text("", encoding="utf-8")
    (path / "summary.md").write_text(summary, encoding="utf-8")
    if scope is not None:
        (path / "scope.json").write_text(
            json.dumps(scope), encoding="utf-8"
        )


def test_default_pack_prefers_newest_all_hosts_dir(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    older = tmp_path / "out" / "analyze" / "20260809-100000"
    newer = tmp_path / "out" / "analyze" / "20260809-120000"
    _write_analyze(
        older,
        uri="/from-all",
        summary="- 対象ホスト: すべて（`web1`, `db1`）\n",
        scope={"host": None, "hosts": ["db1", "web1"]},
    )
    _write_analyze(
        newer,
        uri="/from-db",
        summary="- 対象ホスト: `db1`\n",
        scope={"host": "db1", "hosts": ["db1"]},
    )
    content = run_pack(_write_config(tmp_path, work), None).read_text(encoding="utf-8")
    assert "/from-all" in content
    assert "/from-db" not in content
    assert "対象ホスト: すべて" in content
    assert "のみ" not in content


def test_default_pack_skips_legacy_host_limited_summary(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    older = tmp_path / "out" / "analyze" / "20260809-100000"
    newer = tmp_path / "out" / "analyze" / "20260809-120000"
    _write_analyze(
        older,
        uri="/from-all",
        summary="- 対象ホスト: すべて（`web1`）\n",
    )
    _write_analyze(
        newer,
        uri="/from-one",
        summary="- 対象ホスト: `web1`\n",
    )
    content = run_pack(_write_config(tmp_path, work), None).read_text(encoding="utf-8")
    assert "/from-all" in content
    assert "/from-one" not in content
    assert "対象ホスト: すべて" in content


def test_default_pack_reaggregates_raw_when_only_host_limited(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    raw = tmp_path / "out" / "raw" / "20260809-090000"
    for name, uri in (("web1", "/from-web"), ("web2", "/from-web2")):
        host_dir = raw / name
        host_dir.mkdir(parents=True)
        (host_dir / "access.log").write_text(
            f"uri:{uri}\trequest_time:1.0\n", encoding="utf-8"
        )
    limited = tmp_path / "out" / "analyze" / "20260809-100000"
    _write_analyze(
        limited,
        uri="/only-web1",
        summary="- 対象ホスト: `web1`\n",
        scope={"host": "web1", "hosts": ["web1"]},
    )
    with patch("isuctl.analyze.shutil.which", return_value=None):
        content = run_pack(_write_config(tmp_path, work), None).read_text(
            encoding="utf-8"
        )
    assert "`/from-web`" in content
    assert "`/from-web2`" in content
    assert "/only-web1" not in content
    assert "対象ホスト: すべて" in content


def test_default_pack_labels_host_limited_dir_when_raw_is_missing(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    limited = tmp_path / "out" / "analyze" / "20260809-100000"
    _write_analyze(
        limited,
        uri="/only-db",
        summary="- 対象ホスト: `db1`\n",
        scope={"host": "db1", "hosts": ["db1"]},
    )
    content = run_pack(_write_config(tmp_path, work), None).read_text(encoding="utf-8")
    assert "対象ホスト: すべて" not in content
    assert "`db1` のみ" in content
    assert "/only-db" in content


def test_explicit_host_limited_dir_is_not_called_all(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    limited = tmp_path / "out" / "analyze" / "20260809-100000"
    _write_analyze(
        limited,
        uri="/only-db",
        summary="- 対象ホスト: `db1`\n",
        scope={"host": "db1", "hosts": ["db1"]},
    )
    content = run_pack(_write_config(tmp_path, work), limited).read_text(
        encoding="utf-8"
    )
    assert "対象ホスト: すべて" not in content
    assert "`db1` のみ" in content


def test_single_host_all_hosts_analyze_still_says_all(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    analyze_dir = tmp_path / "out" / "analyze" / "20260809-100000"
    _write_analyze(
        analyze_dir,
        uri="/only",
        summary="- 対象ホスト: すべて（`web1`）\n",
        scope={"host": None, "hosts": ["web1"]},
    )
    content = run_pack(_write_config(tmp_path, work), analyze_dir).read_text(
        encoding="utf-8"
    )
    assert "対象ホスト: すべて" in content
    assert "のみ" not in content


def test_pack_host_ignores_newer_other_host_dir(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    older = tmp_path / "out" / "analyze" / "20260809-100000"
    newer = tmp_path / "out" / "analyze" / "20260809-120000"
    older.mkdir(parents=True)
    (older / "alp.json").write_text(
        json.dumps(
            [
                {"uri": "/web1", "count": 1, "sum_time": 1.0, "avg_time": 1.0},
                {"uri": "/web2", "count": 1, "sum_time": 2.0, "avg_time": 2.0},
            ]
        ),
        encoding="utf-8",
    )
    (older / "alp-by-host.json").write_text(
        json.dumps(
            {
                "web1": [{"uri": "/web1", "count": 1, "sum_time": 1.0, "avg_time": 1.0}],
                "web2": [{"uri": "/web2", "count": 1, "sum_time": 2.0, "avg_time": 2.0}],
            }
        ),
        encoding="utf-8",
    )
    (older / "slow.txt").write_text("", encoding="utf-8")
    (older / "scope.json").write_text(
        json.dumps({"host": None, "hosts": ["web1", "web2"]}), encoding="utf-8"
    )
    _write_analyze(
        newer,
        uri="/only-web1",
        summary="- 対象ホスト: `web1`\n",
        scope={"host": "web1", "hosts": ["web1"]},
    )
    (newer / "alp-by-host.json").write_text(
        json.dumps(
            {"web1": [{"uri": "/only-web1", "count": 1, "sum_time": 1.0, "avg_time": 1.0}]}
        ),
        encoding="utf-8",
    )
    content = run_pack(_write_config(tmp_path, work), None, host="web2").read_text(
        encoding="utf-8"
    )
    assert "/web2" in content
    assert "/only-web1" not in content
    assert "対象ホスト: `web2`" in content


def test_pack_shows_bench_score_for_both_transports(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    analyze_dir = tmp_path / "out" / "analyze" / "20260809-100000"
    _write_analyze(
        analyze_dir,
        uri="/api/foo",
        summary="- 対象ホスト: すべて（`web1`）\n",
        scope={"host": None, "hosts": ["web1"]},
    )
    ssh_cfg = _write_config(tmp_path, work)
    compose_cfg = tmp_path / "compose.toml"
    save_config(
        compose_cfg,
        IsuconConfig(
            project=ProjectConfig(name="t", local_dir=str(work)),
            compose=ComposeConfig(project_dir=str(tmp_path)),
            hosts=[Host(name="web1", host="web", role=["web"], transport="compose")],
        ),
    )

    missing = run_pack(ssh_cfg, analyze_dir).read_text(encoding="utf-8")
    assert "記録がありません" in missing
    assert missing.index("## ベンチ") < missing.index("## 遅いエンドポイント")

    path = record_bench_result(
        '{"pass": true, "score": 4321}\n', returncode=0, transport="compose"
    )
    recorded = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    for cfg in (ssh_cfg, compose_cfg):
        content = run_pack(cfg, analyze_dir).read_text(encoding="utf-8")
        assert "4321" in content
        assert "成功" in content
        assert recorded["timestamp"] in content
        assert content.index("## ベンチ") < content.index("対象ホスト:")

    failed = record_bench_result(
        "noise 200\n", returncode=1, transport="ssh"
    )
    failed_row = json.loads(failed.read_text(encoding="utf-8").splitlines()[-1])
    content = run_pack(ssh_cfg, analyze_dir).read_text(encoding="utf-8")
    assert "読み取れませんでした" in content
    assert "失敗" in content
    assert failed_row["timestamp"] in content
    assert "4321" not in content


def test_cli_pack_unknown_host_exits_nonzero(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    analyze_dir = tmp_path / "out" / "analyze" / "20260809-100000"
    analyze_dir.mkdir(parents=True)
    (analyze_dir / "alp.json").write_text("[]", encoding="utf-8")
    (analyze_dir / "slow.txt").write_text("", encoding="utf-8")
    (analyze_dir / "alp-by-host.json").write_text(
        json.dumps({"web1": [], "db1": []}), encoding="utf-8"
    )
    (analyze_dir / "slow-by-host.json").write_text(
        json.dumps({"db1": "SELECT 1;\n"}), encoding="utf-8"
    )
    cfg = _write_config(tmp_path, work)
    result = CliRunner().invoke(
        app,
        [
            "pack",
            "--config",
            str(cfg),
            "--analyze-dir",
            str(analyze_dir),
            "--host",
            "nope",
        ],
    )
    assert result.exit_code != 0
    assert "nope" in result.output
    assert "web1" in result.output
    assert "db1" in result.output
    assert "Traceback" not in result.output


def test_pack_unknown_host_skips_legacy_flat_analyze(
    tmp_path: Path, monkeypatch
):
    """An empty pre-split analyze dir must not hide newer host names."""
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    legacy = tmp_path / "out" / "analyze" / "20260809-100000"
    legacy.mkdir(parents=True)
    (legacy / "alp.json").write_text("[]\n", encoding="utf-8")
    (legacy / "slow.txt").write_text("", encoding="utf-8")
    (legacy / "alp-by-host.json").write_text("{}\n", encoding="utf-8")
    (legacy / "slow-by-host.json").write_text("{}\n", encoding="utf-8")
    (legacy / "summary.md").write_text("# 解析サマリ\n", encoding="utf-8")

    newer = tmp_path / "out" / "analyze" / "20260809-120000"
    newer.mkdir(parents=True)
    (newer / "alp.json").write_text(
        json.dumps(
            [{"uri": "/web1", "count": 1, "sum_time": 1.0, "avg_time": 1.0}]
        ),
        encoding="utf-8",
    )
    (newer / "slow.txt").write_text("SELECT 1;\n", encoding="utf-8")
    (newer / "alp-by-host.json").write_text(
        json.dumps(
            {
                "web1": [
                    {"uri": "/web1", "count": 1, "sum_time": 1.0, "avg_time": 1.0}
                ]
            }
        ),
        encoding="utf-8",
    )
    (newer / "slow-by-host.json").write_text(
        json.dumps({"db1": "SELECT 1;\n"}),
        encoding="utf-8",
    )
    (newer / "scope.json").write_text(
        json.dumps({"host": None, "hosts": ["db1", "web1"]}),
        encoding="utf-8",
    )
    (newer / "summary.md").write_text(
        "- 対象ホスト: すべて（`web1`, `db1`）\n",
        encoding="utf-8",
    )
    raw_host = tmp_path / "out" / "raw" / "20260809-110000" / "web2"
    raw_host.mkdir(parents=True)
    (raw_host / "access.log").write_text(
        "uri:/from-raw\trequest_time:1.0\n",
        encoding="utf-8",
    )

    cfg = _write_config(tmp_path, work)
    analyze_root = tmp_path / "out" / "analyze"
    before = {path.name for path in analyze_root.iterdir()}
    with patch("isuctl.analyze.shutil.which", return_value=None):
        result = CliRunner().invoke(
            app, ["pack", "--config", str(cfg), "--host", "nope"]
        )
    assert result.exit_code != 0
    assert "(なし)" not in result.output
    assert "web2" in result.output
    assert "Traceback" not in result.output
    assert {path.name for path in analyze_root.iterdir()} == before


def test_pack_reaggregates_one_raw_once(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    raw = tmp_path / "out" / "raw" / "20260809-110000"
    for name, uri in (("web1", "/from-web1"), ("web2", "/from-web2")):
        host_dir = raw / name
        host_dir.mkdir(parents=True)
        (host_dir / "access.log").write_text(
            f"uri:{uri}\trequest_time:1.0\n",
            encoding="utf-8",
        )
    cfg = _write_config(tmp_path, work)
    analyze_root = tmp_path / "out" / "analyze"
    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        first = run_pack(cfg, None, host="web2")
        created = {path.name for path in analyze_root.iterdir()}
        second = run_pack(cfg, None, host="web2")
        again = {path.name for path in analyze_root.iterdir()}
    assert created == {"20260809-130000"}
    assert again == created
    text = second.read_text(encoding="utf-8")
    assert "`/from-web2`" in text
    assert first == second


def test_pack_reuses_all_hosts_dir_for_the_same_raw(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    raw = tmp_path / "out" / "raw" / "20260809-110000" / "web2"
    raw.mkdir(parents=True)
    (raw / "access.log").write_text(
        "uri:/from-web2\trequest_time:1.0\n",
        encoding="utf-8",
    )
    analyze_dir = tmp_path / "out" / "analyze" / "20260809-120000"
    _write_analyze(
        analyze_dir,
        uri="/from-web2",
        summary="- 対象ホスト: すべて（`web2`）\n",
        scope={
            "host": None,
            "hosts": ["web2"],
            "raw": "raw/20260809-110000",
        },
    )
    (analyze_dir / "alp-by-host.json").write_text(
        json.dumps(
            {
                "web2": [
                    {"uri": "/from-web2", "count": 1, "sum_time": 1.0, "avg_time": 1.0}
                ]
            }
        ),
        encoding="utf-8",
    )
    cfg = _write_config(tmp_path, work)
    with patch("isuctl.analyze.shutil.which", return_value=None):
        run_pack(cfg, None, host="web2")
    assert [path.name for path in (tmp_path / "out" / "analyze").iterdir()] == [
        "20260809-120000"
    ]


def test_plain_pack_does_not_call_partial_pull_all_hosts(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    raw_dir = tmp_path / "out" / "raw" / "20260809-160000"
    (raw_dir / "web1").mkdir(parents=True)
    (raw_dir / "web1" / "access.log").write_text(
        "uri:/api/foo\trequest_time:1.0\n", encoding="utf-8"
    )
    (raw_dir / "pull-status.json").write_text(
        json.dumps(
            {
                "complete": False,
                "expected": ["web1", "web2"],
                "pulled": ["web1"],
                "unreachable": ["web2"],
                "no_logs": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    cfg = _write_config(tmp_path, work)
    with patch("isuctl.analyze.shutil.which", return_value=None):
        content = run_pack(cfg, None).read_text(encoding="utf-8")
    assert "対象ホスト: すべて" not in content
    assert "対象ホスト: 一部" in content
    assert "`web2`" in content


def _write_raw_host(raw_dir: Path, host: str, uri: str, count_marker: str) -> None:
    host_dir = raw_dir / host
    host_dir.mkdir(parents=True, exist_ok=True)
    (host_dir / "access.log").write_text(
        f"uri:{uri}\trequest_time:1.0\tmarker:{count_marker}\n",
        encoding="utf-8",
    )


def _write_pull_status(raw_dir: Path, *, complete: bool, unreachable: list[str]) -> None:
    (raw_dir / "pull-status.json").write_text(
        json.dumps(
            {
                "complete": complete,
                "expected": ["web1", "web2"],
                "pulled": ["web1"] if unreachable else ["web1", "web2"],
                "unreachable": unreachable,
                "no_logs": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )


def test_plain_pack_follows_newest_raw_across_partial_and_healthy_pulls(
    tmp_path: Path, monkeypatch
):
    from isuctl.analyze import run_analyze

    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    cfg = _write_config(tmp_path, work)

    raw1 = tmp_path / "out" / "raw" / "20260809-100000"
    _write_raw_host(raw1, "web1", "/old-web1", "old")
    _write_raw_host(raw1, "web2", "/old-web2", "old")
    _write_pull_status(raw1, complete=True, unreachable=[])
    with patch("isuctl.analyze.shutil.which", return_value=None):
        run_analyze(raw1)
        complete_pack = run_pack(cfg, None).read_text(encoding="utf-8")
    assert "対象ホスト: すべて" in complete_pack
    assert "/old-web1" in complete_pack
    assert "/old-web2" in complete_pack

    raw2 = tmp_path / "out" / "raw" / "20260809-110000"
    _write_raw_host(raw2, "web1", "/partial-web1", "partial")
    _write_pull_status(raw2, complete=False, unreachable=["web2"])
    with patch("isuctl.analyze.shutil.which", return_value=None):
        partial_analyze = run_analyze(raw2)
        summary = (partial_analyze / "summary.md").read_text(encoding="utf-8")
        assert "対象ホスト: 一部" in summary
        partial_pack = run_pack(cfg, None).read_text(encoding="utf-8")
    assert "対象ホスト: すべて" not in partial_pack
    assert "対象ホスト: 一部" in partial_pack
    assert "`web2`" in partial_pack
    assert "/partial-web1" in partial_pack
    assert "/old-web1" not in partial_pack
    assert "/old-web2" not in partial_pack

    # Drop the partial analyze so plain pack must rebuild from the newest raw.
    for path in (tmp_path / "out" / "analyze").iterdir():
        summary_path = path / "summary.md"
        if summary_path.is_file() and "一部" in summary_path.read_text(encoding="utf-8"):
            shutil.rmtree(path)
    with patch("isuctl.analyze.shutil.which", return_value=None):
        rebuilt = run_pack(cfg, None).read_text(encoding="utf-8")
    assert "対象ホスト: 一部" in rebuilt
    assert "/partial-web1" in rebuilt
    assert "/old-web2" not in rebuilt

    healthy = run_pack(cfg, None, host="web1").read_text(encoding="utf-8")
    assert "対象ホスト: `web1`" in healthy
    assert "一部" in healthy
    assert "`web2`" in healthy
    with pytest.raises(ValueError, match="web2.*接続できませんでした"):
        run_pack(cfg, None, host="web2")

    raw3 = tmp_path / "out" / "raw" / "20260809-120000"
    _write_raw_host(raw3, "web1", "/new-web1", "new")
    _write_raw_host(raw3, "web2", "/new-web2", "new")
    _write_pull_status(raw3, complete=True, unreachable=[])
    with patch("isuctl.analyze.shutil.which", return_value=None):
        fresh_pack = run_pack(cfg, None).read_text(encoding="utf-8")
    assert "対象ホスト: すべて" in fresh_pack
    assert "/new-web1" in fresh_pack
    assert "/new-web2" in fresh_pack
    assert "/partial-web1" not in fresh_pack
    assert "/old-web1" not in fresh_pack
    host_pack = run_pack(cfg, None, host="web2").read_text(encoding="utf-8")
    assert "対象ホスト: `web2`" in host_pack
    assert "一部" not in host_pack
    assert "/new-web2" in host_pack
