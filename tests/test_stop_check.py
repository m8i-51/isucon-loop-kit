from pathlib import Path

import pytest
from typer.testing import CliRunner

from isuctl.bench_result import record_bench_result
from isuctl.cli import app
from isuctl.stop_check import (
    KEEP_GOING,
    STOP,
    continuation_threshold,
    decide_stop,
    run_stop_check,
    scores_for_build,
)

runner = CliRunner()


def test_threshold_is_mean_when_one_rerun_remains():
    scores = [100, 200, 300]
    assert continuation_threshold(scores, 1) == 200


def test_threshold_drops_as_remaining_runs_drop():
    scores = [100, 200, 300]
    more = continuation_threshold(scores, 3)
    fewer = continuation_threshold(scores, 1)
    assert more > fewer


def test_stop_when_last_score_meets_threshold():
    decision = decide_stop(
        [100, 200, 300],
        last_score=250,
        remaining_seconds=60,
        run_seconds=60,
        build="abc",
    )
    assert decision.decision == STOP
    assert decision.remaining_runs == 1
    assert decision.threshold == 200


def test_rerun_when_last_score_is_below_threshold():
    decision = decide_stop(
        [100, 200, 300],
        last_score=150,
        remaining_seconds=60,
        run_seconds=60,
        build="abc",
    )
    assert decision.decision == KEEP_GOING


def test_stop_when_no_time_for_another_run():
    decision = decide_stop(
        [100, 200],
        last_score=100,
        remaining_seconds=30,
        run_seconds=60,
        build="abc",
    )
    assert decision.decision == STOP
    assert decision.remaining_runs == 0
    assert decision.threshold is None


def test_scores_for_build_groups_rows():
    rows = [
        {"build": "aaa", "score": 10},
        {"build": "bbb", "score": 99},
        {"build": "aaa", "score": 20},
        {"score": 1},
    ]
    assert scores_for_build(rows, "aaa") == [10, 20]
    assert scores_for_build(rows, "unknown") == [1]


def test_stop_check_reads_jsonl_for_current_build(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    record_bench_result("score: 100\nPASS\n", returncode=0, transport="ssh", build="b1")
    record_bench_result("score: 300\nPASS\n", returncode=0, transport="ssh", build="b1")
    record_bench_result("score: 10\nPASS\n", returncode=0, transport="ssh", build="other")
    decision = run_stop_check(
        remaining_seconds=120,
        run_seconds=60,
        build="b1",
    )
    assert decision.sample_count == 2
    assert decision.last_score == 300
    assert decision.build == "b1"


def test_cli_stop_check_prints_japanese_decision(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        app,
        [
            "stop-check",
            "--remaining",
            "1",
            "--run",
            "1",
            "--scores",
            "100,200,300",
            "--last-score",
            "150",
            "--build",
            "cli",
        ],
    )
    assert result.exit_code == 0, result.stdout
    assert "もう一度回す" in result.stdout
    assert "閾値:" in result.stdout
    assert "判断:" in result.stdout


def test_cli_stop_check_malformed_jsonl_names_file_and_line(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "out" / "bench-runs.jsonl"
    path.parent.mkdir()
    path.write_text("{broken\n", encoding="utf-8")
    result = runner.invoke(
        app, ["stop-check", "--remaining", "1", "--run", "1", "--build", "b"]
    )
    assert result.exit_code != 0
    assert "bench-runs.jsonl:1" in result.stdout
    assert "JSON" in result.stdout
    assert "Expecting" not in result.stdout


def test_cli_stop_check_invalid_utf8(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "out" / "bench-runs.jsonl"
    path.parent.mkdir()
    path.write_bytes(b"\xff\xfe not utf-8\n")
    result = runner.invoke(
        app, ["stop-check", "--remaining", "1", "--run", "1", "--build", "b"]
    )
    assert result.exit_code != 0
    assert "UTF-8" in result.stdout
    assert "bench-runs.jsonl" in result.stdout


def test_cli_stop_check_rejects_nan_and_inf(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for flag in ("nan", "inf"):
        result = runner.invoke(
            app,
            [
                "stop-check",
                "--remaining",
                flag,
                "--run",
                "1",
                "--scores",
                "10,20",
                "--last-score",
                "10",
                "--build",
                "b",
            ],
        )
        assert result.exit_code != 0, result.stdout
        assert "有限" in result.stdout
        assert "nan" not in result.stdout.lower() or "有限" in result.stdout


def test_cli_stop_check_unreadable_file(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "out" / "bench-runs.jsonl"
    path.parent.mkdir()
    path.write_text('{"score": 1, "build": "b"}\n', encoding="utf-8")
    path.chmod(0)
    try:
        path.read_bytes()
    except OSError:
        pass
    else:
        path.chmod(0o644)
        pytest.skip("chmod 000 でも読める環境")
    result = runner.invoke(
        app, ["stop-check", "--remaining", "1", "--run", "1", "--build", "b"]
    )
    path.chmod(0o644)
    assert result.exit_code != 0
    assert "読めません" in result.stdout
    assert "Traceback" not in result.stdout
    assert "bench-runs.jsonl" in result.stdout


def test_cli_stop_check_warns_and_skips_bad_score_type(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "out" / "bench-runs.jsonl"
    path.parent.mkdir()
    path.write_text(
        '{"score": "nope", "build": "b", "passed": true}\n'
        '{"score": 10, "build": "b", "passed": true}\n'
        '{"score": 30, "build": "b", "passed": true}\n',
        encoding="utf-8",
    )
    result = runner.invoke(
        app, ["stop-check", "--remaining", "1", "--run", "1", "--build", "b"]
    )
    assert result.exit_code == 0, result.stdout
    assert "bench-runs.jsonl:1" in result.stdout
    assert "飛ばしました" in result.stdout
    assert "1 件" in result.stdout
    assert "最後のスコア: 30" in result.stdout


def test_cli_stop_check_no_rows_says_what_to_run(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        app, ["stop-check", "--remaining", "1", "--run", "1", "--build", "b"]
    )
    assert result.exit_code != 0
    assert "最後のスコアがありません" in result.stdout
    assert "isuctl bench" in result.stdout


def test_cli_stop_check_single_score_warns_unknown_variance(
    tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(
        app,
        [
            "stop-check",
            "--remaining",
            "1",
            "--run",
            "1",
            "--scores",
            "42",
            "--last-score",
            "42",
            "--build",
            "b",
        ],
    )
    assert result.exit_code == 0, result.stdout
    assert "標本が1件" in result.stdout
    assert "振れはまだ分かりません" in result.stdout

