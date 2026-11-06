"""Bring a Cockpit page to the front of the phone that is talking to Jarvis.

The Live router asks for it with show_on_phone or open_app. The backend only chooses
the page and targets the session's controller device. The phone opens its own Cockpit
view on that path, or posts the result notification, and reports which it did; only
that report lets Jarvis say what happened.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from time import monotonic

from sqlalchemy import select

from app.db.session import read_session_scope, session_scope
from app.db.tables import JarvisLiveEvent, LiveSession, Task, TaskResult
from app.services.results.records import present

OPEN_REQUEST_TTL = timedelta(seconds=30)
# The phone waits three seconds for its page before falling back to a notification.
CONFIRM_SECONDS = 6.
CONFIRM_POLL_SECONDS = .1
NOT_CONFIRMED = "The phone did not confirm that it received this, so nothing was shown."
log = logging.getLogger(__name__)
_opening: set[asyncio.Task] = set()


async def show(*, session_id: str, generation: int, request_identity: str, task_id: str, title: str,
               delivery: str = "open") -> dict:
    async with session_scope() as session:
        result = (await session.execute(select(TaskResult).where(TaskResult.task_id == task_id)
            .order_by(TaskResult.updated_at.desc(), TaskResult.id.desc()).limit(1))).scalar_one_or_none()
    path = present(result)["url"] if result else f"/tasks/{task_id}"
    opened = await open_path(session_id=session_id, generation=generation, request_identity=request_identity,
                             path=path, title=title, delivery=delivery)
    return {"shown": "result" if result else "task", **opened}


async def open_path(*, session_id: str, generation: int, request_identity: str, path: str, title: str,
                    delivery: str = "open") -> dict:
    """Ask the session's controller phone to open a Cockpit path (a result, task or app), or send its link."""
    if delivery not in {"open", "link"}:
        raise ValueError("Delivery must be open or link")
    async with session_scope() as session:
        live = await session.get(LiveSession, session_id)
        if (live is None or live.generation != generation or live.controller_id is None
                or live.lifecycle_state not in {"connecting", "ready"}):
            raise ValueError("Showing something on the phone requires the active phone session")
        key = f"display.open_requested:{session_id}:{request_identity}"
        # A replayed tool call must not switch the phone a second time.
        event_id = (await session.execute(select(JarvisLiveEvent.id)
            .where(JarvisLiveEvent.idempotency_key == key))).scalar_one_or_none()
        if event_id is None:
            event = JarvisLiveEvent(
                event_type="display.open_requested", source_domain="live",
                source_id=session_id, target_device_id=live.controller_id,
                payload_json={"path": path, "title": title, "session_id": session_id, "generation": generation,
                              "delivery": delivery,
                              "expires_at": (datetime.now(timezone.utc) + OPEN_REQUEST_TTL).isoformat()},
                idempotency_key=key,
            )
            session.add(event)
            await session.flush()
            event_id = event.id
    status = await _confirmed(event_id)
    if status is None:
        raise ValueError(NOT_CONFIRMED)
    if status == "opened":
        return {"title": title, "delivered_as": "screen"}
    outcome = {"title": title, "delivered_as": "notification"}
    if delivery == "open":
        outcome["speak"] = "It could not open on screen, so a notification with the link went to the phone."
    return outcome


def open_finished_pages(*, session_id: str, generation: int, conversation_id: str, facts: tuple[dict, ...]) -> None:
    """A page the owner asked for in this conversation opens when its task reports back."""
    for fact in facts:
        if fact.get("commentary") and fact.get("event_type") == "task.completed":
            job = asyncio.create_task(_open_finished_page(session_id, generation, conversation_id, fact))
            _opening.add(job)
            job.add_done_callback(_opening.discard)


async def _open_finished_page(session_id: str, generation: int, conversation_id: str, fact: dict) -> None:
    task_id = str(fact["task_id"])
    async with session_scope() as session:
        task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()
        result = (await session.execute(select(TaskResult).where(TaskResult.task_id == task_id, TaskResult.app_slug == "pages")
            .order_by(TaskResult.updated_at.desc()).limit(1))).scalar_one_or_none()
    if task is None or result is None or task.origin_conversation_id != conversation_id:
        return
    try:
        await show(session_id=session_id, generation=generation, task_id=task_id, title=result.title,
                   request_identity=f"finished:{fact.get('source_task_event_id')}")
    except ValueError as exc:
        log.info("Finished page was not shown: %s", exc)  # Its notification still carries the link.


async def _confirmed(event_id: str) -> str | None:
    deadline = monotonic() + CONFIRM_SECONDS
    while True:
        async with read_session_scope() as session:
            payload = (await session.execute(select(JarvisLiveEvent.payload_json)
                .where(JarvisLiveEvent.idempotency_key == f"display.status:{event_id}"))).scalar_one_or_none()
        if payload is not None:
            return str(payload["status"])
        if monotonic() >= deadline:
            return None
        await asyncio.sleep(CONFIRM_POLL_SECONDS)


async def record_status(*, device_id: str, event_id: str, status: str) -> None:
    """The phone's report of a display request sent to it; the first report stands."""
    key = f"display.status:{event_id}"
    async with session_scope() as session:
        if (await session.execute(select(JarvisLiveEvent.id).where(JarvisLiveEvent.id == event_id,
                JarvisLiveEvent.event_type == "display.open_requested",
                JarvisLiveEvent.target_device_id == device_id))).scalar_one_or_none() is None:
            raise LookupError(event_id)
        if (await session.execute(select(JarvisLiveEvent.id)
                .where(JarvisLiveEvent.idempotency_key == key))).scalar_one_or_none() is None:
            session.add(JarvisLiveEvent(event_type="display.status", source_domain="live", source_id=event_id,
                target_device_id=device_id, payload_json={"status": status}, idempotency_key=key))
