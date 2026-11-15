"""Live checks for debugging workers (docs/jarvis-tasks/17-self-debugging.md, workstream C).

The task MCP server calls these on the running Jarvis or on a task's test
instance, with an owner session it signs from the home's secret. They run an
installed app's function the way Jarvis does, and send Jarvis a test turn.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.config import settings
from app.services.auth import require_auth

router = APIRouter(prefix="/api/debug", tags=["debug"], dependencies=[Depends(require_auth)])


class AppCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app: str
    function: str
    input: Any = None
    task_id: str = Field(min_length=1, max_length=64)


class TestTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=4000)
    task_id: str = Field(min_length=1, max_length=64)
    idempotency_key: str = Field(min_length=1, max_length=120)


@router.get("/instance")
async def instance() -> dict[str, Any]:
    return {"instance": settings.jarvis_instance}


@router.post("/app-call")
async def app_call(request: AppCall) -> dict[str, Any]:
    """Run an installed app's function as Jarvis's call_app_function does; external effects never run."""
    import time

    from app import app_platform
    from app.app_platform.effects import is_external

    try:
        app = await app_platform.find_app(request.app)
    except app_platform.AppNotFound:
        return {"found": False, "apps": [item.slug for item in await app_platform.list_apps()]}
    if is_external(app, request.function):
        return {"found": True, "ran": False, "error": (
            f"{request.function} changes something outside Cockpit (effect: external); workers never run it. "
            "Test it with mocked fetch in tests/functions.json instead.")}
    started = time.monotonic()
    try:
        result = await app_platform.run_function(app.slug, request.function, request.input, trigger="worker")
    except app_platform.FunctionError as exc:
        return {"found": True, "ran": False, "error": str(exc), "functions": app.summary()["functions"]}
    return {"found": True, "ran": True, "app": app.slug, "version": app.version,
            "seconds": round(time.monotonic() - started, 2), **result.view()}


@router.post("/test-turn")
async def test_turn(request: TestTurn) -> dict[str, Any]:
    from app.services import test_turns

    try:
        if settings.jarvis_instance == "test":
            return await test_turns.instance_turn(request.text, idempotency_key=request.idempotency_key)
        return await test_turns.isolated_turn(request.text, conversation=f"test:{request.task_id}")
    except Exception as exc:  # noqa: BLE001 - the worker needs the reason, not a 500
        raise HTTPException(502, f"{type(exc).__name__}: {exc}"[:800]) from exc
