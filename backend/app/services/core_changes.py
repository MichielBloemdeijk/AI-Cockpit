"""change_core@1: a worker changes the core on its own branch; the owner approves the deploy and the merge.

The worker works in `<workspace>/core`, a git worktree of the home checkout on
`jarvis/<task>`, cut from the release Jarvis runs. Deploys go through the
supervisor (`personal_host.submit`) after the owner picks Deploy; the task
waits meanwhile and is woken when the outcome is in the deploy history. The
state of each deploy and merge lives in `<workspace>/core-change.json`.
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
from app.db.tables import Task, TaskQuestion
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
RECHECK_WAIT = timedelta(minutes=3)
DEPLOY, MERGE = "Deploy", "Merge"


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
            base = current["commit"] if current else self.releases.resolve("HEAD")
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

    async def deploy(self, summary: str, *, fence: dict[str, str], ask_again: bool) -> dict[str, Any]:
        commit = await asyncio.to_thread(self.commit, summary)
        if commit == self.state["base"]:
            return {"status": "nothing_to_deploy", "detail": "The branch has no changes against the running release."}
        deploys = self.state.setdefault("deploys", [])
        entry = next((item for item in deploys if item["commit"] == commit), None)
        if entry is None:
            entry = {"commit": commit, "questions": []}
            deploys.append(entry)
        entry["summary"] = summary  # the latest, which may explain a retry
        if entry.get("outcome") in {"rolled_back", "failed"} and ask_again:
            # The same commit again, for a failure from outside it: a new request after a new approval.
            for key in ("request", "outcome", "reason"):
                entry.pop(key, None)
            entry["questions"] = []
        if entry.get("request"):
            return await self._deploy_outcome(entry, fence)
        answer = await self._answer(entry["questions"][-1]) if entry["questions"] else None
        if answer is None and entry["questions"] and not ask_again:
            return {"status": "waiting_for_input", "question_id": entry["questions"][-1]}
        if answer is not None and answer["approved"]:
            from app.jarvis_tasks.personal_host import submit
            entry["request"] = uuid4().hex
            self.save()
            # Wait first: the backend may restart before this tool call returns.
            await task_service.wait_until(self.task_id, resume_at=utc_now() + DEPLOY_WAIT,
                                          reason=deploy_reason(entry["request"]),
                                          idempotency_key=f"core-deploy:{entry['request']}", **fence)
            submit("deploy", commit, task=self.task_id, identifier=entry["request"])
            return {"status": "deploying", "commit": commit[:12],
                    "next": "Stop tools. The task resumes when the deploy has an outcome; then call core_deploy again."}
        if answer is not None and not ask_again:
            return {"status": "declined", "answer": answer["text"],
                    "next": ("Stop, or change what the answer asks for and call core_deploy again. If the owner "
                             "agreed in their own words, call core_deploy with ask_again true.")}
        return await self._ask(entry, fence)

    async def _ask(self, entry: dict, fence: dict[str, str]) -> dict[str, Any]:
        changes = await asyncio.to_thread(self.releases.changes, self.state["base"], entry["commit"])
        restarts = " and ".join(changes["parts"]) or "nothing"
        failed = self.state.get("last_failure")
        text = f"Deploy this change to Jarvis? {entry['summary'].strip()}"
        text += f"\n\nRestarts: {restarts}" + ("; it changes the database schema." if changes["migrates"] else ".")
        if failed:
            text += f"\nThe last deploy {outcome_text(failed['outcome'])}: {failed.get('reason') or 'no reason recorded'}"
        question = await task_service.ask_question(self.task_id, questions=[{
            "question": text, "header": "Deploy",
            "options": [{"label": DEPLOY, "description": "Build, test and switch; rolls back on failure."},
                        {"label": "Not now"}]}],
            idempotency_key=f"core-deploy:{entry['commit']}:{entry.get('asked', 0)}", **fence)
        entry["questions"].append(question.id)
        entry["asked"] = entry.get("asked", 0) + 1
        self.save()
        return {"status": "waiting_for_input", "question_id": question.id,
                "next": "Stop tools; the owner decides whether to deploy."}

    async def _deploy_outcome(self, entry: dict, fence: dict[str, str]) -> dict[str, Any]:
        from app.jarvis_tasks.personal_host import read_history
        outcome = next((item for item in read_history(self.releases.root / "history.jsonl")
                        if item.get("id") == entry["request"]), None)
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
            view["next"] = ("Fix the cause and call core_deploy again; to deploy this same commit again (the cause "
                            "was outside it), call core_deploy with ask_again true.")
        return {key: value for key, value in view.items() if value is not None}

    async def _answer(self, question_id: str) -> dict[str, Any] | None:
        async with session_scope() as session:
            question = await session.get(TaskQuestion, question_id)
        if question is None or question.state != "answered":
            return None
        choices = question.answer_json or [{}]
        selected = choices[0].get("selected") or []
        return {"approved": bool(selected) and selected[0] in {DEPLOY, MERGE}, "text": question.answer or ""}

    # --- merge ------------------------------------------------------------------

    async def merge(self, *, fence: dict[str, str], ask_again: bool) -> dict[str, Any]:
        merge = self.state.setdefault("merge", {"questions": []})
        if merge.get("result"):
            return merge["result"]
        self._require_checkout()
        if not any(item.get("outcome") == "deployed" for item in self.state.get("deploys", [])):
            return {"status": "not_deployed", "detail": "Deploy the change before merging it."}
        home = self.releases.home
        target = (await asyncio.to_thread(_git, home, "branch", "--show-current")).stdout.strip()
        answer = await self._answer(merge["questions"][-1]) if merge["questions"] else None
        if answer is None and merge["questions"] and not ask_again:
            return {"status": "waiting_for_input", "question_id": merge["questions"][-1]}
        if answer is not None and answer["approved"]:
            result = await asyncio.to_thread(self._merge_now, target)
            if result["status"] == "merged":  # a refused merge can be tried again once the cause is gone
                merge["result"] = result
                self.save()
            return result
        if answer is not None and not ask_again:
            return {"status": "declined", "answer": answer["text"]}
        question = await task_service.ask_question(self.task_id, questions=[{
            "question": (f"The change is deployed and running. Merge {self.state['branch']} into "
                         f"{target or 'your checked-out commit'}? It's merged locally, never pushed."),
            "header": "Merge", "options": [{"label": MERGE}, {"label": "Not now"}]}],
            idempotency_key=f"core-merge:{self.task_id}:{len(merge['questions'])}", **fence)
        merge["questions"].append(question.id)
        self.save()
        return {"status": "waiting_for_input", "question_id": question.id,
                "next": "Stop tools; the owner decides whether to merge."}

    def _merge_now(self, target: str) -> dict[str, Any]:
        home, branch = self.releases.home, self.state["branch"]
        if not target:
            return {"status": "not_merged", "detail": "The owner's checkout is not on a branch."}
        result = _git(home, "-c", "user.name=Jarvis", "-c", "user.email=jarvis@localhost", "merge", "--no-ff",
                      "--no-edit", branch, check=False)
        if result.returncode:
            if (home / ".git/MERGE_HEAD").exists():
                _git(home, "merge", "--abort", check=False)
            return {"status": "not_merged", "into": target,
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
