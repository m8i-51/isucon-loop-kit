"""Resolve a build or commit id used to group bench scores."""

from __future__ import annotations

import subprocess
from pathlib import Path

from isuctl.config import load_config


def resolve_build_id(
    explicit: str | None = None,
    *,
    config_path: Path | None = None,
    search_dirs: list[Path] | None = None,
) -> str:
    """Return ``explicit``, else a git HEAD, else ``unknown``.

    Search order: ``search_dirs``, then ``local_dir`` from config, then
    ``./work``, then the current directory. Missing git is not an error.
    """
    if explicit is not None and explicit.strip():
        return explicit.strip()
    dirs: list[Path] = []
    if search_dirs:
        dirs.extend(search_dirs)
    if config_path is not None and config_path.is_file():
        try:
            local = Path(load_config(config_path).project.local_dir)
        except (OSError, ValueError):
            local = None
        if local is not None:
            dirs.append(local)
    dirs.extend([Path.cwd() / "work", Path.cwd()])
    seen: set[Path] = set()
    for directory in dirs:
        resolved = directory if directory.is_absolute() else Path.cwd() / directory
        try:
            resolved = resolved.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_dir():
            continue
        seen.add(resolved)
        sha = _git_head(resolved)
        if sha:
            return sha
    return "unknown"


def _git_head(directory: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None
