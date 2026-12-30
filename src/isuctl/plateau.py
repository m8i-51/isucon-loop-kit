"""Prompt a fresh-eyes review when the best score has stalled.

This is not a per-step gate. Call it when you want to know whether the
plateau window has elapsed. Default window is 30 minutes.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from isuctl.bench_note import scores_path
from isuctl.bench_result import bench_runs_path
from isuctl.jsonl import read_jsonl_objects, warn_bad_score
from isuctl.paths import out_dir

DEFAULT_PLATEAU_MINUTES = 30
KNOB_REVIEW_ITEM = "調整ノブの固定値と適応値を比べたか"

REVIEW_ITEMS = (
    "N+1",
    "ロック待ち",
    "契約違反の匂い",
    "cold / warm",
    "ベンチ側の振る舞い",
    "ホストの外の上限",
    "アプリの中の層",
    "台ごとの差と役割",
    KNOB_REVIEW_ITEM,
)


@dataclass(frozen=True)
class PlateauStatus:
    triggered: bool
    minutes: float
    best_score: int | None
    best_at: datetime | None
    stalled_minutes: float | None
    source: str
    warnings: tuple[str, ...] = field(default_factory=tuple)


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _events_from_jsonl(
    path: Path, *, require_passed: bool
) -> tuple[list[tuple[datetime, int]], list[str]]:
    loaded = read_jsonl_objects(path)
    warnings = list(loaded.warnings)
    events: list[tuple[datetime, int]] = []
    skipped = 0
    for lineno, row in loaded.rows:
        if require_passed and row.get("passed") is False:
            continue
        score = row.get("score")
        stamp = _parse_timestamp(row.get("timestamp"))
        if isinstance(score, bool) or not isinstance(score, int):
            skipped += 1
            warn_bad_score(path, lineno, score, warnings)
            continue
        if stamp is None:
            skipped += 1
            warnings.append(
                f"{path}:{lineno}: 時刻が読めないので飛ばしました"
            )
            continue
        events.append((stamp, score))
    if skipped:
        warnings.append(f"{path}: 使えない行を {skipped} 件飛ばしました")
    events.sort(key=lambda item: item[0])
    return events, warnings


def _score_events() -> tuple[list[tuple[datetime, int]], str, list[str]]:
    bench_path = bench_runs_path()
    events, warnings = _events_from_jsonl(bench_path, require_passed=True)
    if events:
        return events, "bench-runs", warnings
    score_path = scores_path()
    note_events, note_warnings = _events_from_jsonl(score_path, require_passed=False)
    return note_events, "scores", warnings + note_warnings


def best_improvement(
    events: list[tuple[datetime, int]],
) -> tuple[int | None, datetime | None]:
    best: int | None = None
    best_at: datetime | None = None
    for stamp, score in events:
        if best is None or score > best:
            best = score
            best_at = stamp
    return best, best_at


def check_plateau(
    *,
    minutes: float = DEFAULT_PLATEAU_MINUTES,
    now: datetime | None = None,
) -> PlateauStatus:
    if not math.isfinite(minutes) or minutes <= 0:
        raise ValueError("停滞とみなす分数は正の有限な数にしてください")
    events, source, warnings = _score_events()
    best, best_at = best_improvement(events)
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    warn_tuple = tuple(warnings)
    if best is None or best_at is None:
        return PlateauStatus(
            triggered=False,
            minutes=minutes,
            best_score=None,
            best_at=None,
            stalled_minutes=None,
            source=source,
            warnings=warn_tuple,
        )
    stalled = (current - best_at).total_seconds() / 60.0
    return PlateauStatus(
        triggered=stalled >= minutes,
        minutes=minutes,
        best_score=best,
        best_at=best_at,
        stalled_minutes=stalled,
        source=source,
        warnings=warn_tuple,
    )


def format_plateau_lines(status: PlateauStatus) -> list[str]:
    prefix = list(status.warnings)
    if status.best_score is None:
        return prefix + [
            "スコア記録がありません。isuctl bench か isuctl bench-note で点を残してください。",
            "見直しの門は設けません。記録が無いあいだは判定しません。",
        ]
    stalled = status.stalled_minutes or 0.0
    lines = prefix + [
        f"ベスト: {status.best_score}",
        f"ベスト更新からの経過: {stalled:.1f} 分",
        f"見直しまでの分数: {status.minutes:g}",
        f"記録: {status.source}",
    ]
    if not status.triggered:
        lines.append("まだ見直す時間ではありません。毎手の門ではありません。")
        return lines
    lines.append(
        "ベストの点がしばらく動いていません。新鮮な目で、いまの判断を見直してください。"
    )
    lines.append("毎手では埋めません。結果は docs/dayof/plateau-ledger.md に残します。")
    lines.append("観点は docs/smell-checklist.md です。")
    lines.append("確認項目:")
    for item in REVIEW_ITEMS:
        lines.append(f"- {item}")
    return lines


def plateau_marker_path() -> Path:
    return out_dir() / "plateau-check.json"


def write_plateau_marker(status: PlateauStatus) -> Path | None:
    """Record the latest check. Does not block other commands."""
    path = plateau_marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "triggered": status.triggered,
        "minutes": status.minutes,
        "best_score": status.best_score,
        "stalled_minutes": status.stalled_minutes,
        "source": status.source,
        "checked_at": datetime.now(UTC).isoformat(),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path
