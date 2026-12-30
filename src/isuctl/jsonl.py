"""Read JSONL score files with Japanese errors that name file and line."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class JsonlError(ValueError):
    """Unreadable file or a line that is not valid JSON."""


@dataclass
class JsonlRead:
    rows: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped: int = 0


def read_jsonl_objects(path: Path) -> JsonlRead:
    """Load object rows. Malformed JSON, UTF-8, and permission errors raise.

    A JSON value that is not an object is skipped with a warning that names
    the file and line. Missing files return an empty result.
    """
    result = JsonlRead()
    if not path.exists():
        return result
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise JsonlError(f"{path} を読めません: {exc.strerror or exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise JsonlError(
            f"{path} は UTF-8 として読めません（位置 {exc.start}）"
        ) from exc
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise JsonlError(
                f"{path}:{lineno}: JSON として読めません"
            ) from exc
        if not isinstance(data, dict):
            result.skipped += 1
            result.warnings.append(
                f"{path}:{lineno}: 行がオブジェクトではないので飛ばしました"
            )
            continue
        result.rows.append((lineno, data))
    if result.skipped:
        result.warnings.append(
            f"{path}: 構造が不正な行を {result.skipped} 件飛ばしました"
        )
    return result


def warn_bad_score(
    path: Path, lineno: int, score: object, warnings: list[str]
) -> None:
    warnings.append(
        f"{path}:{lineno}: スコアの型が不正です（{type(score).__name__}）。飛ばしました"
    )
