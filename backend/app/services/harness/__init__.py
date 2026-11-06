"""The configured agent harnesses, in the owner's preference order."""
from __future__ import annotations

from app.config import settings
from app.services.harness.types import Harness


def all_harnesses() -> dict[str, Harness]:
    from app.services.harness.claude import claude_harness
    from app.services.harness.codex import codex_harness
    return {codex_harness.id: codex_harness, claude_harness.id: claude_harness}


def harness(identifier: str) -> Harness:
    return all_harnesses()[identifier]


def harness_order() -> list[Harness]:
    configured = [value.strip() for value in settings.task_harness_order.split(",") if value.strip()]
    known = all_harnesses()
    if not configured or len(configured) != len(set(configured)) or not set(configured) <= set(known):
        raise ValueError("TASK_HARNESS_ORDER must list known harnesses without repeats")
    return [known[value] for value in configured]


def harness_for_model(model: str) -> Harness:
    return next(item for item in all_harnesses().values() if item.owns_model(model))


def route_harnesses(config: dict) -> list[Harness]:
    """An explicit model override stays on its harness; defaults follow the order."""
    model = config.get("model")
    if model and config.get("override_reason") and model not in {
            item.default_model() for item in all_harnesses().values()}:
        return [harness_for_model(model)]
    return harness_order()


def execution_model(config: dict, selected: Harness) -> str:
    """A pinned model runs on its own harness; another route uses that route's default."""
    model = config.get("model")
    return model if model and selected.owns_model(model) else selected.default_model()
