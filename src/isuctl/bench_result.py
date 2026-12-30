"""Score and pass/fail recorded by ``isuctl bench``.

``pack`` reads the latest row from either transport. The compose bench
writes a row after the process exits. The SSH transport does not start a
bench on a contest host; ``isuctl bench --score`` records the portal
result. Rows carry a ``build`` id so scores can be grouped per commit.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from isuctl.paths import out_dir

_SCORE_RE = re.compile(r"(?:スコア|score)\s*[:=]\s*(\d+)", re.IGNORECASE)
_JSON_DECODER = json.JSONDecoder()
_PASS_KEYS = ("pass", "passed", "ok")


def bench_runs_path() -> Path:
    return out_dir() / "bench-runs.jsonl"


def parse_bench_output(text: str) -> tuple[int | None, bool | None]:
    """Return ``(score, explicit_pass)`` from bench stdout.

    ``explicit_pass`` is None when the output does not say. The last score
    and the last pass/fail in the text win, so a final line beats progress.
    """
    events: list[tuple[int, int | None, bool | None]] = []
    for match in _SCORE_RE.finditer(text):
        events.append((match.start(), int(match.group(1)), None))
    for pos, obj in _iter_json_objects(text):
        score = _as_score(obj.get("score")) if "score" in obj else None
        flag = _pass_flag(obj)
        if score is not None or flag is not None:
            events.append((pos, score, flag))
    offset = 0
    for line in text.splitlines(keepends=True):
        flag = _line_pass_flag(line.strip())
        if flag is not None:
            events.append((offset, None, flag))
        offset += len(line)
    events.sort(key=lambda item: item[0])
    score: int | None = None
    explicit: bool | None = None
    for _pos, found_score, found_flag in events:
        if found_score is not None:
            score = found_score
        if found_flag is not None:
            explicit = found_flag
    return score, explicit


def record_bench_result(
    output: str,
    *,
    returncode: int,
    transport: str,
    build: str | None = None,
    score: int | None = None,
    passed: bool | None = None,
) -> Path:
    """Append one bench run. A non-zero exit or an explicit failure is a fail."""
    parsed_score, explicit = parse_bench_output(output)
    if score is None:
        score = parsed_score
    if passed is None:
        passed = returncode == 0 and explicit is not False
    entry: dict[str, Any] = {
        "timestamp": datetime.now(UTC).isoformat(),
        "score": score,
        "passed": passed,
        "transport": transport,
        "build": build or "unknown",
    }
    path = bench_runs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return path


def read_bench_runs(path: Path | None = None) -> list[dict[str, Any]]:
    target = path or bench_runs_path()
    if not target.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in target.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        data = json.loads(stripped)
        if isinstance(data, dict):
            rows.append(data)
    return rows


def latest_bench_result() -> dict[str, Any] | None:
    rows = read_bench_runs()
    return rows[-1] if rows else None


def _iter_json_objects(text: str) -> list[tuple[int, dict[str, Any]]]:
    found: list[tuple[int, dict[str, Any]]] = []
    index = 0
    while True:
        start = text.find("{", index)
        if start < 0:
            return found
        try:
            obj, end = _JSON_DECODER.raw_decode(text, start)
        except json.JSONDecodeError:
            index = start + 1
            continue
        if isinstance(obj, dict):
            found.append((start, obj))
        index = end if end > start else start + 1


def _as_score(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, float) and value >= 0 and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _pass_flag(obj: dict[str, Any]) -> bool | None:
    for key in _PASS_KEYS:
        if key in obj and isinstance(obj[key], bool):
            return bool(obj[key])
    return None


def _line_pass_flag(stripped: str) -> bool | None:
    if stripped in {"PASS", "成功", "結果: 成功", "結果:成功"}:
        return True
    if stripped in {"FAIL", "失敗", "結果: 失敗", "結果:失敗"}:
        return False
    return None
