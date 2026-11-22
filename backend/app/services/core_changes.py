"""change_core@1: a worker changes the core on its own branch, deploys it and merges it.

The worker works in `<workspace>/core`, a git worktree of the home checkout on
`jarvis/<task>`, cut from the release Jarvis runs. Deploys go through the
supervisor (`personal_host.submit`) without asking the owner (decision
2026-11-15, docs/jarvis-tasks/17-self-debugging.md): the self-tests, the health
gate and the automatic rollback guard them. The task waits meanwhile and is
woken when the outcome is in the deploy history. A deployed branch is merged
into the owner's current branch only onto a clean checkout without conflicts;
otherwise it waits and Jarvis mentions it. The state of each deploy and merge
lives in `<workspace>/core-change.json`.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
from uuid import uuid4

from sqlalchemy import select

from app.config import settings
from app.db.session import session_scope
from app.db.tables import Task
from app.jarvis_tasks.releases import Releases
from app.services.tasks import lifecycle
from app.services.tasks.service import task_service
from app.services.tasks.vocabulary import TaskStatus
from app.timestamps import utc_now

CHECKOUT_DIR = "core"
STATE_FILE = "core-change.json"
DEPLOY_REASON = "Deploying a core change"
# Woken earlier once the outcome is recorded; these only bound a lost wake-up.
DEPLOY_WAIT = timedelta(minutes=12)
# Acceptance runs (docs/jarvis-tasks/17-self-debugging.md) pin a task's base and send its deploy to the test
# instance and its merge to a scratch branch: {task id: {"base", "deploy": "test_instance", "merge_into"}}.
OVERRIDES = ".cockpit/jarvis/core-overrides.json"
RECHECK_WAIT = timedelta(minutes=3)


def outcome_text(outcome: str) -> str:
    return "was rolled back" if outcome == "rolled_back" else "failed"


def deploy_reason(request: str) -> str:
    """The wait reason names the request, so only its own outcome wakes the task."""
    return f"{DEPLOY_REASON} ({request[:12]})"


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=300,
                            stdin=subprocess.DEVNULL)
    if check and result.returncode:
        raise RuntimeError(f"git {args[0]} failed: {(result.stderr or result.stdout).strip()[-600:]}")
    return result


def _run(argv: list[str], cwd: Path, log: Path) -> None:
    with log.open("a", encoding="utf-8") as output:
        output.write(f"\n$ {' '.join(argv)}  ({cwd})\n")
        output.flush()
        result = subprocess.run(argv, cwd=cwd, stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                timeout=1800)
    if result.returncode:
        raise RuntimeError(f"{Path(argv[0]).name} {argv[1]} failed; see {log}")


class CoreChange:
    """One task's core change, read from and saved to its workspace."""

    def __init__(self, workspace: Path, task_id: str, *, releases: Releases | None = None):
        self.workspace, self.task_id = workspace, task_id
        self.releases = releases or Releases(home=settings.home_root)
        self.path = workspace / CHECKOUT_DIR
        self.file = workspace / STATE_FILE
        try:
            self.state: dict[str, Any] = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.state = {}

    @property
    def override(self) -> dict[str, Any]:
        try:
            return json.loads((self.releases.home / OVERRIDES).read_text(encoding="utf-8")).get(self.task_id) or {}
        except (OSError, ValueError, AttributeError):
            return {}

    def save(self) -> None:
        temporary = self.file.with_suffix(".new")
        temporary.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        temporary.replace(self.file)

    # --- checkout -------------------------------------------------------------

    def checkout(self, title: str) -> dict[str, Any]:
        """The worktree with its environments; idempotent."""
        if not self.state.get("ready"):
            home = self.releases.home
            current = self.releases.current()
            base = self.override.get("base") or (current["commit"] if current else self.releases.resolve("HEAD"))
            base = self.releases.resolve(base)
            slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")[:40].strip("-") or "change"
            branch = self.state.get("branch") or f"jarvis/{slug}-{self.task_id[:8]}"
            self.state.update(branch=branch, base=base)
            self.save()
            if not (self.path / ".git").exists():
                exists = _git(home, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0
                _git(home, "worktree", "add", str(self.path), *([branch] if exists else ["-b", branch, base]))
            log = self.workspace / "core-setup.log"
            _run([shutil.which("uv") or "uv", "sync", "--frozen"], self.path / "backend", log)
            _run([self._npm(), "ci", "--no-audit", "--no-fund"], self.path / "frontend", log)
            self.state["ready"] = True
            self.save()
        python = str((self.path / "backend/.venv/Scripts/python.exe").resolve())
        npm = self._npm()
        return {"path": CHECKOUT_DIR, "branch": self.state["branch"], "base": self.state["base"],
                "commands": {
                    "backend_tests": {"cwd": "core/backend", "argv": [python, "-m", "pytest", "-q", "-p",
                                                                     "no:cacheprovider", "tests/test_<area>.py"]},
                    "backend_lint": {"cwd": "core/backend", "argv": [python, "-m", "ruff", "check", "app", "tests"]},
                    "frontend_typecheck": {"cwd": "core/frontend", "argv": [npm, "run", "typecheck"]},
                    "frontend_lint": {"cwd": "core/frontend", "argv": [npm, "run", "lint"]},
                    "frontend_tests": {"cwd": "core/frontend", "argv": [npm, "run", "test", "--", "<file>.test.ts"]},
                }}

    @staticmethod
    def _npm() -> str:
        return shutil.which("npm.cmd") or shutil.which("npm") or "npm"

    def _require_checkout(self) -> None:
        if not self.state.get("ready") or not (self.path / ".git").exists():
            raise ValueError("Call core_checkout first")

    def commit(self, summary: str) -> str:
        """Commit everything in the worktree on the branch; returns the branch's commit."""
        self._require_checkout()
        _git(self.path, "add", "-A")
        if _git(self.path, "diff", "--cached", "--quiet", check=False).returncode:
            _git(self.path, "-c", "user.name=Jarvis", "-c", "user.email=jarvis@localhost", "commit", "-q",
                 "-m", summary.strip().splitlines()[0][:72], "-m", summary.strip())
        return _git(self.path, "rev-parse", "HEAD").stdout.strip()

    # --- deploy -----------------------------------------------------------------

    async def deploy(self, summary: str, *, fence: dict[str, str], retry: bool = False) -> dict[str, Any]:
        """Deploy without asking (owner decision 2026-11-15): the self-tests, health gate and rollback guard it."""
        commit = await asyncio.to_thread(self.commit, summary)
        if commit == self.state["base"]:
            return {"status": "nothing_to_deploy", "detail": "The branch has no changes against the running release."}
        deploys = self.state.setdefault("deploys", [])
        entry = next((item for item in deploys if item["commit"] == commit), None)
        if entry is None:
            entry = {"commit": commit}
            deploys.append(entry)
        entry["summary"] = summary  # the latest, which may explain a retry
        if entry.get("outcome") in {"rolled_back", "failed"} and retry:
            # The same commit again, for a failure from outside it.
            for key in ("request", "outcome", "reason"):
                entry.pop(key, None)
        if entry.get("request"):
            return await self._deploy_outcome(entry, fence)
        if self.override.get("deploy") == "test_instance":
            return await self._deploy_to_test_instance(entry)
        from app.jarvis_tasks.personal_host import submit
        changes = await asyncio.to_thread(self.releases.changes, self.state["base"], commit)
        entry["request"] = uuid4().hex
        self.save()
        restarts = " and ".join(changes["parts"]) or "nothing"
        await task_service.publish_progress(
            self.task_id, summary=f"Deploying {commit[:12]}: {summary.strip().splitlines()[0][:200]} (restarts "
                                  f"{restarts}{'; migrates the database' if changes['migrates'] else ''})",
            idempotency_key=f"core-deploy-start:{entry['request']}", **fence)
        # Wait first: the backend may restart before this tool call returns.
        await task_service.wait_until(self.task_id, resume_at=utc_now() + DEPLOY_WAIT,
                                      reason=deploy_reason(entry["request"]),
                                      idempotency_key=f"core-deploy:{entry['request']}", **fence)
        submit("deploy", commit, task=self.task_id, identifier=entry["request"])
        return {"status": "deploying", "commit": commit[:12], "restarts": changes["parts"],
                "next": "Stop tools. The task resumes when the deploy has an outcome; then call core_deploy again."}

    async def _deploy_to_test_instance(self, entry: dict) -> dict[str, Any]:
        """An acceptance run deploys to its test instance: restart it on the commit and check that it answers."""
        from app.services.test_instance import TestInstance
        instance = TestInstance(self.workspace, self.task_id)
        await asyncio.to_thread(instance.stop)
        try:
            await asyncio.to_thread(instance.start)
        except RuntimeError as error:
            entry.update(request="test-instance", outcome="failed", reason=str(error)[:1000])
            self.save()
            return {"status": "failed", "commit": entry["commit"][:12], "reason": str(error)[:1000],
                    "next": "Fix the cause and call core_deploy again."}
        entry.update(request="test-instance", outcome="deployed", reason=None)
        self.save()
        return {"status": "deployed", "commit": entry["commit"][:12], "to": "the test instance (acceptance run)",
                "next": "Check it with debug_jarvis_turn instance test, then core_merge."}

    async def _deploy_outcome(self, entry: dict, fence: dict[str, str]) -> dict[str, Any]:
        from app.jarvis_tasks.personal_host import read_history
        outcome = next((item for item in read_history(self.releases.root / "history.jsonl")
                        if item.get("id") == entry["request"]), None)
        if entry.get("request") == "test-instance":
            return {"status": entry["outcome"], "commit": entry["commit"][:12], "reason": entry.get("reason"),
                    "to": "the test instance (acceptance run)"}
        if outcome is None:
            await task_service.wait_until(self.task_id, resume_at=utc_now() + RECHECK_WAIT,
                                          reason=deploy_reason(entry["request"]),
                                          idempotency_key=f"core-deploy-recheck:{entry['commit']}:{utc_now().isoformat()}",
                                          **fence)
            return {"status": "deploying", "next": "Stop tools; the deploy is still running."}
        result = outcome["outcome"]
        if "outcome" not in entry:
            entry.update(outcome=result, reason=outcome.get("reason"))
            if result != "deployed":
                self.state["last_failure"] = {"outcome": result, "reason": outcome.get("reason")}
            self.save()
            if result != "deployed":
                await task_service.publish_progress(
                    self.task_id, summary=f"The deploy {outcome_text(result)}: {outcome.get('reason')}",
                    idempotency_key=f"core-deploy-outcome:{entry['request']}", **fence)
        view = {"status": result, "commit": entry["commit"][:12], "reason": outcome.get("reason"),
                "parts": outcome.get("parts"), "restored_databases": outcome.get("restored")}
        if result != "deployed":
            view["logs"] = str(self.releases.logs)
            view["next"] = ("Read the reason (debug_releases with log, debug_logs), fix the cause and call "
                            "core_deploy again; to deploy this same commit again (the cause was outside it), call "
                            "core_deploy with retry true.")
        return {key: value for key, value in view.items() if value is not None}

    # --- merge ------------------------------------------------------------------

    async def android(self, action: str) -> dict[str, Any]:
        """The phone app's step (plan 20): check a change to android/ before deploying it, publish it after the
        merge. It runs inside the tool call (the harnesses allow 30 minutes): unit tests, a debug build and an
        emulator start, and for publish the signed release APK on the phones' update channel."""
        from app.jarvis_tasks import android_ship

        if action == "check":
            # The checkout as it is now, uncommitted work included.
            self._require_checkout()
            changed = (await asyncio.to_thread(_git, self.path, "diff", "--name-only", self.state["base"])).stdout.split()
            changed += (await asyncio.to_thread(_git, self.path, "ls-files", "--others", "--exclude-standard")).stdout.split()
        else:
            if (self.state.get("merge", {}).get("result") or {}).get("status") != "merged":
                return {"status": "not_merged", "detail": "Publish the phone app after core_merge has merged the change."}
            # The merge removed the checkout; the deployed commit is in the owner's repository.
            deployed = [item["commit"] for item in self.state.get("deploys", []) if item.get("outcome") == "deployed"]
            changed = (await asyncio.to_thread(_git, self.releases.home, "diff", "--name-only", self.state["base"],
                                               deployed[-1])).stdout.split()
        if not any(path.startswith("android/") for path in changed):
            return {"status": "nothing_to_do", "detail": "The change doesn't touch android/."}
        # Acceptance runs never reach the owner's phones: their publish is a check of the merged code.
        mode = "check" if action == "check" or self.override.get("deploy") == "test_instance" else "publish"
        root = self.path if mode == "check" else self.releases.home
        log = self.workspace / f"android-{action}.log"
        try:
            await asyncio.to_thread(android_ship.check if mode == "check" else android_ship.publish, root, log)
            outcome = {"status": "passed" if mode == "check" else "published", "detail": android_ship.tail(log, 3)}
        except Exception as error:  # noqa: BLE001 - every failure goes back to the worker
            outcome = {"status": "failed", "detail": f"{error}\n{android_ship.tail(log)}"}
            if action == "publish":
                from app.services import incidents
                await incidents.record("deploy_failed", "android", "The phone app wasn't published: " + str(error)[:200],
                                       key=f"android:{self.task_id}", evidence={"task": self.task_id,
                                                                               "detail": outcome["detail"][-1500:]})
        if action == "publish" and mode == "check":
            outcome["detail"] = "Acceptance run: checked, not published. " + outcome["detail"]
        self.state.setdefault("android", {})[action] = outcome
        self.save()
        return {**outcome, "log": str(log)}

    async def merge(self) -> dict[str, Any]:
        """Merge the deployed branch into the owner's current branch, without asking, only onto a clean checkout."""
        merge = self.state.setdefault("merge", {})
        if (merge.get("result") or {}).get("status") == "merged":
            return merge["result"]
        self._require_checkout()
        if not any(item.get("outcome") == "deployed" for item in self.state.get("deploys", [])):
            return {"status": "not_deployed", "detail": "Deploy the change before merging it."}
        home = self.releases.home
        if self.override.get("merge_into"):
            result = await asyncio.to_thread(self._merge_scratch, self.override["merge_into"])
            merge["result"] = result
            self.save()
            return result
        target = (await asyncio.to_thread(_git, home, "branch", "--show-current")).stdout.strip()
        result = await asyncio.to_thread(self._merge_now, target)
        merge["result"] = result
        self.save()
        if result["status"] != "merged":
            from app.services import incidents
            await incidents.record("core_unmerged", "core_changes", (
                f"{self.state['branch']} is deployed but not merged into {target or 'a branch'}: "
                f"{result.get('detail', '')[:200]}"), key=self.state["branch"], severity="low", owner_facing=True,
                evidence={"branch": self.state["branch"], "into": target, "task": self.task_id, **result,
                          "mention": (f"A change I deployed is on branch {self.state['branch']} and not merged into "
                                      f"{target or 'your branch'} yet: {result.get('reason') or 'see the task'}.")})
        return result

    def _merge_scratch(self, target: str) -> dict[str, Any]:
        """An acceptance run merges into a scratch branch cut from its base, never the owner's branch."""
        home, branch = self.releases.home, self.state["branch"]
        _git(home, "branch", "-f", target, self.state["base"])
        scratch = self.workspace / "merge-scratch"
        _git(home, "worktree", "add", "--force", str(scratch), target)
        try:
            result = _git(scratch, "-c", "user.name=Jarvis", "-c", "user.email=jarvis@localhost", "merge", "--no-ff",
                          "--no-edit", branch, check=False)
            if result.returncode:
                _git(scratch, "merge", "--abort", check=False)
                return {"status": "not_merged", "into": target, "reason": "the merge has conflicts",
                        "detail": (result.stderr or result.stdout).strip()[-800:]}
            return {"status": "merged", "into": target, "branch": branch,
                    "commit": _git(scratch, "rev-parse", "HEAD").stdout.strip()}
        finally:
            _git(home, "worktree", "remove", "--force", str(scratch), check=False)

    def _merge_now(self, target: str) -> dict[str, Any]:
        home, branch = self.releases.home, self.state["branch"]
        if not target:
            return {"status": "not_merged", "reason": "your checkout is not on a branch",
                    "detail": "The owner's checkout is not on a branch."}
        dirty = _git(home, "status", "--porcelain", "--untracked-files=no", check=False).stdout.strip()
        if dirty:
            # Never merge onto the owner's uncommitted work; they merge it when they are ready.
            return {"status": "not_merged", "into": target, "reason": "your checkout has uncommitted changes",
                    "detail": "Uncommitted changes in the owner's checkout: " + " ".join(dirty.split())[:300]}
        result = _git(home, "-c", "user.name=Jarvis", "-c", "user.email=jarvis@localhost", "merge", "--no-ff",
                      "--no-edit", branch, check=False)
        if result.returncode:
            if (home / ".git/MERGE_HEAD").exists():
                _git(home, "merge", "--abort", check=False)
            return {"status": "not_merged", "into": target, "reason": "the merge has conflicts",
                    "detail": (result.stderr or result.stdout).strip()[-800:]}
        _git(home, "worktree", "remove", "--force", str(self.path), check=False)
        return {"status": "merged", "into": target, "branch": branch,
                "commit": _git(home, "rev-parse", "HEAD").stdout.strip()}


async def wake_deployed_tasks(releases: Releases | None = None) -> int:
    """Resume tasks waiting on a deploy whose outcome the supervisor has recorded."""
    from app.jarvis_tasks.personal_host import read_history
    releases = releases or Releases(home=settings.home_root)
    finished = {deploy_reason(entry["id"]) for entry in read_history(releases.root / "history.jsonl")
                if entry.get("task") and entry.get("id")}
    if not finished:
        return 0
    woken = 0
    async with session_scope() as session:
        waiting = list((await session.execute(select(Task.id).where(
            Task.status == TaskStatus.waiting_until, Task.wait_reason.in_(finished)))).scalars().all())
        now = utc_now()
        for task_id in waiting:
            task = await lifecycle.lock_task(session, task_id)
            if task.status == TaskStatus.waiting_until and task.wait_reason in finished:
                task.resume_at = now
                woken += 1
    return woken
