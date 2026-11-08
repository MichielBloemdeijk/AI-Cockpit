"""Core releases: a built copy of one commit that the supervisor runs, never the owner's checkout.

`.cockpit/releases/<commit>/` is a detached git worktree with its own backend
environment and frontend build; `current.json` names the active one and the one
before it. Data stays in the home checkout (AI_COCKPIT_HOME), shared by all.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from typing import Callable

from dotenv import dotenv_values

from app.config import HOME_ROOT, settings

KEEP = 3
# Paths whose change needs a restart of that part; anything else (docs, android, scripts) needs none.
PARTS = {"backend": ("backend/",), "frontend": ("frontend/",)}
# The apps database has no migration chain (its schema is created on start); only the core one migrates.
MIGRATIONS = ("backend/alembic/",)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_run(command: list[str], cwd: Path, env: dict[str, str] | None, log: Path) -> None:
    with log.open("a", encoding="utf-8") as output:
        output.write(f"\n$ {' '.join(command)}  ({cwd})\n")
        output.flush()
        result = subprocess.run(command, cwd=cwd, env=env, stdout=output, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, timeout=1800)
    if result.returncode:
        raise RuntimeError(f"{Path(command[0]).name} {command[1] if len(command) > 1 else ''} failed; see {log}")


class Releases:
    def __init__(self, home: Path = HOME_ROOT, run: Callable[..., None] = default_run):
        self.home = home
        self.root = home / ".cockpit/releases"
        self.logs = home / ".cockpit/jarvis/logs"
        self.run = run

    # --- the pointer -------------------------------------------------------

    @property
    def pointer(self) -> Path:
        return self.root / "current.json"

    def current(self) -> dict | None:
        try:
            return json.loads(self.pointer.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def switch(self, commit: str, *, previous: str | None) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.pointer.with_suffix(".new")
        temporary.write_text(json.dumps({"commit": commit, "previous": previous, "since": now()}, indent=2),
                             encoding="utf-8")
        temporary.replace(self.pointer)

    def path(self, commit: str) -> Path:
        return self.root / commit[:12]

    def python(self, commit: str) -> Path:
        return self.path(commit) / "backend/.venv/Scripts/python.exe"

    def built(self, commit: str) -> bool:
        try:
            return json.loads((self.path(commit) / "release.json").read_text(encoding="utf-8"))["commit"] == commit
        except (OSError, ValueError, KeyError):
            return False

    # --- git ---------------------------------------------------------------

    def git(self, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(self.home), *args], text=True, timeout=60).strip()

    def resolve(self, reference: str) -> str:
        return self.git("rev-parse", "--verify", f"{reference}^{{commit}}")

    def changes(self, old: str | None, new: str) -> dict:
        """Which parts a switch from old to new restarts, and whether it migrates a database."""
        if old is None:
            return {"parts": sorted(PARTS), "migrates": True}
        paths = self.git("diff", "--name-only", old, new).splitlines()
        parts = sorted(part for part, prefixes in PARTS.items() if any(path.startswith(prefixes) for path in paths))
        return {"parts": parts, "migrates": any(path.startswith(MIGRATIONS) for path in paths)}

    # --- building ----------------------------------------------------------

    def build(self, commit: str) -> Path:
        """A worktree at the commit, `uv sync`, `npm ci` and `next build`; idempotent once built."""
        target = self.path(commit)
        if self.built(commit):
            return target
        self.logs.mkdir(parents=True, exist_ok=True)
        log = self.logs / f"release-{commit[:12]}.log"
        if target.exists():
            self._remove(target)
        self.root.mkdir(parents=True, exist_ok=True)
        self.run(["git", "-C", str(self.home), "worktree", "add", "--detach", "--force", str(target), commit],
                 self.home, None, log)
        uv = shutil.which("uv") or "uv"
        npm = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
        self.run([uv, "sync", "--frozen"], target / "backend", None, log)
        self.run([npm, "ci", "--no-audit", "--no-fund"], target / "frontend", None, log)
        # NEXT_PUBLIC_* values are baked in at build time; they live in the home .env.
        public = {key: value for key, value in dotenv_values(self.home / ".env").items()
                  if key.startswith("NEXT_PUBLIC_") and value}
        self.run([npm, "run", "build"], target / "frontend", {**os.environ, **public}, log)
        (target / "release.json").write_text(json.dumps({"commit": commit, "built_at": now()}, indent=2),
                                             encoding="utf-8")
        return target

    def verify(self, commit: str) -> None:
        """The quick L0 self-tests (backend Jarvis modules and frontend Live modules), run in the release
        before anything switches to it; remembered in release.json once they pass."""
        marker = self.path(commit) / "release.json"
        built = json.loads(marker.read_text(encoding="utf-8"))
        if built.get("verified_at"):
            return
        environment = {**os.environ, "AI_COCKPIT_HOME": str(self.home)}
        environment.pop("VIRTUAL_ENV", None)
        command = [str(self.python(commit)), "-m", "app.selftest", "offline", "--skip", "drivers", "media", "android"]
        log = self.logs / f"release-{commit[:12]}.log"
        try:
            self.run(command, self.path(commit) / "backend", environment, log)
        except RuntimeError:
            # One retry: a timing-sensitive test can fail once under the parallel run's load.
            self.run(command, self.path(commit) / "backend", environment, log)
        marker.write_text(json.dumps({**built, "verified_at": now()}, indent=2), encoding="utf-8")

    def _remove(self, target: Path) -> None:
        subprocess.run(["git", "-C", str(self.home), "worktree", "remove", "--force", str(target)],
                       capture_output=True, timeout=300)
        shutil.rmtree(target, ignore_errors=True)
        subprocess.run(["git", "-C", str(self.home), "worktree", "prune"], capture_output=True, timeout=60)

    def listing(self) -> list[dict]:
        releases = []
        for folder in self.root.glob("*/release.json"):
            try:
                releases.append(json.loads(folder.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return sorted(releases, key=lambda release: release["built_at"], reverse=True)

    def prune(self, in_use: set[str]) -> list[str]:
        """Keep the newest KEEP releases and every release something still runs from."""
        keep = {release["commit"] for release in self.listing()[:KEEP]} | in_use
        removed = []
        for release in self.listing():
            if release["commit"] not in keep:
                self._remove(self.path(release["commit"]))
                removed.append(release["commit"])
        return removed

    # --- database snapshots --------------------------------------------------

    def databases(self) -> list[Path]:
        paths = [settings.database_path]
        apps = settings.resolved_apps_database_url
        paths.append(Path(apps.split("///", 1)[1]) if apps.startswith("sqlite") else None)
        return [path for path in paths if path is not None and path.exists()]

    def snapshot(self, label: str) -> Path:
        """A consistent copy of every SQLite database (`VACUUM INTO`), taken with the backend stopped."""
        folder = self.root / "snapshots" / f"{label}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}"
        folder.mkdir(parents=True)
        manifest = {}
        for database in self.databases():
            copy = folder / database.name
            with sqlite3.connect(database) as connection:
                connection.execute("VACUUM INTO ?", (str(copy),))
            manifest[database.name] = str(database)
        (folder / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        for old in sorted((self.root / "snapshots").iterdir())[:-KEEP]:
            shutil.rmtree(old, ignore_errors=True)
        return folder

    def restore(self, folder: Path) -> list[str]:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        restored = []
        for name, target in manifest.items():
            target = Path(target)
            for suffix in ("-wal", "-shm"):
                Path(f"{target}{suffix}").unlink(missing_ok=True)
            shutil.copyfile(folder / name, target)
            restored.append(str(target))
        return restored
