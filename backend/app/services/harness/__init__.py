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
