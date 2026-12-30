import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from isuctl.analyze import (
    _alp_command,
    _fallback_postgres_summary,
    _fallback_slow_summary,
    _normalize_alp_data,
    aggregate_ltsv_by_uri,
    parse_alp_stdout,
    run_analyze,
)
from isuctl.cli import app

FIXTURES = Path(__file__).parent / "fixtures"


def test_aggregate_ltsv_by_uri_ranks_by_sum_time():
    lines = (FIXTURES / "sample_access.ltsv").read_text(encoding="utf-8").splitlines()
    results = aggregate_ltsv_by_uri(lines)
    assert len(results) == 2
    assert results[0]["uri"] == "/api/foo"
    assert results[0]["sum_time"] == pytest.approx(1.2)
    assert results[0]["count"] == 2
    assert results[1]["uri"] == "/api/bar"
    assert results[1]["sum_time"] == pytest.approx(0.4)


def test_aggregate_ltsv_strips_query_string():
    lines = [
        "uri:/api/app/nearby-chairs?latitude=1&longitude=2\trequest_time:1.0",
        "uri:/api/app/nearby-chairs?latitude=9&longitude=8\trequest_time:2.0",
    ]
    results = aggregate_ltsv_by_uri(lines)
    assert len(results) == 1
    assert results[0]["uri"] == "/api/app/nearby-chairs"
    assert results[0]["count"] == 2
    assert results[0]["sum_time"] == pytest.approx(3.0)


def test_fallback_slow_summary_ranks_by_query_time(tmp_path: Path):
    slow = tmp_path / "mysql-slow.log"
    slow.write_text(
        "\n".join(
            [
                "# Query_time: 0.10  Lock_time: 0.00 Rows_sent: 1  Rows_examined: 1",
                "SELECT * FROM rides WHERE id = 1;",
                "# Query_time: 1.50  Lock_time: 0.00 Rows_sent: 0  Rows_examined: 0",
                "INSERT INTO `chair_locations` VALUES ('a',1),('b',2),('c',3),('d',4);",
                "# Query_time: 0.80  Lock_time: 0.00 Rows_sent: 1  Rows_examined: 10",
                "SELECT id,",
                "       name",
                "FROM chairs",
                "WHERE is_active = TRUE;",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    summary = _fallback_slow_summary(slow)
    assert "FROM chairs WHERE is_active = TRUE" in summary
    assert "SELECT * FROM rides WHERE id = 1" in summary
    assert "chair_locations" not in summary
    assert summary.index("0.8000") < summary.index("0.1000")


def test_run_analyze_python_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "access.log").write_text(
        (FIXTURES / "sample_access.ltsv").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (raw_dir / "mysql-slow.log").write_text(
        (FIXTURES / "sample_slow.log").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    assert out_dir == tmp_path / "out" / "analyze" / "20260809-130000"
    alp = json.loads((out_dir / "alp.json").read_text(encoding="utf-8"))
    assert alp[0]["uri"] == "/api/foo"
    assert alp[0]["sum_time"] == pytest.approx(1.2)

    slow_txt = (out_dir / "slow.txt").read_text(encoding="utf-8")
    assert "pt-query-digest なし" in slow_txt
    assert "SELECT * FROM users" in slow_txt

    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "/api/foo" in summary
    assert "1.200" in summary or "1.2" in summary
    assert "pt-query-digest が使えないため" in summary


def test_run_analyze_uses_latest_raw_dir(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    older = tmp_path / "out" / "raw" / "20260809-100000"
    newer = tmp_path / "out" / "raw" / "20260809-120000"
    for d in (older, newer):
        d.mkdir(parents=True)
        (d / "access.log").write_text(
            (FIXTURES / "sample_access.ltsv").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(None)

    alp = json.loads((out_dir / "alp.json").read_text(encoding="utf-8"))
    assert alp[0]["uri"] == "/api/foo"


def test_run_analyze_requires_raw_dir(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="生ログディレクトリがありません"):
        run_analyze(None)


def test_cli_analyze_command(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()

    with patch("isuctl.cli.run_analyze") as run_analyze_mock:
        run_analyze_mock.return_value = tmp_path / "out" / "analyze" / "20260809-130000"
        result = CliRunner().invoke(app, ["analyze", "--raw-dir", str(raw_dir)])

    assert result.exit_code == 0
    run_analyze_mock.assert_called_once_with(raw_dir, host=None)

    with patch("isuctl.cli.run_analyze") as host_mock:
        host_mock.return_value = tmp_path / "out" / "analyze" / "20260809-130000"
        host_result = CliRunner().invoke(
            app, ["analyze", "--raw-dir", str(raw_dir), "--host", "web1"]
        )
    assert host_result.exit_code == 0
    host_mock.assert_called_once_with(raw_dir, host="web1")


def test_cli_analyze_surfaces_value_error(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with patch("isuctl.cli.run_analyze", side_effect=ValueError("生ログなし")):
        result = CliRunner().invoke(app, ["analyze"])
    assert result.exit_code == 1
    assert "生ログなし" in result.output
    assert "Traceback" not in result.output


def test_normalize_alp_data_accepts_alp_native_keys():
    raw = [{"uri": "/api/foo", "count": 10, "sum": 1.5, "avg": 0.15}]
    normalized = _normalize_alp_data(raw)
    assert normalized[0]["sum_time"] == pytest.approx(1.5)
    assert normalized[0]["avg_time"] == pytest.approx(0.15)


def test_run_analyze_rejects_empty_logs(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)

    with pytest.raises(ValueError, match="access.log / slow log"):
        run_analyze(raw_dir)


def test_run_analyze_allow_empty(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)

    with patch("isuctl.analyze.datetime") as dt:
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir, allow_empty=True)

    assert out_dir == tmp_path / "out" / "analyze" / "20260809-130000"
    alp = json.loads((out_dir / "alp.json").read_text(encoding="utf-8"))
    assert alp == []


def test_alp_command_uses_file_and_ltsv_labels(tmp_path: Path):
    access_log = tmp_path / "access.log"
    cmd = _alp_command(access_log)
    assert cmd[:4] == ["alp", "ltsv", "--file", str(access_log)]
    assert "-f" not in cmd
    assert cmd[cmd.index("--output") + 1] != "json"
    assert cmd[cmd.index("--reqtime-label") + 1] == "request_time"
    assert cmd[cmd.index("--method-label") + 1] == "request_method"
    assert cmd[cmd.index("--format") + 1] == "tsv"


def test_parse_alp_stdout_tsv_with_header():
    text = "count\turi\tsum\tavg\n2\t/api/foo\t1.2\t0.6\n"
    parsed = parse_alp_stdout(text)
    assert parsed is not None
    assert parsed[0]["uri"] == "/api/foo"
    assert parsed[0]["sum"] == "1.2"


def test_parse_alp_stdout_tsv_title_case_header():
    text = "Count\tUri\tSum\tAvg\n2\t/api/foo\t1.2\t0.6\n"
    parsed = parse_alp_stdout(text)
    assert parsed is not None
    assert parsed[0]["uri"] == "/api/foo"
    assert parsed[0]["count"] == "2"
    assert parsed[0]["sum"] == "1.2"


def test_parse_alp_stdout_tsv_header_only_returns_none():
    assert parse_alp_stdout("Count\tUri\tSum\tAvg\n") is None


def test_parse_alp_stdout_json_header_matrix():
    text = (
        '[["count","uri","sum","avg"],'
        '[2,"/api/foo",1.2,0.6]]'
    )
    parsed = parse_alp_stdout(text)
    assert parsed is not None
    assert parsed[0]["uri"] == "/api/foo"
    assert parsed[0]["sum"] == 1.2


def test_run_analyze_falls_back_when_alp_prints_header_only(
    tmp_path: Path, monkeypatch
):
    """alp 1.x title-case TSV with no rows must not crash; use the LTSV fallback."""
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "access.log").write_text(
        (FIXTURES / "sample_access.ltsv").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (raw_dir / "mysql-slow.log").write_text("# empty\n", encoding="utf-8")

    def fake_which(name: str) -> str | None:
        return "/usr/bin/alp" if name == "alp" else None

    with (
        patch("isuctl.analyze.shutil.which", side_effect=fake_which),
        patch("isuctl.analyze.subprocess.run") as run,
        patch("isuctl.analyze.datetime") as dt,
    ):
        run.return_value = type(
            "R", (), {"returncode": 0, "stdout": "Count\tUri\tSum\tAvg\n", "stderr": ""}
        )()
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    alp = json.loads((out_dir / "alp.json").read_text(encoding="utf-8"))
    assert alp[0]["uri"] == "/api/foo"
    assert alp[0]["sum_time"] == pytest.approx(1.2)


def test_run_analyze_falls_back_when_alp_times_are_zero(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "access.log").write_text(
        (FIXTURES / "sample_access.ltsv").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (raw_dir / "mysql-slow.log").write_text("# empty\n", encoding="utf-8")

    alp_tsv = "count\turi\tsum\tavg\n2\t/api/foo\t0\t0\n"

    def fake_which(name: str) -> str | None:
        return "/usr/bin/alp" if name == "alp" else None

    with (
        patch("isuctl.analyze.shutil.which", side_effect=fake_which),
        patch("isuctl.analyze.subprocess.run") as run,
        patch("isuctl.analyze.datetime") as dt,
    ):
        run.return_value = type(
            "R", (), {"returncode": 0, "stdout": alp_tsv, "stderr": ""}
        )()
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    alp = json.loads((out_dir / "alp.json").read_text(encoding="utf-8"))
    assert alp[0]["uri"] == "/api/foo"
    assert alp[0]["sum_time"] == pytest.approx(1.2)


def test_run_analyze_uses_alp_when_times_are_nonzero(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "access.log").write_text(
        (FIXTURES / "sample_access.ltsv").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    alp_tsv = "count\turi\tsum\tavg\n9\t/from-alp\t9.5\t1.0\n"

    def fake_which(name: str) -> str | None:
        return "/usr/bin/alp" if name == "alp" else None

    with (
        patch("isuctl.analyze.shutil.which", side_effect=fake_which),
        patch("isuctl.analyze.subprocess.run") as run,
        patch("isuctl.analyze.datetime") as dt,
    ):
        run.return_value = type(
            "R", (), {"returncode": 0, "stdout": alp_tsv, "stderr": ""}
        )()
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    cmd = run.call_args[0][0]
    assert cmd[2] == "--file"
    alp = json.loads((out_dir / "alp.json").read_text(encoding="utf-8"))
    assert alp[0]["uri"] == "/from-alp"
    assert alp[0]["sum_time"] == pytest.approx(9.5)


SYNTHETIC_POSTGRES_SLOW = """\
2026-08-09 12:00:00.000 UTC [10] LOG:  duration: 10.000 ms  statement: SELECT id FROM accounts WHERE id = 1;
2026-08-09 12:00:01.000 UTC [10] LOG:  duration: 30.000 ms  statement: SELECT id FROM accounts WHERE id = 1;
2026-08-09 12:00:02.000 UTC [11] LOG:  duration: 5.500 ms  execute <unnamed>: UPDATE sessions SET seen_at = now() WHERE id = 2;
2026-08-09 12:00:02.500 UTC [14] app@app LOG:  duration: 475.237 ms  execute stmtcache_1bc66df99f09b4f28d1a460009e9ebfc769f5b7b1788275e: SELECT id FROM users WHERE id=$1 AND status='active' FOR NO KEY UPDATE;
2026-08-09 12:00:02.800 UTC [15] LOG:  duration: 735.570 ms  statement: LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE;
2026-08-09 12:00:03.000 UTC [12] app@app LOG:  duration: 1000.000 ms  statement: SELECT id FROM reports WHERE day = '2026-08-09';
2026-08-09 12:00:04.000 UTC [13] LOG:  duration: 9.000 ms  statement: INSERT INTO events VALUES (1),(2),(3),(4),(5);
"""

SYNTHETIC_MYSQL_SLOW = """\
# Query_time: 0.200000  Lock_time: 0.000000 Rows_sent: 1  Rows_examined: 10
SELECT id FROM accounts WHERE id = 1;
"""


def test_fallback_postgres_summary_ranks_by_total_duration(tmp_path: Path):
    slow = tmp_path / "slow.log"
    slow.write_text(SYNTHETIC_POSTGRES_SLOW, encoding="utf-8")
    summary = _fallback_postgres_summary(slow)
    assert "PostgreSQL slow log" in summary
    assert "pt-query-digest" not in summary
    assert summary.index("FROM reports") < summary.index("FROM accounts")
    assert summary.index("FROM accounts") < summary.index("UPDATE sessions")
    assert "calls=2" in summary
    assert "total_ms=40.000" in summary
    assert "total_ms=1000.000" in summary
    assert "stmtcache_" not in summary
    assert "FROM users" in summary
    assert "total_ms=475.237" in summary
    assert "LOCK TABLE users" in summary
    assert "total_ms=735.570" in summary
    assert "INSERT INTO events" not in summary


def test_run_analyze_postgres_slow_log(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "slow.log").write_text(SYNTHETIC_POSTGRES_SLOW, encoding="utf-8")

    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    slow_txt = (out_dir / "slow.txt").read_text(encoding="utf-8")
    assert "SELECT id FROM reports WHERE day = '2026-08-09'" in slow_txt
    assert "pt-query-digest" not in slow_txt
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "`slow.log`" in summary
    assert "PostgreSQL の slow ログ" in summary


def test_run_analyze_detects_postgres_format_in_mysql_slow_name(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "mysql-slow.log").write_text(SYNTHETIC_POSTGRES_SLOW, encoding="utf-8")

    def fake_which(name: str) -> str | None:
        return "/usr/bin/pt-query-digest" if name == "pt-query-digest" else None

    with (
        patch("isuctl.analyze.shutil.which", side_effect=fake_which),
        patch("isuctl.analyze.subprocess.run") as run,
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    run.assert_not_called()
    slow_txt = (out_dir / "slow.txt").read_text(encoding="utf-8")
    assert "PostgreSQL slow log" in slow_txt
    assert "pt-query-digest" not in slow_txt


def test_run_analyze_mysql_format_in_slow_log_keeps_query_time(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "slow.log").write_text(SYNTHETIC_MYSQL_SLOW, encoding="utf-8")

    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    slow_txt = (out_dir / "slow.txt").read_text(encoding="utf-8")
    assert "Query_time=" in slow_txt
    assert "PostgreSQL slow log" not in slow_txt
    assert "SELECT id FROM accounts WHERE id = 1" in slow_txt


def test_run_analyze_mysql_still_uses_pt_query_digest(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "mysql-slow.log").write_text(SYNTHETIC_MYSQL_SLOW, encoding="utf-8")

    def fake_which(name: str) -> str | None:
        return "/usr/bin/pt-query-digest" if name == "pt-query-digest" else None

    with (
        patch("isuctl.analyze.shutil.which", side_effect=fake_which),
        patch("isuctl.analyze.subprocess.run") as run,
        patch("isuctl.analyze.datetime") as dt,
    ):
        run.return_value = type(
            "R", (), {"returncode": 0, "stdout": "digest output\n", "stderr": ""}
        )()
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    cmd = run.call_args[0][0]
    assert cmd[0] == "pt-query-digest"
    assert "digest output" in (out_dir / "slow.txt").read_text(encoding="utf-8")


def test_run_analyze_includes_mysql_and_postgres_slow_logs(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "mysql-slow.log").write_text(SYNTHETIC_MYSQL_SLOW, encoding="utf-8")
    (raw_dir / "slow.log").write_text(SYNTHETIC_POSTGRES_SLOW, encoding="utf-8")

    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    slow_txt = (out_dir / "slow.txt").read_text(encoding="utf-8")
    assert "# file: mysql-slow.log" in slow_txt
    assert "# file: slow.log" in slow_txt
    assert "Query_time=" in slow_txt
    assert "FROM reports" in slow_txt
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "`mysql-slow.log`" in summary
    assert "`slow.log`" in summary
    assert "pt-query-digest が使えないため" in summary
    assert "PostgreSQL の slow ログ" in summary


def test_run_analyze_uses_pgbadger_when_present(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    slow = raw_dir / "slow.log"
    slow.write_text(SYNTHETIC_POSTGRES_SLOW, encoding="utf-8")

    def fake_which(name: str) -> str | None:
        return "/usr/bin/pgbadger" if name == "pgbadger" else None

    with (
        patch("isuctl.analyze.shutil.which", side_effect=fake_which),
        patch("isuctl.analyze.subprocess.run") as run,
        patch("isuctl.analyze.datetime") as dt,
    ):
        run.return_value = type(
            "R", (), {"returncode": 0, "stdout": "QUERY SUMMARY\n", "stderr": ""}
        )()
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    cmd = run.call_args[0][0]
    assert cmd[0] == "pgbadger"
    assert str(slow) in cmd
    slow_txt = (out_dir / "slow.txt").read_text(encoding="utf-8")
    assert "QUERY SUMMARY" in slow_txt
    assert "PostgreSQL slow log" in slow_txt


def test_run_analyze_falls_back_when_pgbadger_fails(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "slow.log").write_text(SYNTHETIC_POSTGRES_SLOW, encoding="utf-8")

    def fake_which(name: str) -> str | None:
        return "/usr/bin/pgbadger" if name == "pgbadger" else None

    with (
        patch("isuctl.analyze.shutil.which", side_effect=fake_which),
        patch("isuctl.analyze.subprocess.run") as run,
        patch("isuctl.analyze.datetime") as dt,
    ):
        run.return_value = type(
            "R", (), {"returncode": 1, "stdout": "", "stderr": "nope"}
        )()
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    slow_txt = (out_dir / "slow.txt").read_text(encoding="utf-8")
    assert "SELECT id FROM reports" in slow_txt
    assert "手元ツールなし" in slow_txt


def test_run_analyze_sums_per_host_logs_and_ignores_flat_copy(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    raw_dir.mkdir(parents=True)
    (raw_dir / "access.log").write_text(
        "uri:/flat\trequest_time:9.0\n",
        encoding="utf-8",
    )
    web1 = raw_dir / "web1"
    web2 = raw_dir / "web2"
    db1 = raw_dir / "db1"
    db2 = raw_dir / "db2"
    for path in (web1, web2, db1, db2):
        path.mkdir()
    (web1 / "access.log").write_text(
        "uri:/api/foo\trequest_time:1.0\n",
        encoding="utf-8",
    )
    (web2 / "access.log").write_text(
        "uri:/api/foo\trequest_time:2.0\nuri:/api/bar\trequest_time:0.5\n",
        encoding="utf-8",
    )
    (db1 / "mysql-slow.log").write_text(
        "# Query_time: 1.00  Lock_time: 0 Rows_sent: 1 Rows_examined: 1\n"
        "SELECT * FROM alpha;\n",
        encoding="utf-8",
    )
    (db2 / "mysql-slow.log").write_text(
        "# Query_time: 2.00  Lock_time: 0 Rows_sent: 1 Rows_examined: 1\n"
        "SELECT * FROM beta;\n",
        encoding="utf-8",
    )

    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir)

    alp = json.loads((out_dir / "alp.json").read_text(encoding="utf-8"))
    by_uri = {row["uri"]: row for row in alp}
    assert "/flat" not in by_uri
    assert by_uri["/api/foo"]["count"] == 2
    assert by_uri["/api/foo"]["sum_time"] == pytest.approx(3.0)
    assert by_uri["/api/bar"]["sum_time"] == pytest.approx(0.5)
    by_host = json.loads((out_dir / "alp-by-host.json").read_text(encoding="utf-8"))
    assert set(by_host) == {"web1", "web2"}
    assert by_host["web1"][0]["sum_time"] == pytest.approx(1.0)
    slow_txt = (out_dir / "slow.txt").read_text(encoding="utf-8")
    assert "# file: db1/mysql-slow.log" in slow_txt
    assert "# file: db2/mysql-slow.log" in slow_txt
    assert "FROM alpha" in slow_txt
    assert "FROM beta" in slow_txt
    slow_by_host = json.loads((out_dir / "slow-by-host.json").read_text(encoding="utf-8"))
    assert "alpha" in slow_by_host["db1"]
    assert "beta" not in slow_by_host["db1"]
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "対象ホスト: すべて" in summary
    assert "`web1`" in summary and "`web2`" in summary
    scope = json.loads((out_dir / "scope.json").read_text(encoding="utf-8"))
    assert scope["host"] is None
    assert set(scope["hosts"]) == {"web1", "web2", "db1", "db2"}


def test_run_analyze_host_flag_limits_one_host(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    for name, line in (
        ("web1", "uri:/api/foo\trequest_time:1.0\n"),
        ("web2", "uri:/api/bar\trequest_time:2.0\n"),
    ):
        host_dir = raw_dir / name
        host_dir.mkdir(parents=True)
        (host_dir / "access.log").write_text(line, encoding="utf-8")

    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        out_dir = run_analyze(raw_dir, host="web2")

    alp = json.loads((out_dir / "alp.json").read_text(encoding="utf-8"))
    assert [row["uri"] for row in alp] == ["/api/bar"]
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "対象ホスト: `web2`" in summary
    assert "/api/foo" not in summary
    scope = json.loads((out_dir / "scope.json").read_text(encoding="utf-8"))
    assert scope["host"] == "web2"
    assert scope["hosts"] == ["web2"]

    with pytest.raises(ValueError, match="web9"):
        run_analyze(raw_dir, host="web9")


def test_run_analyze_same_second_does_not_replace_earlier_dir(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    raw_dir = tmp_path / "out" / "raw" / "20260809-120000"
    web = raw_dir / "web1"
    db = raw_dir / "db1"
    web.mkdir(parents=True)
    db.mkdir()
    (web / "access.log").write_text(
        "uri:/from-web\trequest_time:1.0\n",
        encoding="utf-8",
    )
    (db / "mysql-slow.log").write_text(
        "# Query_time: 1.00\nSELECT 1;\n",
        encoding="utf-8",
    )

    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-130000"
        first = run_analyze(raw_dir, host="web1")
        second = run_analyze(raw_dir, host="db1")
        dt.now.return_value.strftime.return_value = "20260809-130001"
        third = run_analyze(raw_dir)

    assert first.name == "20260809-130000"
    assert second.name == "20260809-130000-01"
    assert third.name == "20260809-130001"
    names = sorted(
        (path.name for path in (tmp_path / "out" / "analyze").iterdir()),
        reverse=True,
    )
    assert names == ["20260809-130001", "20260809-130000-01", "20260809-130000"]
    first_scope = json.loads((first / "scope.json").read_text(encoding="utf-8"))
    second_scope = json.loads((second / "scope.json").read_text(encoding="utf-8"))
    assert first_scope["host"] == "web1"
    assert second_scope["host"] == "db1"
    assert "/from-web" in (first / "alp.json").read_text(encoding="utf-8")
    assert "/from-web" not in (second / "summary.md").read_text(encoding="utf-8")


def test_cli_analyze_unknown_host_exits_nonzero(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw = tmp_path / "raw"
    (raw / "web1").mkdir(parents=True)
    (raw / "db1").mkdir(parents=True)
    (raw / "web1" / "access.log").write_text(
        "uri:/api/foo\trequest_time:1.0\n", encoding="utf-8"
    )
    (raw / "db1" / "mysql-slow.log").write_text(
        "# Query_time: 1.00\nSELECT 1;\n", encoding="utf-8"
    )

    result = CliRunner().invoke(
        app, ["analyze", "--raw-dir", str(raw), "--host", "nope"]
    )

    assert result.exit_code != 0
    assert "nope" in result.output
    assert "web1" in result.output
    assert "db1" in result.output
    assert "Traceback" not in result.output


def test_run_analyze_partial_pull_is_not_labeled_all_hosts(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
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

    with (
        patch("isuctl.analyze.shutil.which", return_value=None),
        patch("isuctl.analyze.datetime") as dt,
    ):
        dt.now.return_value.strftime.return_value = "20260809-160100"
        out_dir = run_analyze(raw_dir)

    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "対象ホスト: すべて" not in summary
    assert "対象ホスト: 一部" in summary
    assert "`web1`" in summary
    assert "`web2`" in summary
    scope = json.loads((out_dir / "scope.json").read_text(encoding="utf-8"))
    assert scope["complete"] is False
    assert scope["host"] is None
