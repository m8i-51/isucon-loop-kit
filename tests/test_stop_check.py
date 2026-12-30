from pathlib import Path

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
