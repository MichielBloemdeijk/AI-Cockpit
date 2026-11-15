"""Functions with an external effect (`effect: external`: send mail, create an event) run only as the owner allows.

Per function the owner chooses allow, ask first (the default) or disabled. When
Jarvis calls an ask-first function, the first call returns a confirmation for
that exact input; Jarvis asks the owner, and only a second call with that
confirmation runs it. Schedules and record events never wait for an answer, so
they run such a function only when it is allowed. The app's own UI runs it,
since the owner is the one pressing its button.
"""
from __future__ import annotations

from hashlib import sha256
import json
import secrets
import time
from typing import Any

from sqlalchemy import select

from app.app_platform.lifecycle import ActiveApp
from app.app_platform.store import AppPermission, apps_session

MODES = ("allow", "ask_first", "disabled")
CONFIRMATION_SECONDS = 600
_pending: dict[str, tuple[str, float]] = {}


def is_external(app: ActiveApp, function: str) -> bool:
    return ((app.manifest.get("functions") or {}).get(function) or {}).get("effect") == "external"


async def mode(slug: str, function: str) -> str:
    async with apps_session() as session:
        row = await session.get(AppPermission, (slug, function))
    return row.mode if row else "ask_first"


async def modes(slug: str) -> dict[str, str]:
    async with apps_session() as session:
        rows = (await session.execute(select(AppPermission).where(AppPermission.app_slug == slug))).scalars()
        return {row.function: row.mode for row in rows}


async def set_mode(app: ActiveApp, function: str, value: str) -> None:
    if value not in MODES:
        raise ValueError("Permission is allow, ask_first or disabled")
    if not is_external(app, function):
        raise ValueError(f"{function} has no external effect, so it needs no permission")
    async with apps_session() as session:
        row = await session.get(AppPermission, (app.slug, function))
        if row is None:
            session.add(AppPermission(app_slug=app.slug, function=function, mode=value))
        else:
            row.mode = value


def _digest(slug: str, function: str, input: Any) -> str:
    return sha256(json.dumps([slug, function, input], sort_keys=True, default=str).encode()).hexdigest()


async def jarvis_call(app: ActiveApp, function: str, input: Any, confirmation: str | None) -> dict[str, Any] | None:
    """None when Jarvis may run it now; otherwise what to tell Jarvis instead of running it."""
    if not is_external(app, function):
        return None
    from app.config import settings
    if settings.jarvis_instance == "test":
        return {"ran": False, "error": f"{function} changes something outside Cockpit; a test instance never runs it"}
    current = await mode(app.slug, function)
    if current == "disabled":
        return {"ran": False, "error": f"The owner disabled {function} of {app.title} for Jarvis"}
    if current == "allow":
        return None
    digest = _digest(app.slug, function, input)
    now = time.monotonic()
    for token, (pending, expires) in list(_pending.items()):
        if expires < now:
            _pending.pop(token)
    if confirmation and _pending.get(confirmation, ("", 0))[0] == digest:
        _pending.pop(confirmation)  # once
        return None
    token = secrets.token_urlsafe(12)
    _pending[token] = (digest, now + CONFIRMATION_SECONDS)
    description = ((app.manifest.get("functions") or {}).get(function) or {}).get("description") or function
    return {"ran": False, "needs_confirmation": True, "confirmation": token,
            "action": {"app": app.title, "function": function, "does": description, "input": input},
            "next": ("This changes something outside Cockpit. Say in one sentence what it will do and ask the user. "
                     "Only after a clear yes, call call_app_function again with the same input and this confirmation.")}


async def background_allowed(app: ActiveApp, function: str) -> bool:
    """A schedule or event can't wait for an answer: it runs an external function only when allowed."""
    from app.config import settings
    if is_external(app, function) and settings.jarvis_instance == "test":
        return False
    return not is_external(app, function) or await mode(app.slug, function) == "allow"
