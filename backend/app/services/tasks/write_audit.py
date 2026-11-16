"""Which project folders a run changed that weren't its own (plan 18, workstream 1).

Workers may write anywhere; a project root another task or the owner works in
is checked before and after each run. Only paths whose state changed during the
run count, so the owner's own uncommitted work never shows up as the worker's.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

from app.config import settings


def other_roots(own: tuple[Path, ...]) -> list[Path]:
    """Configured project roots this run holds no lease on."""
    mine = {os.path.normcase(str(path.resolve())) for path in own}
    configured = [Path(value.strip()).resolve() for value in settings.task_project_roots.split(",") if value.strip()]
    return [root for root in configured if os.path.normcase(str(root)) not in mine and (root / ".git").exists()]


def _state(root: Path) -> dict[str, tuple[int, int] | None]:
    try:
        listed = subprocess.run(["git", "status", "--porcelain=v1", "-z", "--untracked-files=normal"], cwd=root,
                                capture_output=True, timeout=60, check=True,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    state: dict[str, tuple[int, int] | None] = {}
    entries = listed.decode("utf-8", errors="replace").split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        if entry[0] in "RC":
            index += 1  # a rename names its source next
        path = entry[3:]
        try:
            stat = (root / path).stat()
            state[path] = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            state[path] = None
    return state


def snapshot(roots: list[Path]) -> dict[Path, dict[str, tuple[int, int] | None]]:
    return {root: _state(root) for root in roots}


def changed(before: dict[Path, dict[str, tuple[int, int] | None]]) -> dict[str, list[str]]:
    """Paths per root that the run created, changed or removed."""
    found: dict[str, list[str]] = {}
    for root, earlier in before.items():
        now = _state(root)
        paths = sorted(path for path in set(earlier) | set(now) if earlier.get(path, "new") != now.get(path, "gone"))
        if paths:
            found[str(root)] = paths[:50]
    return found
