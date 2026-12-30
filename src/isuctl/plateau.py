"""Prompt a fresh-eyes review when the best score has stalled.

This is not a per-step gate. Call it when you want to know whether the
plateau window has elapsed. Default window is 30 minutes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from isuctl.bench_note import read_scores
from isuctl.bench_result import read_bench_runs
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


def _score_events() -> tuple[list[tuple[datetime, int]], str]:
    events: list[tuple[datetime, int]] = []
    bench_rows = read_bench_runs()
    for row in bench_rows:
        if row.get("passed") is False:
            continue
        score = row.get("score")
        stamp = _parse_timestamp(row.get("timestamp"))
        if isinstance(score, int) and not isinstance(score, bool) and stamp is not None:
            events.append((stamp, score))
    if events:
        events.sort(key=lambda item: item[0])
        return events, "bench-runs"
    for row in read_scores():
        score = row.get("score")
        stamp = _parse_timestamp(row.get("timestamp"))
        if isinstance(score, int) and not isinstance(score, bool) and stamp is not None:
            events.append((stamp, score))
    events.sort(key=lambda item: item[0])
    return events, "scores"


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
    if minutes <= 0:
        raise ValueError("停滞とみなす分数は正の数にしてください")
    events, source = _score_events()
    best, best_at = best_improvement(events)
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    if best is None or best_at is None:
        return PlateauStatus(
            triggered=False,
            minutes=minutes,
            best_score=None,
            best_at=None,
            stalled_minutes=None,
            source=source,
        )
    stalled = (current - best_at).total_seconds() / 60.0
    return PlateauStatus(
        triggered=stalled >= minutes,
        minutes=minutes,
        best_score=best,
        best_at=best_at,
        stalled_minutes=stalled,
        source=source,
    )


def format_plateau_lines(status: PlateauStatus) -> list[str]:
    if status.best_score is None:
        return [
            "スコア記録がありません。isuctl bench か isuctl bench-note で点を残してください。",
            "見直しの門は設けません。記録が無いあいだは判定しません。",
        ]
    stalled = status.stalled_minutes or 0.0
    lines = [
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
