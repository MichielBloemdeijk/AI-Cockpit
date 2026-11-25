"""The model follows the work: three tiers, one table (plan 21, workstream 8).

A task holds a tier, never a model. The worker turns it into a model and effort
when an attempt starts, for the harness it runs on, so a changed tier reaches
everything that hasn't started. What the owner changed is stored; the rest is
the default, and TASK_EXECUTION_MODEL_ALLOWLIST limits both.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from app.config import settings
from app.db.session import session_scope
from app.db.tables import ModelTier, TaskEvent, TaskTurn

TIERS = ("small", "normal", "large")
EFFORTS = ("low", "medium", "high")
SMALL_NO_WORKFLOWS = "The small model doesn't run workflows yet; use normal or large"
# Work that needs the strongest model, and changes to Jarvis itself that also think harder (plan 19).
LARGE_WORKFLOWS = frozenset({"change_core", "review_app", "plan_app"})
WORKFLOW_EFFORT = {"change_core": "high"}
# A large run near the end of the subscription's window waits or asks; it never drops a tier by itself.
NEARLY_SPENT = 0.9
SHORT_WAIT_SECONDS = 3600
WAIT_LABEL, NORMAL_LABEL = "Wait", "Use the normal model"
_FAMILIES = ("opus", "sonnet", "haiku")


@dataclass(frozen=True, slots=True)
class TierChoice:
    tier: str
    model: str
    effort: str


def permitted_models() -> tuple[str, ...]:
    from app.services.harness import harness_order
    configured = settings.task_execution_model_allowlist.strip()
    if not configured:
        return tuple(item.default_model() for item in harness_order())
    return tuple(sorted({value.strip() for value in configured.split(",") if value.strip()}))


def _defaults() -> dict[str, dict[str, Any]]:
    return {
        "small": {"effort": "low", "models": {"claude": "claude-haiku-5-5", "codex": settings.codex_task_model}},
        "normal": {"effort": settings.task_reasoning_effort,
                   "models": {"claude": settings.claude_task_model, "codex": settings.codex_task_model}},
        "large": {"effort": "medium", "models": {"claude": "claude-opus-5-5", "codex": "gpt-5.6-sol"}},
    }


async def read_tiers() -> dict[str, dict[str, Any]]:
    """The table as it applies now: each tier's effort, its model per harness, and whether the owner changed it."""
    from app.services.harness import all_harnesses
    async with session_scope() as session:
        stored = {row.tier: row for row in (await session.execute(select(ModelTier))).scalars()}
    permitted, found = permitted_models(), {}
    for tier, default in _defaults().items():
        row = stored.get(tier)
        models = {}
        for identifier, harness in all_harnesses().items():
            chosen = (row.models_json if row else {}).get(identifier) or default["models"][identifier]
            models[identifier] = chosen if chosen in permitted else harness.default_model()
        found[tier] = {"effort": (row.effort if row else None) or default["effort"], "models": models,
                       "changed": row is not None}
    return found


async def change_tier(tier: str, *, model: str | None = None, effort: str | None = None,
                      reset: bool = False) -> dict[str, dict[str, Any]]:
    if tier not in TIERS:
        raise ValueError(f"The tiers are {', '.join(TIERS)}")
    if model is not None and model not in permitted_models():
        raise ValueError(f"That model isn't allowed; the allowed models are {', '.join(permitted_models())}")
    if effort is not None and effort not in EFFORTS:
        raise ValueError(f"The effort is {', '.join(EFFORTS)}")
    if reset == bool(model or effort):
        raise ValueError("Give a model or an effort to change, or reset the tier")
    async with session_scope() as session:
        row = await session.get(ModelTier, tier)
        if reset:
            if row is not None:
                await session.delete(row)
        else:
            if row is None:
                row = ModelTier(tier=tier, models_json={})
                session.add(row)
            if model is not None:
                from app.services.harness import harness_for_model
                row.models_json = {**row.models_json, harness_for_model(model).id: model}
            if effort is not None:
                row.effort = effort
    return await read_tiers()


def default_tier(config: dict[str, Any], *, from_document: bool = False) -> str:
    workflow = (config.get("workflow") or {}).get("id")
    return "large" if workflow in LARGE_WORKFLOWS or (workflow == "build_app" and from_document) else "normal"


def one_up(tier: str) -> str:
    return TIERS[min(TIERS.index(tier) + 1, len(TIERS) - 1)]


async def run_tier(task_id: str, config: dict[str, Any], *, session: Any = None) -> str:
    """What was asked for, or what the work calls for."""
    if config.get("tier") in TIERS:
        return config["tier"]
    from app.services.app_reviews import names_document
    query = select(TaskTurn.content).where(TaskTurn.task_id == task_id)
    if session is not None:
        contents = (await session.execute(query)).scalars().all()
    else:
        async with session_scope() as own:
            contents = (await own.execute(query)).scalars().all()
    return default_tier(config, from_document=any(names_document(item or "") for item in contents))


async def choose(tier: str, config: dict[str, Any], harness_id: str) -> TierChoice:
    row = (await read_tiers())[tier]
    least = WORKFLOW_EFFORT.get((config.get("workflow") or {}).get("id") or "", "low")
    return TierChoice(tier, row["models"][harness_id], max(row["effort"], least, key=EFFORTS.index))


async def nearly_spent(harness_id: str, model: str) -> tuple[float, datetime] | None:
    """The harness's nearly used-up subscription window that resets last, as (used, resets at)."""
    async with session_scope() as session:
        payloads = (await session.execute(
            select(TaskEvent.payload_json).where(TaskEvent.event_type == "task.auth.quota")
            .order_by(TaskEvent.created_at.desc()).limit(20))).scalars().all()
    payload = next((item for item in payloads if (item or {}).get("harness") == harness_id), None) or {}
    now = datetime.now(timezone.utc)
    found: list[tuple[float, datetime]] = []
    for name, window in (payload.get("windows") or {}).items():
        if not isinstance(window, dict) or not window.get("resetsAt"):
            continue
        # A window that counts one other model family says nothing about this one.
        if any(family in name and family not in model for family in _FAMILIES):
            continue
        resets = datetime.fromtimestamp(float(window["resetsAt"]), timezone.utc)
        used = 1.0 if window.get("status") == "rejected" else float(window.get("utilization") or 0)
        if resets > now and used >= NEARLY_SPENT:
            found.append((used, resets))
    return max(found, key=lambda item: item[1]) if found else None


async def admit(context: Any) -> str | None:
    """The tier this attempt runs on; None when it now waits for quota or for the owner's choice."""
    from app.services.harness import harness_order
    from app.services.tasks.service import task_service

    tier = await run_tier(context.task_id, context.execution_config)
    first = harness_order()[0]
    if tier != "large" or not first.subscription_enabled():
        return tier
    model = (await choose(tier, context.execution_config, first.id)).model
    if model == first.default_model():
        return tier
    detail = await task_service.get_task(context.task_id)
    marker = f"The subscription for {model} is"
    asked = next((item for item in reversed(detail.questions if detail else [])
                  if item.asking_run_id == context.execution_run_id and item.question.startswith(marker)), None)
    if asked is not None and "normal" in (asked.answer or "").casefold():
        return "normal"
    if (spent := await nearly_spent(first.id, model)) is None:
        return tier
    used, resets = spent
    fence = dict(attempt_id=context.attempt_id, execution_run_id=context.execution_run_id,
                 claim_token=context.claim_token)
    local = resets.astimezone()
    if asked is None and (resets - datetime.now(timezone.utc)).total_seconds() > SHORT_WAIT_SECONDS:
        await task_service.ask_question(context.task_id, questions=[{
            "question": f"{marker} {used:.0%} used until {local:%a %H:%M}. Wait for it, or use the normal model now?",
            "options": [{"label": WAIT_LABEL, "description": f"Continues {local:%A at %H:%M}."},
                        {"label": NORMAL_LABEL, "description": "Starts now; a lighter model does this run."}]}],
            idempotency_key=f"model-quota:{context.execution_run_id}", **fence)
        return None
    await task_service.wait_until(
        context.task_id, resume_at=resets,
        reason=f"Waiting for {model}: {used:.0%} of the subscription used until {local:%a %H:%M}",
        idempotency_key=f"model-quota:{context.execution_run_id}:{resets.timestamp():.0f}", **fence)
    return None
