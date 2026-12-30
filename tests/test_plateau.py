import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from typer.testing import CliRunner

from isuctl.bench_result import record_bench_result
from isuctl.cli import app
from isuctl.plateau import KNOB_REVIEW_ITEM, check_plateau, format_plateau_lines

runner = CliRunner()


def _write_run(tmp_path: Path, score: int, stamp: datetime, *, passed: bool = True) -> None:
    path = tmp_path / "out" / "bench-runs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "timestamp": stamp.isoformat(),
        "score": score,
        "passed": passed,
        "transport": "ssh",
        "build": "b",
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def test_plateau_triggers_after_configured_minutes(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    now = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    _write_run(tmp_path, 100, now - timedelta(minutes=40))
    _write_run(tmp_path, 90, now - timedelta(minutes=10))
    status = check_plateau(minutes=30, now=now)
    assert status.triggered is True
    assert status.best_score == 100
    lines = format_plateau_lines(status)
    text = "\n".join(lines)
    assert "見直してください" in text
    assert KNOB_REVIEW_ITEM in text
    assert "調整ノブの固定値と適応値を比べたか" in text


def test_plateau_does_not_trigger_when_best_is_recent(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    now = datetime(2026, 12, 30, 8, 0, tzinfo=UTC)
    _write_run(tmp_path, 100, now - timedelta(minutes=5))
    status = check_plateau(minutes=30, now=now)
    assert status.triggered is False
    assert "まだ見直す時間ではありません" in "\n".join(format_plateau_lines(status))


def test_cli_plateau_check_minutes_option(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    record_bench_result("score: 10\nPASS\n", returncode=0, transport="ssh", build="b")
    result = runner.invoke(app, ["plateau-check", "--minutes", "30"])
    assert result.exit_code == 0, result.stdout
    assert "見直しまでの分数: 30" in result.stdout
    assert (tmp_path / "out" / "plateau-check.json").is_file()
