import json
from pathlib import Path

from typer.testing import CliRunner

from isuctl.cli import app
from isuctl.config import Host, IsuconConfig, ProjectConfig, save_config
from isuctl.ssh_bench import run_ssh_bench_record

runner = CliRunner()


def test_ssh_bench_records_score_and_build(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = run_ssh_bench_record(score=4321, passed=True, build="deadbeef")
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["score"] == 4321
    assert row["passed"] is True
    assert row["transport"] == "ssh"
    assert row["build"] == "deadbeef"
    assert row["timestamp"]


def test_ssh_bench_reads_output_file(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "bench.txt"
    output.write_text('{"pass": true, "score": 77}\n', encoding="utf-8")
    path = run_ssh_bench_record(output_file=output, build="b")
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["score"] == 77
    assert row["passed"] is True


def test_ssh_bench_requires_score_and_does_not_start(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    try:
        run_ssh_bench_record()
    except ValueError as exc:
        assert "起動しません" in str(exc)
    else:
        raise AssertionError("expected ValueError")
    assert not (tmp_path / "out" / "bench-runs.jsonl").exists()


def test_cli_ssh_bench_records_without_starting(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "isucon.toml"
    save_config(
        cfg,
        IsuconConfig(
            project=ProjectConfig(name="t", local_dir="./work"),
            hosts=[Host(name="app1", host="10.0.0.1")],
        ),
    )

    def fail_ssh(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("ssh")

    monkeypatch.setattr("isuctl.remote.run_ssh", fail_ssh)
    missing = runner.invoke(app, ["bench", "--config", str(cfg)])
    assert missing.exit_code == 1
    assert "起動しません" in missing.stdout
    recorded = runner.invoke(
        app, ["bench", "--config", str(cfg), "--score", "55", "--build", "xyz"]
    )
    assert recorded.exit_code == 0, recorded.stdout
    row = json.loads((tmp_path / "out" / "bench-runs.jsonl").read_text(encoding="utf-8"))
    assert row["score"] == 55
    assert row["build"] == "xyz"
    assert row["transport"] == "ssh"
