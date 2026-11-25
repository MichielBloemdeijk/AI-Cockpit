"""What a request may choose for its run: a model tier and tool groups, never a permission or a model by name."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from app.services.tasks.model_tiers import SMALL_NO_WORKFLOWS, TIERS
from app.services.tasks.worker_tool_policy import NATIVE_GROUPS

TIER_SCHEMA = {"type": "string", "enum": list(TIERS), "description": (
    "How strong a model does the work; omit unless the user asks or the work calls for it. small (Haiku): a lookup "
    "or simple edit, no workflows. normal (Sonnet): everyday work, the default. large (Opus): hard or long work; "
    "builds from a document, reviews and core changes use it by themselves. 'Use Opus' means large.")}


class ExecutionPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    tier: Literal["small", "normal", "large"] | None = None
    tools: dict | None = None


def preferences_schema() -> dict:
    return {"type": "object", "properties": {
        "tier": TIER_SCHEMA,
        "tools": {"type": "object", "properties": {
            "add": {"type": "array", "items": {"type": "string", "enum": sorted(NATIVE_GROUPS)}},
            "remove": {"type": "array", "items": {"type": "string", "enum": sorted(NATIVE_GROUPS)}}},
            "additionalProperties": False}}, "additionalProperties": False}


def normalize_preferences(config: dict | None, *, inherited: dict | None = None, workflow: bool = False) -> dict[str, Any]:
    """The preferences of a new run: what is asked now, over what the previous run had."""
    from app.services.tasks.worker_tool_policy import normalize_overrides
    request = ExecutionPreferences.model_validate(config or {}).model_dump(exclude_none=True)
    result = {key: value for key, value in (inherited or {}).items() if key in {"tier", "tools"}} | request
    if workflow and result.get("tier") == "small":
        raise ValueError(SMALL_NO_WORKFLOWS)
    if "tools" in result:
        result["tools"] = normalize_overrides(result["tools"])
    return result
