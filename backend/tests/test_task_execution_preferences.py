from __future__ import annotations

import pytest
from sqlalchemy import select

from app.config import settings
from app.db.session import session_scope
from app.db.tables import Task, TaskExecutionRun
from app.services.orchestration.service import DecisionTools, TaskOrchestrationService
from app.services.tasks.execution_preferences import normalize_preferences
from app.services.tasks.service import task_service


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(settings, "task_orchestration_enabled", True)


@pytest.mark.asyncio
async def test_a_continuation_keeps_the_tier_without_mutating_the_existing_run_or_losing_replay():
    first = await task_service.dispatch(goal="Report", origin_surface="test", idempotency_key="original",
                                        execution_config={"tier": "small"})
    await task_service.complete(first.task.id, summary="Done", idempotency_key="done")
    followup = await task_service.continue_task(first.task.id, content="Expand report", origin="test", idempotency_key="followup")
    assert followup.run.configuration_json == {"tier": "small"}
    await task_service.complete(first.task.id, summary="Done again", idempotency_key="done-again")
    # The owner's word may go further than one tier.
    changed = await task_service.continue_task(first.task.id, content="Final version", origin="test", idempotency_key="changed",
                                               execution_config={"tier": "large"})
    assert changed.run.configuration_json == {"tier": "large"}
    replay = await task_service.continue_task(first.task.id, content="Expand report", origin="test", idempotency_key="followup")
    assert replay.run.id == followup.run.id
    async with session_scope() as session:
        original = await session.get(TaskExecutionRun, first.task.current_run_id)
        assert original.configuration_json == {"tier": "small"}


async def _decision(status: str = "failed") -> tuple[DecisionTools, Task]:
    task = (await task_service.dispatch(goal="Recover report", origin_surface="test", idempotency_key="failure",
                                        execution_config={"tier": "small"})).task
    if status == "failed":
        await task_service.complete(task.id, summary="Failure", status="failed", idempotency_key="failed")
    else:
        await task_service.ask_question(task.id, question="Choose environment", idempotency_key="environment")
    service = TaskOrchestrationService()
    assert await service.acquire()
    await service.intake()
    return DecisionTools(await service.claim()), task


@pytest.mark.asyncio
async def test_background_raises_a_failed_run_one_tier_at_most():
    tools, _ = await _decision()
    args = {"goal": "Repair report", "reason": "Substantial repair", "operation_key": "repair"}
    with pytest.raises(ValueError, match="normal at most"):
        await tools.call("delegate", {**args, "execution_preferences": {"tier": "large"}})
    first = await tools.call("delegate", {**args, "execution_preferences": {"tier": "normal"}})
    assert await tools.call("delegate", {**args, "execution_preferences": {"tier": "normal"}}) == first
    detail = await task_service.get_task(first["task_id"])
    assert detail.runs[0].configuration_json == {"tier": "normal"}
    async with session_scope() as session:
        assert len(list((await session.execute(select(Task))).scalars())) == 2


@pytest.mark.asyncio
async def test_background_keeps_the_tier_of_what_it_repairs():
    tools, _ = await _decision()
    made = await tools.call("delegate", {"goal": "Repair report", "reason": "Again", "operation_key": "repair"})
    assert (await task_service.get_task(made["task_id"])).runs[0].configuration_json == {"tier": "small"}


@pytest.mark.asyncio
async def test_background_pending_continuation_keeps_the_question_and_cannot_raise_a_run_that_has_not_failed():
    tools, task = await _decision("waiting")
    with pytest.raises(ValueError, match="small at most"):
        await tools.call("continue", {"content": "Harder", "execution_preferences": {"tier": "normal"},
                                      "reason": "Harder", "operation_key": "followup"})
    await tools.call("continue", {"content": "Same", "reason": "Accepted", "operation_key": "followup2"})
    detail = await task_service.get_task(task.id)
    assert detail.task.current_run_id == task.current_run_id
    assert detail.runs[-1].configuration_json == {"tier": "small"}
    from app.services.updates.presentations import task_presentation_service
    assert len(await task_presentation_service.list_pending()) == 1
    assert detail.questions[0].state == "asked"


@pytest.mark.parametrize("options", [{"model": "claude-opus-5-5"}, {"reasoning_effort": "high"}, {"tier": "huge"},
    {"sandbox": "danger-full-access"}, {"profile": "desktop"}, {"tier": True}])
def test_a_request_names_a_tier_and_nothing_else(options):
    with pytest.raises(ValueError):
        normalize_preferences(options)


def test_the_small_tier_runs_no_workflows():
    with pytest.raises(ValueError, match="run workflows"):
        normalize_preferences({"tier": "small"}, workflow=True)


def test_voice_and_background_share_one_schema():
    from app.jarvis_tasks.orchestration_mcp import catalog
    from app.services.jarvis.tool_catalog import get_jarvis_tool_definitions
    voice = {row["name"]: row["parameters"] for row in get_jarvis_tool_definitions()}
    background = {row["name"]: row["inputSchema"] for row in catalog()}
    assert voice["dispatch_task"]["properties"]["execution_preferences"] == background["delegate"]["properties"]["execution_preferences"]
    assert voice["continue_task"]["properties"]["execution_preferences"] == background["continue"]["properties"]["execution_preferences"]
    assert set(voice["dispatch_task"]["properties"]["execution_preferences"]["properties"]) == {"tier", "tools"}
