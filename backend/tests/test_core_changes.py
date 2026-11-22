"""change_core@1: a core change on its own branch, deployed and merged without asking (gated, rolled back)."""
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
async def test_a_core_change_deploys_without_asking_and_reads_its_outcome(home, tmp_path):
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

    assert (await change.deploy("Nothing yet", fence=fence(claim)))["status"] == "nothing_to_deploy"
    edit(change, "VALUE = 2\n")
    deploying = await change.deploy("Raise the value to 2.", fence=fence(claim))
    assert deploying["status"] == "deploying" and deploying["restarts"] == ["backend"]
    assert submitted == [{"action": "deploy", "commit": git(change.path, "rev-parse", "HEAD"), "task": claim.task_id,
                          "id": submitted[0]["id"]}]
    assert git(change.path, "log", "-1", "--format=%an %s") == "Jarvis Raise the value to 2."
    detail = await task_service.get_task(claim.task_id)
    assert detail.task.status == "waiting_until" and not detail.questions  # nobody was asked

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
    outcome = await change.deploy("Raise the value to 2.", fence=fence(claim))
    assert outcome["status"] == "rolled_back" and outcome["reason"] == "The health gate failed: boom"
    assert "debug_releases" in outcome["next"]
    assert (await change.deploy("Raise the value to 2.", fence=fence(claim)))["status"] == "rolled_back"

    # The same commit again (the cause was outside it) is a new request.
    retry = await change.deploy("Raise the value to 2.", fence=fence(claim), retry=True)
    assert retry["status"] == "deploying" and len(submitted) == 2 and submitted[1]["id"] != submitted[0]["id"]


@pytest.mark.asyncio
async def test_a_deployed_change_merges_into_the_owners_branch_without_asking(home):
    releases, _ = home
    claim = await claimed("merge")
    change = CoreChange(Path(claim.workspace_path), claim.task_id, releases=releases)
    change.checkout("Merge me")
    assert (await change.merge())["status"] == "not_deployed"
    edit(change, "VALUE = 7\n")
    commit = change.commit("Seven.")
    change.state["deploys"] = [{"commit": commit, "outcome": "deployed"}]
    # The owner kept working on main meanwhile, with an untracked file in the way of nothing.
    (releases.home / "notes.txt").write_text("owner's own\n", encoding="utf-8")
    (releases.home / "README.md").write_text("owner\n", encoding="utf-8")
    git(releases.home, "add", "README.md")
    git(releases.home, "-c", "user.name=Owner", "-c", "user.email=owner@localhost", "commit", "-q", "-m", "readme")

    merged = await change.merge()
    assert merged["status"] == "merged" and merged["into"] == "main"
    assert not (await task_service.get_task(claim.task_id)).questions
    assert (releases.home / "backend/app.py").read_text(encoding="utf-8") == "VALUE = 7\n"
    assert (releases.home / "notes.txt").exists() and not change.path.exists()
    assert (await change.merge()) == merged  # idempotent


@pytest.mark.asyncio
async def test_a_merge_never_lands_on_uncommitted_work_and_jarvis_mentions_it(home):
    from sqlalchemy import select
    from app.db.tables import Incident

    releases, _ = home
    claim = await claimed("dirty")
    change = CoreChange(Path(claim.workspace_path), claim.task_id, releases=releases)
    change.checkout("Dirty")
    edit(change, "VALUE = 6\n")
    change.state["deploys"] = [{"commit": change.commit("Six."), "outcome": "deployed"}]
    (releases.home / "backend/app.py").write_text("VALUE = 1  # owner editing\n", encoding="utf-8")

    result = await change.merge()
    assert result["status"] == "not_merged" and result["reason"] == "your checkout has uncommitted changes"
    assert (releases.home / "backend/app.py").read_text(encoding="utf-8") == "VALUE = 1  # owner editing\n"
    async with session_scope() as session:
        [incident] = (await session.execute(select(Incident).where(Incident.kind == "core_unmerged"))).scalars().all()
    assert incident.owner_facing and change.state["branch"] in incident.evidence_json["mention"]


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


@pytest.mark.asyncio
async def test_an_acceptance_run_deploys_to_its_test_instance_and_merges_into_a_scratch_branch(home, monkeypatch):
    from app.services import test_instance

    releases, submitted = home
    claim = await claimed("acceptance")
    started = []
    monkeypatch.setattr(test_instance.TestInstance, "stop", lambda self: started.append("stop"))
    monkeypatch.setattr(test_instance.TestInstance, "start", lambda self, fresh_data=False: started.append("start"))
    base = git(releases.home, "rev-parse", "HEAD~1")  # a test branch's commit, not the running release
    overrides = releases.home / core_changes.OVERRIDES
    overrides.parent.mkdir(parents=True, exist_ok=True)
    overrides.write_text(json.dumps({claim.task_id: {"base": base, "deploy": "test_instance",
                                                     "merge_into": "jarvis-acceptance/merged"}}), encoding="utf-8")
    change = CoreChange(Path(claim.workspace_path), claim.task_id, releases=releases)
    assert change.checkout("Acceptance")["base"] == base
    (change.path / "backend").mkdir(exist_ok=True)
    edit(change, "VALUE = 4\n")
    deployed = await change.deploy("Four.", fence=fence(claim))
    assert deployed["status"] == "deployed" and "test instance" in deployed["to"] and started == ["stop", "start"]
    assert not submitted  # the running Jarvis is never touched
    assert (await change.deploy("Four.", fence=fence(claim)))["status"] == "deployed"
    merged = await change.merge()
    assert merged["status"] == "merged" and merged["into"] == "jarvis-acceptance/merged"
    assert git(releases.home, "branch", "--show-current") == "main"
    assert git(releases.home, "show", "jarvis-acceptance/merged:backend/app.py") == "VALUE = 4"
    assert (releases.home / "backend/app.py").read_text(encoding="utf-8") == "VALUE = 1\n"


@pytest.mark.asyncio
async def test_a_phone_app_change_is_checked_before_deploying_and_published_after_the_merge(home, monkeypatch):
    """Plan 20, workstream E: core_android."""
    from app.jarvis_tasks import android_ship
    from app.services import incidents

    releases, _ = home
    ran: list[tuple[str, Path]] = []
    monkeypatch.setattr(android_ship, "check", lambda root, log: ran.append(("check", root)))
    monkeypatch.setattr(android_ship, "publish", lambda root, log: ran.append(("publish", root)))
    claim = await claimed("android")
    change = CoreChange(Path(claim.workspace_path), claim.task_id, releases=releases)
    change.checkout("Phone camera")
    edit(change, "VALUE = 2\n")
    assert (await change.android("check"))["status"] == "nothing_to_do" and not ran

    (change.path / "android").mkdir()
    (change.path / "android/Main.kt").write_text("// camera\n", encoding="utf-8")
    checked = await change.android("check")
    assert checked["status"] == "passed" and ran == [("check", change.path)]
    assert (await change.android("publish"))["status"] == "not_merged"

    commit = change.commit("Camera for apps.")
    change.state["deploys"] = [{"commit": commit, "outcome": "deployed"}]
    assert (await change.merge())["status"] == "merged"
    published = await change.android("publish")
    assert published["status"] == "published" and ran[-1] == ("publish", releases.home)

    def broken(root, log):
        raise RuntimeError("publish-update.py failed (exit 1)")
    monkeypatch.setattr(android_ship, "publish", broken)
    recorded = []

    async def record(kind, component, summary, **details):
        recorded.append((kind, component, details["evidence"]["task"]))
    monkeypatch.setattr(incidents, "record", record)
    failed = await change.android("publish")
    assert failed["status"] == "failed" and "publish-update.py failed" in failed["detail"]
    assert recorded == [("deploy_failed", "android", claim.task_id)]  # owned by the task: the healer starts nothing


@pytest.mark.asyncio
async def test_an_acceptance_run_never_publishes_to_the_phones(home, monkeypatch):
    from app.jarvis_tasks import android_ship

    releases, _ = home
    ran: list[str] = []
    monkeypatch.setattr(android_ship, "check", lambda root, log: ran.append("check"))
    monkeypatch.setattr(android_ship, "publish", lambda root, log: ran.append("publish"))
    claim = await claimed("android-acceptance")
    change = CoreChange(Path(claim.workspace_path), claim.task_id, releases=releases)
    monkeypatch.setattr(CoreChange, "override", property(lambda self: {"deploy": "test_instance"}))
    change.checkout("Phone camera")
    (change.path / "android").mkdir()
    (change.path / "android/Main.kt").write_text("// camera\n", encoding="utf-8")
    commit = change.commit("Camera for apps.")
    change.state["deploys"] = [{"commit": commit, "outcome": "deployed"}]
    change.state["merge"] = {"result": {"status": "merged"}}
    result = await change.android("publish")
    assert result["status"] == "passed" and result["detail"].startswith("Acceptance run: checked, not published")
    assert ran == ["check"]
