"""Plan 21 stage 6: a build from a document is checked against it by someone else, at most twice."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


from app import app_platform
from app.config import settings


from app.jarvis_tasks.task_mcp import _call, _handle, _install_notes, _tool_catalog
from app.services import app_reviews
from app.services.jarvis.tool_catalog import get_jarvis_tool_definitions
from app.services.tasks.app_changes import wake_app_change_waiters
from app.services.tasks.service import task_service
from app.services.tasks.worker_coordinator import worker_coordinator
from app.services.tasks.workflows import load_workflow
from tests.test_app_data_and_try import diary
from tests.test_core_changes import reclaim

PUBLICATION = {"title": "Built Diary", "body": "A diary.", "source_event_sequences": [], "operation_key": "publish"}
MUST = {"requirement": "2", "severity": "must_fix", "problem": "The backup has 200 entries", "evidence": "ran it"}
MINOR = {"requirement": "1", "severity": "minor", "problem": "Small text", "evidence": "screenshot"}


@pytest.fixture(autouse=True)
def platform(monkeypatch):
    monkeypatch.setattr(settings, "task_workflow_allowlist", ",".join(
        f"{name}:{load_workflow(name).digest}" for name in ("build_app@1", "review_app@1")))

    async def passes(root, *, screenshots=None):
        return {"ok": True, "problems": [], "tests": []}

    async def harness(job, **_):
        return {"tests": [{"ok": True, "error": None, "problems": [], "text": "", "screenshot": None}]}

    async def no_seeds(app):
        return []
    monkeypatch.setattr(app_platform, "check_package", passes)
    monkeypatch.setattr(app_platform, "run_seeds", no_seeds)
    monkeypatch.setattr("app.app_platform.check.live._run_harness", harness)
    monkeypatch.setattr(app_platform, "untried", lambda *_: [])


def _args(claim, schema: str) -> argparse.Namespace:
    return argparse.Namespace(task_id=claim.task_id, run_id=claim.execution_run_id, attempt_id=claim.attempt_id,
                              claim_token=claim.claim_token, workspace=Path(claim.workspace_path), workflow_schema=schema)


async def _build(tmp_path: Path, goal: str | None = None) -> argparse.Namespace:
    guide = tmp_path / "Build guide.md"
    guide.write_text("# Guide\nExport everything.")
    created = await task_service.dispatch(
        goal=goal or f'Build a new app: a diary (Specification: "{guide}". Read the whole document.)',
        origin_surface="test", idempotency_key="build", execution_kind="workflow",
        execution_config={"definition": "build_app@1"})
    worker = await worker_coordinator.activate(process_identity="builder", worker_id="builder")
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    assert claim is not None and claim.task_id == created.task.id
    args = _args(claim, "app-build.v1")
    args.workspace.mkdir(parents=True, exist_ok=True)
    diary(args.workspace / "app", seed=False)
    return args


def _requirements(args, status: str = "done") -> None:
    (args.workspace / "requirements.json").write_text(json.dumps({"requirements": [
        {"id": "1", "text": "Show the day", "source": "Screens", "status": "done", "evidence": "seen"},
        {"id": "2", "text": "Export every entry", "source": "Backup", "status": status, "evidence": "tried twice"}]}))


def _checked(findings: list[dict]) -> list[dict]:
    unmet = {item["requirement"] for item in findings if item["severity"] == "must_fix"}
    return [{"requirement": name, "verdict": "not_met" if name in unmet else "met", "how": "ran it and looked"}
            for name in ("1", "2")]


async def _review(key: str, findings: list[dict], *, fail: bool = False) -> dict:
    """The reviewer's run: its material, and its published findings. The builder is parked meanwhile."""
    worker = await worker_coordinator.activate(process_identity=key, worker_id=key)
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    assert claim is not None and claim.origin_turn_id is None
    args = _args(claim, "app-review.v1")
    args.workspace.mkdir(parents=True, exist_ok=True)
    material = await _call("review_material", {}, args)
    if fail:
        await _call("task_finish", {"summary": "Can't read the document", "status": "failed", "operation_key": "f"}, args)
    else:
        publication = {"title": "Checked", "body": "It mostly works.", "source_event_sequences": [], "findings": [],
                       "operation_key": "no"}
        with pytest.raises(ValueError, match="too, each in the app itself: 2"):
            await _call("result_publish", {**publication, "checked": _checked([])[:1]}, args)
        with pytest.raises(ValueError, match="without a finding: 2"):
            await _call("result_publish", {**publication, "checked": _checked([MUST])}, args)
        await _call("result_publish", {"title": "Checked", "body": "It mostly works.", "source_event_sequences": [],
                                       "checked": _checked(findings), "findings": findings, "operation_key": key}, args)
    return {**material, "workspace": args.workspace}


async def _resume(args, key: str) -> argparse.Namespace:
    assert await wake_app_change_waiters() == 1
    from app.services.tasks.reminder_scheduler import reminder_scheduler
    await reminder_scheduler.run_due()
    claim = await reclaim(key)
    assert claim.task_id == args.task_id and claim.execution_run_id == args.run_id
    resumed = _args(claim, "app-build.v1")
    assert resumed.workspace == args.workspace  # the package is still there
    return resumed


async def _body(task_id: str) -> str:
    return (await task_service.get_task(task_id)).artifacts[-1].content_json["content"]["body"]


@pytest.mark.asyncio
async def test_findings_go_back_to_the_builder_and_are_checked_again(tmp_path) -> None:
    args = await _build(tmp_path)
    assert "requirements.json" in (await _call("result_publish", PUBLICATION, args))["problems"][0]
    with pytest.raises(ValueError, match="requirements.json"):
        await _call("app_review", {}, args)
    _requirements(args)
    assert "app_review" in (await _call("result_publish", PUBLICATION, args))["problems"][0]

    started = await _call("app_review", {"notes": "All done."}, args)
    assert started["status"] == "reviewing"
    review = (await task_service.get_task(started["task_id"])).task
    assert review.presentation_policy == "silent" and str(tmp_path) not in review.goal
    parent = (await task_service.get_task(args.task_id)).task
    assert parent.status == "waiting_until" and parent.wait_reason.startswith("Waiting for an independent check")

    first = await _review("reviewer-1", [MUST, MINOR])
    assert first["document"].endswith("Build guide.md") and first["builder_notes"] == "All done."
    assert first["review"] == 1 and first["your_earlier_findings"] == [] and len(first["requirements"]) == 2
    assert (first["workspace"] / "app" / "cockpit-app.json").is_file()
    assert "**Must fix** (2): The backup has 200 entries" in await _body(review.id)

    args = await _resume(args, "builder-2")
    outcome = await _call("app_review", {}, args)
    assert outcome["status"] == "changes_needed" and outcome["reviews_left"] == 1
    assert [item["severity"] for item in outcome["findings"]] == ["must_fix", "minor"]
    assert "must_fix" in (await _call("result_publish", PUBLICATION, args))["problems"][0]

    page = args.workspace / "app" / "ui" / "index.html"
    page.write_text(page.read_text() + "<!-- all entries -->")
    assert "changed since its review" in (await _call("result_publish", PUBLICATION, args))["problems"][0]
    again = await _call("app_review", {"notes": "Pages through everything now."}, args)
    assert again["status"] == "reviewing" and again["task_id"] == started["task_id"]
    second = await _review("reviewer-2", [MINOR])
    assert second["review"] == 2 and second["your_earlier_findings"] == [MUST, MINOR]
    assert "all entries" in (second["workspace"] / "app" / "ui" / "index.html").read_text()

    args = await _resume(args, "builder-3")
    assert (await _call("app_review", {}, args))["status"] == "approved"
    published = await _call("result_publish", PUBLICATION, args)
    assert published["status"] == "completed"
    body = await _body(args.task_id)
    assert "Requirements of the document: 2 done, 0 partly, 0 not done." in body
    assert "Independently checked against the document." in body and "Open after" not in body
    assert await _call("result_publish", PUBLICATION, args) == published


@pytest.mark.asyncio
async def test_after_two_reviews_it_is_installed_and_says_what_is_open(tmp_path) -> None:
    args = await _build(tmp_path)
    _requirements(args, "partly")
    page = args.workspace / "app" / "ui" / "index.html"
    for round_ in (1, 2):
        assert (await _call("app_review", {}, args))["status"] == "reviewing"
        await _review(f"reviewer-{round_}", [MUST])
        args = await _resume(args, f"builder-{round_}")
        page.write_text(page.read_text() + f"<!-- {round_} -->")
    last = await _call("app_review", {}, args)  # no third one
    assert last["status"] == "changes_needed" and last["reviews_left"] == 0 and "earlier version" in last["note"]
    assert (await _call("result_publish", PUBLICATION, args))["status"] == "completed"
    body = await _body(args.task_id)
    assert "- Partly: Export every entry (tried twice)" in body
    assert "changed the app afterwards; that was not checked again" in body and "- 2: The backup has 200 entries" in body


@pytest.mark.asyncio
async def test_a_review_that_cannot_run_is_said_and_stops_nothing(tmp_path, monkeypatch) -> None:
    args = await _build(tmp_path)
    _requirements(args)
    await _call("app_review", {}, args)
    await _review("reviewer", [], fail=True)
    args = await _resume(args, "builder-2")
    assert (await _call("app_review", {}, args))["status"] == "unavailable"
    assert (await _call("result_publish", PUBLICATION, args))["status"] == "completed"
    assert "Not independently checked" in await _body(args.task_id)


@pytest.mark.asyncio
async def test_without_the_review_workflow_a_build_still_lands(tmp_path, monkeypatch) -> None:
    args = await _build(tmp_path)
    _requirements(args)
    monkeypatch.setattr(settings, "task_workflow_allowlist", f"build_app@1:{load_workflow('build_app@1').digest}")
    assert (await _call("app_review", {}, args))["status"] == "unavailable"
    assert (await _call("result_publish", PUBLICATION, args))["status"] == "completed"


@pytest.mark.asyncio
async def test_a_small_build_is_not_reviewed(tmp_path) -> None:
    args = await _build(tmp_path, goal="Build a new app: a diary")
    with pytest.raises(ValueError, match="names none"):
        await _call("app_review", {}, args)
    assert (await _call("result_publish", PUBLICATION, args))["status"] == "completed"
    assert await _body(args.task_id) == "A diary."


@pytest.mark.asyncio
async def test_a_review_needs_a_ready_package_and_a_true_list(tmp_path, monkeypatch) -> None:
    args = await _build(tmp_path)
    (args.workspace / "requirements.json").write_text(json.dumps({"requirements": [
        {"id": "1", "text": "x", "source": "y", "status": "done", "evidence": ""}]}))
    with pytest.raises(ValueError, match="evidence"):
        await _call("app_review", {}, args)
    _requirements(args)
    monkeypatch.setattr(app_platform, "untried", lambda *_: ["Try it first"])
    assert await _call("app_review", {}, args) == {"status": "not_ready", "problems": ["Try it first"]}
    assert (await _call("result_publish", PUBLICATION, args))["problems"] == ["Try it first"]


@pytest.mark.asyncio
async def test_a_follow_up_run_is_not_held_to_the_document(tmp_path) -> None:
    args = await _build(tmp_path)
    admission = await task_service.continue_task(args.task_id, content="Make the button blue", origin="test",
                                                 idempotency_key="later")
    assert await app_reviews.specification(args.run_id) is not None
    assert await app_reviews.specification(admission.run.id) is None


@pytest.mark.asyncio
async def test_the_reviewers_tools_and_who_can_start_it(tmp_path) -> None:
    definition = load_workflow("review_app@1")
    catalog = {tool["name"]: tool for tool in await _tool_catalog("app-review.v1", list(definition.capabilities))}
    assert set(catalog) == {"task_history", "review_material", "app_try", "result_publish", "task_finish"}
    assert "findings" in catalog["result_publish"]["inputSchema"]["required"]
    starts = next((tool for tool in get_jarvis_tool_definitions("openai_live") if tool["name"] == "start_workflow"), None)
    assert starts is None or not any("review_app" in item for item in starts["parameters"]["properties"]["definition"]["enum"])
    assert _install_notes(SimpleNamespace(workspace=tmp_path, run_id="r")) == ""
    many = app_reviews.clipped([f"line {n} " + "x" * 300 for n in range(100)])
    assert sum(map(len, many)) < 7_000 and "more lines" in many[-1]


def test_the_digest_ignores_only_the_version(tmp_path) -> None:
    first, second = diary(tmp_path / "a"), diary(tmp_path / "b", version=7)
    assert app_reviews.digest(first) == app_reviews.digest(second)
    (second / "schemas" / "entry.json").write_text("{}")
    assert app_reviews.digest(first) != app_reviews.digest(second)


@pytest.mark.asyncio
async def test_a_tries_screenshot_is_returned_as_an_image(tmp_path, monkeypatch) -> None:
    args = await _build(tmp_path)
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG")

    async def tried(*_, **__):
        return {"ok": True, "ui": {"screenshot": str(shot)}, "calls": [], "seed": []}
    monkeypatch.setattr(app_platform, "try_package", tried)
    answer = await _handle({"id": 1, "method": "tools/call", "params": {"name": "app_try", "arguments": {}}}, args)
    assert [item["type"] for item in answer["result"]["content"]] == ["text", "image"]
