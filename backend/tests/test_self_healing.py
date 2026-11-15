"""The healer, setup errors, escalation and request counts (plan 17, stages 4 and 5)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from app import app_platform
from app.config import settings
from app.db.session import session_scope
from app.db.tables import Incident, Task
from app.services import incidents
from app.services.healer import Healer, classify
from app.services.tasks.workflows import load_workflow
from tests.test_app_functions import _run, clippings


@pytest_asyncio.fixture(autouse=True)
async def without_builtin_apps():
    for slug in ("pages", "recipes"):
        await app_platform.uninstall(slug)


@pytest.fixture
def builders(monkeypatch):
    monkeypatch.setattr(settings, "task_workflow_allowlist", ",".join(
        f"{name}:{load_workflow(name).digest}" for name in ("build_app@1", "change_core@1")))


async def _incident(kind: str) -> Incident:
    async with session_scope() as session:
        return (await session.execute(select(Incident).where(Incident.kind == kind))).scalar_one()


async def _set_task(task_id: str, status: str, reason: str | None = None) -> None:
    async with session_scope() as session:
        task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()
        task.status, task.status_reason = status, reason


def test_classification() -> None:
    assert classify("response_watchdog_closed", 1, {}) == "code"
    assert classify("response_lost", 1, {"reason": "socket closed"}) == "transient"
    assert classify("response_lost", 3, {}) == "code"  # it keeps happening: not a hiccup
    assert classify("typed_turn_failed", 1, {"error": "ConnectTimeout: api.openai.com"}) == "transient"
    assert classify("typed_turn_failed", 1, {"error": "KeyError: 'name'"}) == "code"
    assert classify("deploy_failed", 1, {"task": "t1"}) == "owned"
    assert classify("deploy_failed", 1, {}) == "code"


@pytest.mark.asyncio
async def test_a_code_incident_starts_one_silent_core_fix_and_its_outcome_resolves_it(builders) -> None:
    healer = Healer()
    await incidents.record("response_watchdog_closed", "jarvis_coordinator", "Jarvis gave up on a response",
                           key="tool", severity="high", evidence={"last_tool": "call_app_function"})
    await incidents.record("typed_reply_dropped", "jarvis_text", "A typed reply was dropped", key="drop")
    await healer.classify_new()
    covered = await healer.heal_core()
    assert len(covered) == 2
    row = await _incident("response_watchdog_closed")
    assert row.status == "fixing" and row.fix_attempts == 1
    task = (await _task(row.task_id))
    assert task.execution_kind == "workflow"
    assert task.origin_surface == "healer" and "Jarvis gave up on a response" in task.goal
    assert "debug_findings" in task.goal and task.title.startswith("Fix: ")

    # One fix at a time: a new incident waits.
    await incidents.record("service_start_failed", "backend", "The backend exited at start", key="b")
    await healer.classify_new()
    assert await healer.heal_core() == []

    await _set_task(row.task_id, "completed")
    await healer.follow_up()
    assert (await _incident("response_watchdog_closed")).status == "resolved"
    # It comes back after the fix: open again, and a second fix may start.
    await incidents.record("response_watchdog_closed", "jarvis_coordinator", "Jarvis gave up on a response", key="tool")
    assert (await _incident("response_watchdog_closed")).status == "open"


@pytest.mark.asyncio
async def test_a_fix_that_gives_up_is_mentioned_once_and_not_retried(builders) -> None:
    healer = Healer()
    await incidents.record("service_crash_loop", "backend", "The backend keeps crashing", key="loop")
    await healer.classify_new()
    [incident_id] = await healer.heal_core()
    row = await _incident("service_crash_loop")
    await _set_task(row.task_id, "failed", "The cause is in a third-party service")
    await healer.follow_up()
    row = await _incident("service_crash_loop")
    assert row.status == "unfixed" and row.owner_facing
    assert "couldn't fix" in row.evidence_json["mention"]
    assert await healer.heal_core() == []  # not retried on the same evidence
    due = await incidents.due_mentions()
    assert [item["id"] for item in due] == [incident_id]

    # Two fixes that didn't hold: the third time it is the owner's to know.
    async with session_scope() as session:
        stored = await session.get(Incident, incident_id)
        stored.status, stored.fix_attempts, stored.mentioned_at = "open", 2, None
    assert await healer.heal_core() == []
    assert (await _incident("service_crash_loop")).status == "unfixed"


@pytest.mark.asyncio
async def test_a_fix_cut_off_by_a_restart_starts_again_within_the_limit(builders) -> None:
    healer = Healer()
    await incidents.record("deploy_failed", "releases", "The deploy failed: self-tests", key="d1")
    await healer.classify_new()
    await healer.heal_core()
    first = (await _incident("deploy_failed")).task_id
    await _set_task(first, "interrupted")
    await healer.follow_up()
    row = await _incident("deploy_failed")
    assert row.status == "open" and row.task_id is None and not row.owner_facing
    await healer.heal_core()
    row = await _incident("deploy_failed")
    assert row.status == "fixing" and row.task_id != first and row.fix_attempts == 2
    await _set_task(row.task_id, "interrupted")
    await healer.follow_up()
    assert await healer.heal_core() == []  # two attempts used: the owner hears about it
    assert (await _incident("deploy_failed")).status == "unfixed"


@pytest.mark.asyncio
async def test_without_change_core_enabled_the_healer_waits() -> None:
    healer = Healer()
    await incidents.record("response_watchdog_closed", "jarvis_coordinator", "x", key="x")
    await healer.classify_new()
    assert await healer.heal_core() == []
    assert (await _incident("response_watchdog_closed")).status == "open"


async def _task(task_id: str) -> Task:
    async with session_scope() as session:
        return (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()


@pytest.mark.asyncio
async def test_a_setup_error_starts_no_repair_and_is_said_when_the_owner_uses_the_app(builders) -> None:
    from app.services.app_repair import start_app_repair
    from tests.test_app_builder import _app_tool

    app_ = await app_platform.install_package(clippings())
    message = ("Function fetch_page failed (call): CockpitError: 403 accessNotConfigured: Gmail API has not been "
               "used in project 741745651690 before or it is disabled. Enable it by visiting "
               "https://console.developers.google.com/apis/api/gmail.googleapis.com/overview?project=741745651690 then retry.")
    assert await start_app_repair(app_, [{"version": 1, "message": message, "count": 1}]) is None
    row = await _incident("app_setup")
    assert row.classification is None and not row.owner_facing  # only the owner uses it: said on use
    assert row.evidence_json["fix"].startswith("Enable the Google API in the Google Cloud project: https://console")

    used = await _app_tool("call_app_function", {"app": "clippings", "function": "daily_summary"})
    assert used["ok"] is True and used["needs_you"][0]["what_to_do"] == row.evidence_json["fix"]
    again = await _app_tool("app_status", {"app": "clippings"})
    assert again["needs_you"]  # still true until it is fixed; Jarvis says it on each use where it matters

    # A schedule hit it: nobody was there, so Jarvis says it at the next natural moment.
    await start_app_repair(app_, [{"version": 1, "message": "Function daily_summary failed (schedule): SetupError: "
                                                            "Calendar is off | fix: Turn the Calendar API on", "count": 1}])
    async with session_scope() as session:
        rows = (await session.execute(select(Incident).where(Incident.kind == "app_setup"))).scalars().all()
    background = next(row for row in rows if "Calendar" in row.summary)
    assert background.owner_facing and background.evidence_json["fix"] == "Turn the Calendar API on"


@pytest.mark.asyncio
async def test_a_code_error_repair_is_followed_up_as_an_incident(builders) -> None:
    from app.services.app_repair import start_app_repair

    app_ = await app_platform.install_package(clippings())
    task_id = await start_app_repair(app_, [{"version": 1, "message": "Function fetch_page failed (schedule): "
                                                                      "KeyError: 'url'", "count": 3}])
    row = await _incident("app_error")
    assert task_id and row.task_id == task_id and row.status == "fixing" and row.evidence_json["background"]
    await _set_task(task_id, "failed", "gave up")
    await Healer().follow_up()
    row = await _incident("app_error")
    assert row.status == "unfixed" and row.owner_facing  # a schedule uses it


@pytest.mark.asyncio
async def test_setup_error_from_a_function(tmp_path: Path) -> None:
    result, _ = await _run(tmp_path, "def handle(input, cockpit):\n"
                                     "    cockpit.setup_error('Gmail is off', 'Enable the Gmail API')\n")
    assert not result.ok and result.error == "SetupError: Gmail is off | fix: Enable the Gmail API"
    from app.app_platform.errors import classify as classify_error, setup_fix
    assert classify_error(result.error) == "setup" and setup_fix(result.error) == "Enable the Gmail API"


@pytest.mark.asyncio
async def test_function_tests_count_requests_per_host() -> None:
    from app.app_platform import check

    def loop(manifest, root):
        code = (root / "functions/fetch_page.py").read_text(encoding="utf-8")
        code = code.replace("    response = cockpit.fetch(url)\n",
                            "    for _ in range(int(input.get('times') or 1)):\n        response = cockpit.fetch(url)\n")
        (root / "functions/fetch_page.py").write_text(code, encoding="utf-8")
        tests = json.loads((root / "tests/functions.json").read_text(encoding="utf-8"))
        page = next(test for test in tests["tests"] if test["name"] == "saves a page's text")
        for times in (6, 21):
            tests["tests"].append({**page, "name": f"fetches {times} times", "input": {**page["input"], "times": times}})
        (root / "tests/functions.json").write_text(json.dumps(tests), encoding="utf-8")

    root = clippings(loop, name="loop")
    manifest, schemas = check.load_package(root)
    reports, _ = await check._function_tests(root, manifest, schemas)
    by_name = {report["name"].split(": ", 1)[1]: report for report in reports}
    assert by_name["saves a page's text"]["requests"] == {"www.example.org": 1}
    assert by_name["fetches 6 times"]["ok"] and "batch" in by_name["fetches 6 times"]["warnings"][0]
    assert not by_name["fetches 21 times"]["ok"]
    assert "made 21 requests to www.example.org" in by_name["fetches 21 times"]["problems"][0]


@pytest.mark.asyncio
async def test_an_app_repair_escalates_a_core_cause_to_a_change_core_task(builders) -> None:
    from app.jarvis_tasks import task_mcp
    from tests.test_core_changes import claimed

    claim = await claimed("escalate")
    args = argparse.Namespace(task_id=claim.task_id, attempt_id=claim.attempt_id, run_id=claim.execution_run_id,
                              claim_token=claim.claim_token, workspace=Path(claim.workspace_path))
    started = await task_mcp._start_core_change({
        "summary": "The function host drops a function's output above 64 KiB.",
        "evidence": "inbox run 14:30 returned 70 KiB; output_json empty"}, args)
    assert started["status"] == "started" and "Finish this repair" in started["next"]
    core = await _task(started["task_id"])
    assert core.origin_surface == "healer" and "function host drops" in core.goal
    assert claim.task_id[:8] in core.goal
    again = await task_mcp._start_core_change({
        "summary": "The function host drops a function's output above 64 KiB.",
        "evidence": "inbox run 14:30 returned 70 KiB; output_json empty"}, args)
    assert again["task_id"] == started["task_id"]  # a replayed call starts nothing new
