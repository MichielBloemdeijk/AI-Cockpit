"""change_core@1: a core change on its own branch, deployed and merged only after the owner says so."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest
from sqlalchemy import delete, update

from app.db.session import session_scope
from app.db.tables import ResourceLease, WorkerInstance
from app.jarvis_tasks import personal_host
from app.jarvis_tasks.releases import Releases
from app.services import core_changes
from app.services.core_changes import CoreChange, wake_deployed_tasks
from app.services.tasks.service import task_service
from app.services.tasks.worker_coordinator import worker_coordinator
from app.timestamps import utc_now


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An owner's checkout on main with one commit, running that commit as its release."""
    root = tmp_path / "home"
    (root / "backend").mkdir(parents=True)
    (root / "backend/app.py").write_text("VALUE = 1\n", encoding="utf-8")
    git(tmp_path, "init", "-q", "-b", "main", str(root))
    git(root, "-c", "user.name=Owner", "-c", "user.email=owner@localhost", "commit", "-q", "--allow-empty", "-m", "start")
    git(root, "add", "-A")
    git(root, "-c", "user.name=Owner", "-c", "user.email=owner@localhost", "commit", "-q", "-m", "app")
    releases = Releases(home=root)
    releases.switch(git(root, "rev-parse", "HEAD"), previous=None)
    monkeypatch.setattr(core_changes, "_run", lambda argv, cwd, log: None)  # uv sync and npm ci
    submitted = []
    monkeypatch.setattr(personal_host, "submit", lambda action, commit, *, task, identifier:
                        submitted.append({"action": action, "commit": commit, "task": task, "id": identifier}))
    return releases, submitted


async def claimed(key: str):
    created = await task_service.dispatch(goal=f"Change Jarvis itself: {key}", origin_surface="test",
                                          idempotency_key=key)
    worker = await worker_coordinator.activate(process_identity=key, worker_id=key)
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    assert claim is not None and claim.task_id == created.task.id
    return claim


async def reclaim(key: str):
    """The resumed run, claimed by a fresh worker; the one whose attempt ended is gone, as after a restart."""
    async with session_scope() as session:
        await session.execute(update(WorkerInstance).values(state="stopped", stopped_at=utc_now(),
                                                            assignment_attempt_id=None))
        await session.execute(delete(ResourceLease))  # an observed exit frees the old attempt's leases
    reclaim.count = getattr(reclaim, "count", 0) + 1
    identity = f"{key}-{reclaim.count}"
    worker = await worker_coordinator.activate(process_identity=identity, worker_id=identity)
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    assert claim is not None
    return claim


def fence(claim) -> dict:
    return {"attempt_id": claim.attempt_id, "execution_run_id": claim.execution_run_id, "claim_token": claim.claim_token}


def edit(change: CoreChange, text: str) -> None:
    (change.path / "backend/app.py").write_text(text, encoding="utf-8")


@pytest.mark.asyncio
async def test_a_core_change_deploys_only_after_the_owner_picks_deploy(home, tmp_path):
    releases, submitted = home
    claim = await claimed("deploy-flow")
    workspace = Path(claim.workspace_path)
    change = CoreChange(workspace, claim.task_id, releases=releases)

    checkout = change.checkout("Make Jarvis faster")
    assert checkout["branch"] == f"jarvis/make-jarvis-faster-{claim.task_id[:8]}"
    assert git(change.path, "branch", "--show-current") == checkout["branch"]
    assert checkout["base"] == releases.current()["commit"]
    assert git(releases.home, "branch", "--show-current") == "main"  # the owner's checkout is untouched
    assert CoreChange(workspace, claim.task_id, releases=releases).checkout("other")["branch"] == checkout["branch"]

    assert (await change.deploy("Nothing yet", fence=fence(claim), ask_again=False))["status"] == "nothing_to_deploy"
    edit(change, "VALUE = 2\n")
    asked = await change.deploy("Raise the value to 2.", fence=fence(claim), ask_again=False)
    assert asked["status"] == "waiting_for_input" and not submitted
    detail = await task_service.get_task(claim.task_id)
    question = detail.questions[-1]
    assert question.owner_only and "Restarts: backend." in question.question
    assert git(change.path, "log", "-1", "--format=%an %s") == "Jarvis Raise the value to 2."

    await task_service.answer_question(claim.task_id, question.id, answer="Deploy", idempotency_key="answer-approve")
    claim = await reclaim("deploy-flow")
    deploying = await change.deploy("Raise the value to 2.", fence=fence(claim), ask_again=False)
    assert deploying["status"] == "deploying"
    assert submitted == [{"action": "deploy", "commit": git(change.path, "rev-parse", "HEAD"), "task": claim.task_id,
                          "id": submitted[0]["id"]}]
    detail = await task_service.get_task(claim.task_id)
    assert detail.task.status == "waiting_until"

    # Another task's outcome, or none, wakes nothing; this request's outcome wakes the task.
    assert await wake_deployed_tasks(releases) == 0
    history = releases.root / "history.jsonl"
    history.write_text(json.dumps({"id": "other", "task": "someone-else", "outcome": "deployed"}) + "\n", encoding="utf-8")
    assert await wake_deployed_tasks(releases) == 0
    with history.open("a", encoding="utf-8") as output:
        output.write(json.dumps({"id": submitted[0]["id"], "task": claim.task_id, "outcome": "rolled_back",
                                 "reason": "The health gate failed: boom", "parts": ["backend"]}) + "\n")
    assert await wake_deployed_tasks(releases) == 1

    from app.services.tasks.reminder_scheduler import reminder_scheduler
    await reminder_scheduler.run_due()
    claim = await reclaim("deploy-flow")
    outcome = await change.deploy("Raise the value to 2.", fence=fence(claim), ask_again=False)
    assert outcome["status"] == "rolled_back" and outcome["reason"] == "The health gate failed: boom"

    assert (await change.deploy("Raise the value to 2.", fence=fence(claim), ask_again=False))["status"] == "rolled_back"
    # The same commit again (the cause was outside it) is a new request, after a new approval.
    retry = await change.deploy("Raise the value to 2.", fence=fence(claim), ask_again=True)
    assert retry["status"] == "waiting_for_input" and len(submitted) == 1
    await task_service.answer_question(claim.task_id, retry["question_id"], answer="Not now",
                                       idempotency_key="answer-retry")
    claim = await reclaim("deploy-flow")

    # The fix is a new commit: the owner is asked again and told why the last deploy failed.
    edit(change, "VALUE = 3\n")
    again = await change.deploy("Raise the value to 3.", fence=fence(claim), ask_again=False)
    assert again["status"] == "waiting_for_input"
    question = (await task_service.get_task(claim.task_id)).questions[-1]
    assert "The last deploy was rolled back: The health gate failed: boom" in question.question


@pytest.mark.asyncio
async def test_a_declined_deploy_is_not_submitted(home):
    releases, submitted = home
    claim = await claimed("declined")
    change = CoreChange(Path(claim.workspace_path), claim.task_id, releases=releases)
    change.checkout("Declined")
    edit(change, "VALUE = 5\n")
    await change.deploy("Five.", fence=fence(claim), ask_again=False)
    question = (await task_service.get_task(claim.task_id)).questions[-1]
    await task_service.answer_question(claim.task_id, question.id, answer="Not now", idempotency_key="answer-no")
    claim = await reclaim("declined")
    declined = await change.deploy("Five.", fence=fence(claim), ask_again=False)
    assert declined["status"] == "declined" and declined["answer"] == "Not now" and not submitted
    # Agreement in the owner's own words never deploys by itself; the worker asks again.
    assert (await change.deploy("Five.", fence=fence(claim), ask_again=True))["status"] == "waiting_for_input"
    assert not submitted


@pytest.mark.asyncio
async def test_a_deployed_change_merges_into_the_owners_branch_when_they_agree(home):
    releases, _ = home
    claim = await claimed("merge")
    change = CoreChange(Path(claim.workspace_path), claim.task_id, releases=releases)
    change.checkout("Merge me")
    assert (await change.merge(fence=fence(claim), ask_again=False))["status"] == "not_deployed"
    edit(change, "VALUE = 7\n")
    commit = change.commit("Seven.")
    change.state["deploys"] = [{"commit": commit, "outcome": "deployed", "questions": []}]
    # The owner kept working on main meanwhile, with an untracked file in the way of nothing.
    (releases.home / "notes.txt").write_text("owner's own\n", encoding="utf-8")
    (releases.home / "README.md").write_text("owner\n", encoding="utf-8")
    git(releases.home, "add", "README.md")
    git(releases.home, "-c", "user.name=Owner", "-c", "user.email=owner@localhost", "commit", "-q", "-m", "readme")

    asked = await change.merge(fence=fence(claim), ask_again=False)
    assert asked["status"] == "waiting_for_input"
    question = (await task_service.get_task(claim.task_id)).questions[-1]
    assert "into main" in question.question and "never pushed" in question.question
    await task_service.answer_question(claim.task_id, question.id, answer="Merge", idempotency_key="answer-merge")
    claim = await reclaim("merge")
    merged = await change.merge(fence=fence(claim), ask_again=False)
    assert merged["status"] == "merged" and merged["into"] == "main"
    assert (releases.home / "backend/app.py").read_text(encoding="utf-8") == "VALUE = 7\n"
    assert (releases.home / "notes.txt").exists() and not change.path.exists()
    assert (await change.merge(fence=fence(claim), ask_again=False)) == merged  # idempotent


def test_a_merge_conflict_is_aborted_and_reported(home):
    releases, _ = home
    change = CoreChange(releases.home.parent / "workspace", "conflict-task", releases=releases)
    change.workspace.mkdir()
    change.checkout("Conflict")
    edit(change, "VALUE = 8\n")
    change.commit("Eight.")
    (releases.home / "backend/app.py").write_text("VALUE = 9\n", encoding="utf-8")
    git(releases.home, "-c", "user.name=Owner", "-c", "user.email=owner@localhost", "commit", "-qam", "nine")
    result = change._merge_now("main")
    assert result["status"] == "not_merged" and "CONFLICT" in result["detail"]
    assert not (releases.home / ".git/MERGE_HEAD").exists()
    assert (releases.home / "backend/app.py").read_text(encoding="utf-8") == "VALUE = 9\n"


@pytest.mark.asyncio
async def test_the_live_setup_check_builds_the_session_without_calling_openai(monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from app.config import settings
    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.post("/api/auth/login", json={"password": ""})
        monkeypatch.setattr(settings, "openai_api_key", "")
        assert (await client.get("/api/jarvis/live/setup-check")).status_code == 503
        monkeypatch.setattr(settings, "openai_api_key", "sk-test")
        checked = await client.get("/api/jarvis/live/setup-check")
    assert checked.status_code == 200 and checked.json()["tools"] > 5
