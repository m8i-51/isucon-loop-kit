"""Record a contest-host bench without starting it.

The SSH transport never launches a bench. The operator runs the portal
command, then ``isuctl bench --score`` (or ``--output-file``) appends a
row to ``out/bench-runs.jsonl``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from isuctl.bench_result import parse_bench_output, record_bench_result
from isuctl.build_id import resolve_build_id


def run_ssh_bench_record(
    *,
    score: int | None = None,
    output: str | None = None,
    output_file: Path | None = None,
    passed: bool | None = None,
    build: str | None = None,
    config_path: Path | None = None,
) -> Path:
    text = output or ""
    if output_file is not None:
        if str(output_file) == "-":
            text = sys.stdin.read()
        else:
            if not output_file.is_file():
                raise ValueError(f"ベンチ出力ファイルがありません: {output_file}")
            text = output_file.read_text(encoding="utf-8")
    parsed_score, explicit = parse_bench_output(text) if text else (None, None)
    if score is None:
        score = parsed_score
    if score is None:
        raise ValueError(
            "SSH の isuctl bench は競技サーバでベンチを起動しません。"
            "ポータル等で実行したあと、--score か --output-file で結果を記録してください。"
        )
    if passed is None:
        passed = True if explicit is None else explicit
    build_id = resolve_build_id(build, config_path=config_path)
    return record_bench_result(
        text,
        returncode=0 if passed else 1,
        transport="ssh",
        build=build_id,
        score=score,
        passed=passed,
    )
