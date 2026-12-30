"""Decide whether to rerun the current build or stop.

The final score is the last run. Scores for one build can vary widely, so
the tool uses the recorded scores of that build, the time left, and the
time one run takes. It does not bake contest-specific score numbers in.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from isuctl.bench_result import bench_runs_path
from isuctl.build_id import resolve_build_id
from isuctl.jsonl import read_jsonl_objects, warn_bad_score

KEEP_GOING = "もう一度回す"
STOP = "止める"
NO_LAST_SCORE = (
    "最後のスコアがありません。"
    "isuctl bench --score <点数> か、compose なら isuctl bench で記録してください。"
)


@dataclass(frozen=True)
class StopDecision:
    decision: str
    threshold: float | None
    remaining_runs: int
    last_score: int
    sample_count: int
    build: str
    reason: str
    warnings: tuple[str, ...] = field(default_factory=tuple)


def scores_for_build(
    rows: list[dict[str, Any]], build: str
) -> list[int]:
    scores: list[int] = []
    for row in rows:
        row_build = row.get("build") or "unknown"
        if str(row_build) != build:
            continue
        score = row.get("score")
        if isinstance(score, bool) or not isinstance(score, int):
            continue
        scores.append(score)
    return scores


def last_score_for_build(rows: list[dict[str, Any]], build: str) -> int | None:
    last: int | None = None
    for row in rows:
        row_build = row.get("build") or "unknown"
        if str(row_build) != build:
            continue
        score = row.get("score")
        if isinstance(score, bool) or not isinstance(score, int):
            continue
        last = score
    return last


def continuation_threshold(scores: list[int], remaining_runs: int) -> float:
    """Expected final score if we discard the current last run and use remaining_runs.

    T(1) is the sample mean. T(k) = E[max(X, T(k-1))] under the empirical
    distribution: keep a draw that already beats the value of the leftover
    runs, otherwise continue.
    """
    if remaining_runs <= 0:
        raise ValueError("remaining_runs は 1 以上です")
    if not scores:
        raise ValueError("スコアがありません")
    threshold = sum(scores) / len(scores)
    for _ in range(2, remaining_runs + 1):
        threshold = sum(max(score, threshold) for score in scores) / len(scores)
    return threshold


def _require_finite(name: str, value: float) -> None:
    if not math.isfinite(value):
        raise ValueError(f"{name} は有限な数にしてください")


def decide_stop(
    scores: list[int],
    *,
    last_score: int,
    remaining_seconds: float,
    run_seconds: float,
    build: str,
    warnings: tuple[str, ...] = (),
) -> StopDecision:
    _require_finite("残り時間", remaining_seconds)
    _require_finite("1回の所要時間", run_seconds)
    if run_seconds <= 0:
        raise ValueError("1回の所要時間は正の数にしてください")
    if remaining_seconds < 0:
        raise ValueError("残り時間は 0 以上にしてください")
    extra = list(warnings)
    if len(scores) == 1:
        extra.append(
            "標本が1件だけです。同じビルドの点の振れはまだ分かりません。"
        )
    warn_tuple = tuple(extra)
    if not scores:
        raise ValueError(
            f"ビルド {build} のスコア記録がありません。"
            "isuctl bench で同じビルドの走行を残してください。"
        )
    remaining_runs = int(remaining_seconds // run_seconds)
    if remaining_runs <= 0:
        return StopDecision(
            decision=STOP,
            threshold=None,
            remaining_runs=0,
            last_score=last_score,
            sample_count=len(scores),
            build=build,
            reason="残り時間ではもう1回走れません。最終スコアは最後の走行です。",
            warnings=warn_tuple,
        )
    threshold = continuation_threshold(scores, remaining_runs)
    if last_score >= threshold:
        decision = STOP
        reason = (
            "最後の走行が閾値以上です。最終スコアは最後の走行なので、ここで止めます。"
        )
    else:
        decision = KEEP_GOING
        reason = (
            "最後の走行が閾値未満です。残り回数だけ走らせ直したときの期待値を下回っています。"
        )
    return StopDecision(
        decision=decision,
        threshold=threshold,
        remaining_runs=remaining_runs,
        last_score=last_score,
        sample_count=len(scores),
        build=build,
        reason=reason,
        warnings=warn_tuple,
    )


def _scores_from_jsonl(
    path: Path, build: str
) -> tuple[list[int], int | None, list[str]]:
    loaded = read_jsonl_objects(path)
    warnings = list(loaded.warnings)
    scores: list[int] = []
    last: int | None = None
    skipped_scores = 0
    for lineno, row in loaded.rows:
        row_build = row.get("build") or "unknown"
        if str(row_build) != build:
            continue
        if "score" not in row:
            skipped_scores += 1
            warnings.append(
                f"{path}:{lineno}: スコアが無いので飛ばしました"
            )
            continue
        score = row.get("score")
        if isinstance(score, bool) or not isinstance(score, int):
            skipped_scores += 1
            warn_bad_score(path, lineno, score, warnings)
            continue
        scores.append(score)
        last = score
    if skipped_scores:
        warnings.append(
            f"{path}: スコアとして使えない行を {skipped_scores} 件飛ばしました"
        )
    return scores, last, warnings


def run_stop_check(
    *,
    remaining_seconds: float,
    run_seconds: float,
    build: str | None = None,
    scores: list[int] | None = None,
    last_score: int | None = None,
    config_path: Path | None = None,
    runs_path: Path | None = None,
) -> StopDecision:
    _require_finite("残り時間", remaining_seconds)
    _require_finite("1回の所要時間", run_seconds)
    build_id = resolve_build_id(build, config_path=config_path)
    warnings: list[str] = []
    if scores is None:
        path = runs_path or bench_runs_path()
        scores, recorded_last, warnings = _scores_from_jsonl(path, build_id)
        if last_score is None:
            last_score = recorded_last
        if last_score is None and scores:
            last_score = scores[-1]
    elif last_score is None and scores:
        last_score = scores[-1]
    if last_score is None:
        raise ValueError(NO_LAST_SCORE)
    return decide_stop(
        scores,
        last_score=last_score,
        remaining_seconds=remaining_seconds,
        run_seconds=run_seconds,
        build=build_id,
        warnings=tuple(warnings),
    )


def format_stop_lines(decision: StopDecision) -> list[str]:
    lines = list(decision.warnings)
    lines.extend(
        [
            f"ビルド: {decision.build}",
            f"標本数: {decision.sample_count}",
            f"最後のスコア: {decision.last_score}",
            f"残り走行: {decision.remaining_runs}",
        ]
    )
    if decision.threshold is None:
        lines.append("閾値: なし（再走行できない）")
    else:
        lines.append(f"閾値: {decision.threshold:.1f}")
    lines.append(f"判断: {decision.decision}")
    lines.append(decision.reason)
    lines.append(
        "同じビルドでも走行ごとに点は振れる。最終スコアは最後の走行なので、"
        "残り時間で取り直せる期待値を閾値にする。"
    )
    return lines
