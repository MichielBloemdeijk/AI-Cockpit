"""Installed apps as task worker tools (docs/jarvis-tasks/18-worker-access.md, workstream 4).

The task MCP server calls these with an owner session it signs from the home's
secret, after it has applied the app's permission mode: an ask-first function
reaches here only once the owner approved that exact call in a task question.
Functions run in this process, where the function host lives, like Jarvis's
own call_app_function.
"""
from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from app.config import settings
from app.services.auth import require_auth

router = APIRouter(prefix="/api/worker-apps", tags=["worker-apps"], dependencies=[Depends(require_auth)])


class WorkerCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    app: str
    function: str
    input: Any = None
    task_id: str = Field(min_length=1, max_length=64)


async def describe(app) -> dict[str, Any]:
    from app.app_platform.effects import is_external, modes
    chosen = await modes(app.slug)
    functions = {}
    for name, spec in sorted((app.manifest.get("functions") or {}).items()):
        external = is_external(app, name)
        functions[name] = {"does": spec.get("description") or "", "input": spec.get("input"),
                           "changes_something_outside": external,
                           **({"permission": chosen.get(name, "ask_first")} if external else {})}
    return {"app": app.slug, "title": app.title, "version": app.version,
            "about": app.manifest.get("description") or "", "functions": functions}


@router.get("")
async def worker_apps() -> dict[str, Any]:
    from app import app_platform
    return {"apps": [await describe(app) for app in await app_platform.list_apps()]}


@router.post("/call")
async def worker_call(request: WorkerCall) -> dict[str, Any]:
    from app import app_platform
    from app.app_platform.effects import is_external
    from app.app_platform.errors import classify, setup_fix

    try:
        app = await app_platform.find_app(request.app)
    except app_platform.AppNotFound:
        return {"found": False, "apps": [item.slug for item in await app_platform.list_apps()]}
    if is_external(app, request.function) and settings.jarvis_instance == "test":
        return {"found": True, "ran": False,
                "error": f"{request.function} changes something outside Cockpit; a test instance never runs it"}
    started = time.monotonic()
    try:
        result = await app_platform.run_function(app.slug, request.function, request.input, trigger="worker")
    except app_platform.FunctionError as exc:
        message = str(exc)
        if classify(message) == "setup":
            return {"found": True, "ran": False, "needs_you": {"problem": message, "what_to_do": setup_fix(message)},
                    "next": "Only the owner can fix this; say what they need to do in your result."}
        return {"found": True, "ran": False, "error": message, "functions": app.summary()["functions"]}
    return {"found": True, "ran": True, "app": app.slug, "version": app.version,
            "seconds": round(time.monotonic() - started, 2), **result.view()}
