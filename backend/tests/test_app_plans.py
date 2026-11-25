"""Plan 21 stage 8: a plan page is written first, built from, and shows what is built."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app import app_platform
from app.config import settings
from app.jarvis_tasks.task_mcp import _call, _install_built_app
from app.services import app_plans, app_reviews
from app.services.jarvis.tool_catalog import get_jarvis_tool_definitions
from app.services.pages import service as pages
from app.services.results.types import PAGE_OUTPUT
from app.services.tasks import model_tiers
from app.services.tasks.service import task_service
from app.services.tasks.worker_coordinator import worker_coordinator
from app.services.tasks.workflows import load_workflow
from tests.test_app_builder import _app_tool
from tests.test_core_changes import reclaim
from tests.test_app_reviews import MUST, PUBLICATION, _args, _build, _resume, platform  # noqa: F401

BODY = """## Goal
Keep a diary.

## Requirements

### Day
- **R1** The day's entries show, newest first.
- **R2** Export writes every entry to one file.
"""


@pytest.fixture(autouse=True)
def planning(platform, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "task_workflow_allowlist", ",".join(
        f"{name}:{load_workflow(name).digest}" for name in ("build_app@1", "review_app@1", "plan_app@1")))


async def _claim(key: str, schema: str):
    worker = await worker_coordinator.activate(process_identity=key, worker_id=key)
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    args = _args(claim, schema)
    args.workspace.mkdir(parents=True, exist_ok=True)
    return args


async def _plan(body: str = BODY) -> tuple[str, str]:
    """A plan as its worker publishes it: the task's id and the page's key."""
    made = await task_service.dispatch(goal="Plan a diary app", origin_surface="test", idempotency_key="plan",
        execution_kind="workflow", execution_config={"definition": "plan_app@1"})
    args = await _claim("planner", PAGE_OUTPUT)
    content = {"title": "Plan: Diary", "summary": "A diary.", "source_event_sequences": [], "operation_key": "p"}
    with pytest.raises(ValueError, match="R1"):
        await _call("result_publish", {**content, "body": "# Just text"}, args)
    with pytest.raises(ValueError, match="twice: R1"):
        await _call("result_publish", {**content, "body": body + "- **R1** Again."}, args)
    # Which app it is the plan of isn't the worker's to say.
    await _call("result_publish", {**content, "body": body, "plan": "notes"}, args)
    record = await pages.find_page("Plan: Diary")
    assert "plan" not in record["value"] and record["value"]["body"] == body.strip()
    return made.task.id, record["key"]


@pytest.mark.asyncio
async def test_a_plan_is_a_page_the_large_model_writes_and_asks_only_the_owner_about() -> None:
    task_id, key = await _plan()
    detail = await task_service.get_task(task_id)
    config = detail.runs[0].configuration_json
    assert await model_tiers.run_tier(task_id, config) == "large"
    assert load_workflow("plan_app@1").output_schema == PAGE_OUTPUT
    start = next(tool for tool in get_jarvis_tool_definitions() if tool["name"] == "start_workflow")
    assert "plan_app@1" in start["parameters"]["properties"]["definition"]["enum"]
    # A follow-up revises the same page.
    await app_platform.put_record("pages", "page", key, {**(await app_platform.get_record("pages", "page", key))["value"],
                                                         "plan": "diary"}, expected_revision=1)
    await task_service.continue_task(task_id, content="Also photos", origin="test", idempotency_key="more")
    args = _args(await reclaim("planner-2"), PAGE_OUTPUT)
    await _call("result_publish", {"title": "Plan: Diary", "body": BODY + "- **R3** Photos.", "base_revision": 2,
                                   "source_event_sequences": [], "operation_key": "p2"}, args)
    value = (await app_platform.get_record("pages", "page", key))["value"]
    assert value["plan"] == "diary" and "R3" in value["body"]


@pytest.mark.asyncio
async def test_build_it_starts_from_the_page_as_it_is_now() -> None:
    _, key = await _plan()
    record = await app_platform.get_record("pages", "page", key)
    await pages.replace_page(record, {**record["value"], "body": BODY.replace("one file", "one CSV file")})
    started = await _app_tool("build_app", {"request": "", "plan": "Plan: Diary"})
    assert started["state"] == "started"
    task = (await task_service.get_task(started["task_id"])).task
    path = Path(app_reviews._SPECIFICATION.search(task.goal).group(1))
    assert "one CSV file" in path.read_text(encoding="utf-8") and app_plans.page_of(str(path)) == key
    assert path.name == "Plan Diary.md" and path.parent.name == "r2"
    assert await model_tiers.run_tier(started["task_id"], {"workflow": {"id": "build_app"}}) == "large"
    # An ordinary page isn't a plan.
    await app_platform.put_record("pages", "page", "other", {"title": "Holiday", "body": "Sun."})
    refused = await _app_tool("build_app", {"request": "Build it", "plan": "Holiday"})
    assert refused["state"] == "not_started" and "not an app plan" in refused["error"]


async def _built(tmp_path) -> tuple[str, object]:
    _, key = await _plan()
    path, app = await app_plans.snapshot(key)
    assert app is None
    args = await _build(tmp_path, goal=f'Build a new app: a diary (Specification: "{path}". Read it.)')
    return key, args


def _write(args, *ids: str, status: str = "done") -> None:
    (args.workspace / "requirements.json").write_text(json.dumps({"requirements": [
        {"id": name, "text": "x", "source": "plan", "status": status, "evidence": "ran | it\nwith 2,310"} for name in ids]}))


@pytest.mark.asyncio
async def test_the_page_shows_what_is_built_and_what_the_check_left_open(tmp_path) -> None:
    key, args = await _built(tmp_path)
    _write(args, "1", "2")
    with pytest.raises(ValueError, match="missing: R1, R2"):
        await _call("app_review", {}, args)
    _write(args, "R1", "R2")
    finding = {**MUST, "requirement": "R2"}
    for round_ in (1, 2):
        assert (await _call("app_review", {}, args))["status"] == "reviewing"
        await _review_plan(f"reviewer-{round_}", [finding])
        args = await _resume(args, f"builder-{round_}")
        page = args.workspace / "app" / "ui" / "index.html"
        page.write_text(page.read_text() + f"<!-- {round_} -->")
    # The owner changes R1 while it is being built: it wasn't built that way.
    record = await app_platform.get_record("pages", "page", key)
    await pages.replace_page(record, {**record["value"], "body": BODY.replace("newest first", "oldest first")})
    assert (await _call("result_publish", PUBLICATION, args))["status"] == "completed"
    value = (await app_platform.get_record("pages", "page", key))["value"]
    assert value["plan"] == "diary"
    assert "- **R1** The day's entries show, oldest first.\n" in value["body"]
    assert "- **R2** Export writes every entry to one file. — *Open after the check*: The backup has 200 entries" in value["body"]
    body = (await task_service.get_task(args.task_id)).artifacts[-1].content_json["content"]["body"]
    assert "The plan page shows what is built." in body
    # Undo returns to the plan as the owner left it, still the plan of this app.
    await pages.undo_page_change(key)
    value = (await app_platform.get_record("pages", "page", key))["value"]
    assert "Open after" not in value["body"] and value["plan"] == "diary"


async def _review_plan(key: str, findings: list[dict]) -> None:
    args = await _claim(key, "app-review.v1")
    await _call("review_material", {}, args)
    checked = [{"requirement": name, "verdict": "not_met" if any(item["requirement"] == name for item in findings) else "met",
                "how": "ran it and looked"} for name in ("R1", "R2")]
    await _call("result_publish", {"title": "Checked", "body": "Mostly.", "source_event_sequences": [],
                                   "checked": checked, "findings": findings, "operation_key": key}, args)


async def _installed(tmp_path, monkeypatch) -> str:
    key, args = await _built(tmp_path)
    _write(args, "R1", "R2")

    async def approved(*_):
        return [], []
    monkeypatch.setattr(app_reviews, "gate", approved)
    assert (await _install_built_app(args))["slug"] == "diary"
    assert (await _install_built_app(args))["slug"] == "diary"
    value = (await app_platform.get_record("pages", "page", key))["value"]
    assert value["body"].count("— *Done*: ran | it with 2,310") == 2
    assert app_plans.requirements(value["body"])["R1"] == "The day's entries show, newest first."
    await _call("result_publish", PUBLICATION, args)
    return key


async def _change(number: int, request: str = "bigger text"):
    await task_service.dispatch(goal=f"Change the installed app Diary (slug diary, version 1): {request}", origin_surface="test",
        idempotency_key=f"change-{number}", execution_kind="workflow", execution_config={"definition": "build_app@1"})
    args = await _claim(f"changer-{number}", "app-build.v1")
    out = await _call("app_checkout", {"app": "diary"}, args)
    manifest = args.workspace / "app" / "cockpit-app.json"
    value = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**value, "version": out["next_version"]}))
    return args, out


@pytest.mark.asyncio
async def test_a_later_change_keeps_the_plan_true(tmp_path, monkeypatch) -> None:
    key = await _installed(tmp_path, monkeypatch)
    args, out = await _change(1)
    assert out["plan"] == "plan.md"
    plan = args.workspace / "plan.md"
    changed = plan.read_text(encoding="utf-8") + "\n- **R3** Text is 18 px. — *Done*: looked."
    plan.write_text(changed + "\n- **R3** Twice.", encoding="utf-8")
    assert "twice" in (await _call("result_publish", PUBLICATION, args))["problems"][0]
    plan.write_text(changed, encoding="utf-8")
    assert (await _call("result_publish", PUBLICATION, args))["status"] == "completed"
    record = await app_platform.get_record("pages", "page", key)
    assert "R3" in record["value"]["body"] and record["value"]["plan"] == "diary"

    # The owner's own edit meanwhile wins; the report says the plan is behind.
    args, _ = await _change(2)
    await pages.replace_page(record, {**record["value"], "body": record["value"]["body"] + "\n- **R4** Mine."})
    (args.workspace / "plan.md").write_text(BODY, encoding="utf-8")
    await _call("result_publish", PUBLICATION, args)
    assert "R4" in (await app_platform.get_record("pages", "page", key))["value"]["body"]
    body = (await task_service.get_task(args.task_id)).artifacts[-1].content_json["content"]["body"]
    assert "changed meanwhile" in body

    # Building the changed plan again changes the app it belongs to.
    again = await _app_tool("build_app", {"request": "Build it", "plan": key})
    goal = (await task_service.get_task(again["task_id"])).task.goal
    assert goal.startswith("Change the installed app") and "slug diary" in goal and "Specification" in goal


@pytest.mark.asyncio
async def test_a_change_to_an_app_without_a_plan_and_a_failing_page_stop_nothing(tmp_path, monkeypatch) -> None:
    key = await _installed(tmp_path, monkeypatch)
    args, _ = await _change(1)
    (args.workspace / "plan.md").write_text(BODY + "- **R3** New.", encoding="utf-8")

    async def broken(*_):
        raise RuntimeError("store is down")
    monkeypatch.setattr(pages, "replace_page", broken)
    assert (await _call("result_publish", PUBLICATION, args))["status"] == "completed"
    body = (await task_service.get_task(args.task_id)).artifacts[-1].content_json["content"]["body"]
    assert "could not be updated" in body
    await app_platform.delete_record("pages", "page", key)
    args, out = await _change(2)
    assert "plan" not in out and not (args.workspace / "plan.md").exists()


@pytest.mark.asyncio
async def test_a_change_by_voice_keeps_the_form(monkeypatch) -> None:
    from app.services.pages import generator
    _, key = await _plan()
    seen = []

    async def change(current, instruction):
        seen.append(instruction)
        return generator.Text(current.title, current.summary, current.body + "\n- **R3** Photos.")
    monkeypatch.setattr(generator, "change_text", change)
    await pages.change_page("Also photos", key)
    assert "never renumber" in seen[0].replace("\n", " ")
    await app_platform.put_record("pages", "page", "other", {"title": "Holiday", "body": "Sun."})
    await pages.change_page("Rain", "other")
    assert "renumber" not in seen[1]
