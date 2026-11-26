"""Plan 21 stage 7: the model follows the work, and a large task waits or asks rather than dropping a tier."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.services.agent_task_runtime import agent_task_runtime
from app.services.harness import harness
from app.services.tasks import model_tiers
from app.services.tasks.service import task_service
from app.services.tasks.worker import TaskWorker
from app.services.tasks.workflows import load_workflow
from tests.test_harness_contract import RENDER, WORK, scripted  # noqa: F401

ALLOWED = "claude-haiku-5-5,claude-opus-5-5,claude-sonnet-5-5,gpt-5.6-luna,gpt-5.6-sol"


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(settings, "task_harness_order", "claude,codex")
    monkeypatch.setattr(settings, "task_execution_model_allowlist", ALLOWED)
    monkeypatch.setattr(settings, "task_workflow_allowlist", ",".join(
        f"{name}:{load_workflow(name).digest}" for name in ("build_app@1", "review_app@1", "change_core@1")))
    monkeypatch.setattr(type(harness("claude")), "subscription_enabled", lambda self: True)


async def _choice(config: dict, *, goal: str = "Work") -> tuple[str, str, str]:
    made = await task_service.dispatch(goal=goal, origin_surface="test", idempotency_key=goal + str(config),
        execution_kind="workflow" if "definition" in config else "agent", execution_config=config)
    stored = (await task_service.get_task(made.task.id)).runs[0].configuration_json or {}
    tier = await model_tiers.run_tier(made.task.id, stored)
    choice = await model_tiers.choose(tier, stored, "claude")
    return choice.tier, choice.model, choice.effort


@pytest.mark.asyncio
async def test_the_work_decides_the_model():
    build = {"definition": "build_app@1"}
    assert await _choice({}) == ("normal", "claude-sonnet-5-5", "medium")
    assert await _choice({"tier": "small"}) == ("small", "claude-haiku-5-5", "low")
    assert await _choice({"tier": "large"}) == ("large", "claude-opus-5-5", "medium")
    assert await _choice(build) == ("normal", "claude-sonnet-5-5", "medium")
    assert await _choice(build, goal='Build (Specification: "C:/guide.md". Read it.)') == ("large", "claude-opus-5-5", "medium")
    assert await _choice({**build, "tier": "normal"}, goal='Build (Specification: "C:/g.md". Read it.)') == (
        "normal", "claude-sonnet-5-5", "medium")
    assert await _choice({"definition": "review_app@1"}) == ("large", "claude-opus-5-5", "medium")
    assert await _choice({"definition": "change_core@1"}) == ("large", "claude-opus-5-5", "high")


async def _say(arguments: dict) -> dict:
    from app.services.jarvis.brain import RestrictedBrainGateway
    return (await RestrictedBrainGateway().execute(tool_name="model_tiers", arguments=arguments, call_id="tiers", conversation_id="c",
                                       origin_turn_id=None)).output


@pytest.mark.asyncio
async def test_the_owner_changes_a_tier_within_the_allowlist(monkeypatch):
    assert "claude-haiku-5-5" in (await _say({}))["allowed_models"]
    said = await _say({"tier": "normal", "model": "claude-opus-5-5", "effort": "high"})
    assert said["tiers"]["normal"] == {"effort": "high", "changed": True,
                                       "models": {"claude": "claude-opus-5-5", "codex": "gpt-5.6-luna"}}
    assert await _choice({}) == ("normal", "claude-opus-5-5", "high")
    assert (await _say({"tier": "normal", "model": "claude-fable-5-2"}))["changed"] is False
    for wrong in ({"model": "claude-fable-5-2"}, {"effort": "max"}, {}, {"effort": "low", "reset": True}):
        with pytest.raises(ValueError):
            await model_tiers.change_tier("normal", **wrong)
    # A model taken off the allowlist stops being used, whoever chose it.
    monkeypatch.setattr(settings, "task_execution_model_allowlist", "claude-sonnet-5-5")
    assert (await _choice({"tier": "large"}))[1] == "claude-sonnet-5-5"
    assert (await model_tiers.change_tier("normal", reset=True))["normal"]["changed"] is False


@pytest.mark.asyncio
async def test_settings_show_and_change_the_tiers():
    from fastapi import HTTPException
    from app.api.model_tiers import TierChange, get_tiers, put_tier
    shown = await get_tiers()
    assert [item["tier"] for item in shown["tiers"]] == ["small", "normal", "large"]
    assert shown["harnesses"] == ["claude", "codex"] and shown["models"]["codex"] == ["gpt-5.6-luna", "gpt-5.6-sol"]
    changed = await put_tier(TierChange(tier="small", effort="medium"))
    assert changed["tiers"][0]["effort"] == "medium" and changed["tiers"][0]["changed"]
    with pytest.raises(HTTPException):
        await put_tier(TierChange(tier="small", model="gpt-9"))


async def _spend(utilization: float, *, hours: float, name: str = "five_hour") -> None:
    resets = int((datetime.now(timezone.utc) + timedelta(hours=hours)).timestamp())
    key = f"{name}-{hours}-{utilization}"
    other = await task_service.dispatch(goal="Earlier", origin_surface="test", idempotency_key=f"earlier-{key}")
    await task_service.record_event(other.task.id, event_type="task.auth.quota", idempotency_key=f"quota-{key}",
        payload={"harness": "claude", "status": "allowed",
                 "windows": {name: {"utilization": utilization, "resetsAt": resets, "status": "allowed"}}})
    await task_service.cancel(other.task.id, idempotency_key=f"drop-{key}")


@pytest.mark.parametrize("used, hours, name, held", [
    (0.95, -1, "five_hour", False), (0.95, 40, "seven_day_sonnet", False), (0.80, 2, "five_hour", False),
    (0.92, 2, "five_hour", True), (0.92, 40, "seven_day_opus", True)])
@pytest.mark.asyncio
async def test_only_a_window_that_still_counts_holds_a_large_run(used, hours, name, held):
    await _spend(used, hours=hours, name=name)
    found = await model_tiers.nearly_spent("claude", "claude-opus-5-5")
    assert (found is not None and found[0] == used) if held else found is None
    assert await model_tiers.nearly_spent("codex", "gpt-5.6-sol") is None


async def _worker() -> TaskWorker:
    worker = TaskWorker(runtime=agent_task_runtime)
    assert await worker.activate(process_identity="tier-worker")
    return worker


async def _hard():
    return (await task_service.dispatch(goal="Hard", origin_surface="test", idempotency_key="hard",
                                        execution_config={"tier": "large"})).task


@pytest.mark.asyncio
async def test_a_large_task_waits_for_a_window_that_resets_soon(scripted):  # noqa: F811
    sessions = scripted("claude", RENDER["claude"](WORK))
    await _spend(0.95, hours=0.5)
    task = await _hard()
    worker = await _worker()
    await worker.run_once()
    detail = await task_service.get_task(task.id)
    assert detail.task.status == "waiting_until" and "Waiting for claude-opus-5-5: 95%" in detail.task.wait_reason
    assert not sessions and not detail.questions
    # It holds no worker meanwhile.
    await task_service.dispatch(goal="Everyday", origin_surface="test", idempotency_key="everyday")
    assert (await worker.run_once()).status == "completed"
    assert sessions[0].opened["model"] == "claude-sonnet-5-5"


@pytest.mark.asyncio
async def test_a_large_task_continues_on_its_model_when_the_window_has_reset(scripted, monkeypatch):  # noqa: F811
    from app.services.tasks.reminder_scheduler import reminder_scheduler
    sessions = scripted("claude", RENDER["claude"](WORK))
    await _spend(0.95, hours=0.5)
    task = await _hard()
    worker = await _worker()
    await worker.run_once()
    from app.db.session import session_scope
    from app.services.tasks import lifecycle
    async with session_scope() as session:
        row = await lifecycle.lock_task(session, task.id)
        row.resume_at = datetime.now(timezone.utc)

    async def reset(*_):
        return None
    monkeypatch.setattr(model_tiers, "nearly_spent", reset)
    await reminder_scheduler.run_due()
    assert (await worker.run_once()).status == "completed"
    assert sessions[0].opened["model"] == "claude-opus-5-5"


@pytest.mark.asyncio
async def test_a_large_task_asks_before_a_long_wait_and_only_the_owner_answers(scripted):  # noqa: F811
    sessions = scripted("claude", RENDER["claude"](WORK))
    await _spend(0.97, hours=50, name="seven_day")
    task = await _hard()
    worker = await _worker()
    await worker.run_once()
    detail = await task_service.get_task(task.id)
    question = detail.questions[0]
    assert detail.task.status == "waiting_for_input" and question.owner_only and not sessions
    await task_service.answer_question(task.id, question.id, answer=model_tiers.NORMAL_LABEL, idempotency_key="answer")
    assert (await worker.run_once()).status == "completed"
    assert sessions[0].opened["model"] == "claude-sonnet-5-5"
    detail = await task_service.get_task(task.id)
    assert len(detail.questions) == 1
    usage = detail.attempts[-1].usage_summary_json
    assert (usage["tier"], usage["model"], usage["reasoning_effort"]) == ("normal", "claude-sonnet-5-5", "medium")
    assert usage["total"]["totalTokens"] == 80


@pytest.mark.asyncio
async def test_the_owner_may_choose_to_wait(scripted):  # noqa: F811
    sessions = scripted("claude", RENDER["claude"](WORK))
    await _spend(0.97, hours=50, name="seven_day")
    task = await _hard()
    worker = await _worker()
    await worker.run_once()
    question = (await task_service.get_task(task.id)).questions[0]
    await task_service.answer_question(task.id, question.id, answer=model_tiers.WAIT_LABEL, idempotency_key="answer")
    await worker.run_once()
    assert (await task_service.get_task(task.id)).task.status == "waiting_until" and not sessions


@pytest.mark.asyncio
async def test_a_run_that_hits_the_limit_waits_for_the_reset_and_picks_up_again(scripted, monkeypatch):  # noqa: F811
    from claude_agent_sdk import RateLimitEvent, RateLimitInfo
    from tests.test_harness_contract import claude_native
    resets = int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp())
    limit = RateLimitEvent(rate_limit_info=RateLimitInfo(status="rejected", resets_at=resets, rate_limit_type="five_hour",
        raw={"unifiedWindows": {"five_hour": {"utilization": 1.0, "resetsAt": resets, "status": "rejected"}}}),
        uuid="u", session_id="thread")
    frames = claude_native([("message", "Halfway")], status="failed")
    sessions = scripted("claude", frames[:-1] + [limit, frames[-1]])
    task = (await task_service.dispatch(goal="Long work", origin_surface="test", idempotency_key="long")).task
    worker = await _worker()
    await worker.run_once()
    detail = await task_service.get_task(task.id)
    assert detail.task.status == "waiting_until" and "usage limit ran out" in detail.task.wait_reason
    assert detail.task.resume_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc) + timedelta(hours=2)
    # Once it has reset, the same run goes on in the same thread.
    from app.db.session import session_scope
    from app.services.tasks import lifecycle
    from app.services.tasks.reminder_scheduler import reminder_scheduler
    async with session_scope() as session:
        row = await lifecycle.lock_task(session, task.id)
        row.resume_at = datetime.now(timezone.utc)
    monkeypatch.setattr("app.services.runtime_auth_routes.task_subscription_denials", _none)
    await reminder_scheduler.run_due()
    sessions = scripted("claude", RENDER["claude"](WORK))
    assert (await worker.run_once()).status == "completed"
    detail = await task_service.get_task(task.id)
    assert len(detail.runs) == 1 and sessions[-1].opened["resume"] == "thread"


async def _none(*_):
    return {}


@pytest.mark.asyncio
async def test_a_brief_takes_a_tier_before_it_starts():
    made = await task_service.dispatch(goal="Build a new app: plants", origin_surface="test", idempotency_key="brief",
        execution_kind="workflow", execution_config={"definition": "build_app@1"}, briefing=True)
    await task_service.update_brief(made.task.id, tier="large", idempotency_key="opus")
    with pytest.raises(ValueError, match="workflows"):
        await task_service.update_brief(made.task.id, tier="small", idempotency_key="haiku")
    run = (await task_service.get_task(made.task.id)).runs[0]
    assert run.configuration_json["tier"] == "large" and run.configuration_json["definition"] == "build_app@1"
