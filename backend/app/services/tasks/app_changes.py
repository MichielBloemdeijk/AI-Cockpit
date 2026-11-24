"""A task worker gets an installed app fixed or extended and carries on (docs/jarvis-tasks/19-workers-that-keep-going.md, C).

`app_change` starts a build_app change of one app for the calling task, or joins the repair the healer is
already running for it, and parks the task like a deploy does. When the change ends, the waker resumes the
task; calling app_change again with the same arguments then returns the change's outcome.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import or_, select

from app.db.session import session_scope
from app.db.tables import Task
from app.services.tasks import lifecycle
from app.services.tasks.service import task_service
from app.services.tasks.vocabulary import TERMINAL_TASK_STATUSES, TaskStatus
from app.timestamps import utc_now

BUILD_WORKFLOW = "build_app@1"
# Woken as soon as the change ends; this only bounds a lost wake-up.
CHANGE_WAIT = timedelta(minutes=45)
REASON = "Waiting for an app change"
REVIEW_REASON = "Waiting for an independent check"


def wait_reason(child_id: str, *, review: bool = False) -> str:
    return f"{REVIEW_REASON if review else REASON} ({child_id[:12]})"


async def _task(task_id: str) -> Task | None:
    async with session_scope() as session:
        return (await session.execute(select(Task).where(Task.id == task_id))).scalar_one_or_none()


async def _by_key(key: str) -> Task | None:
    async with session_scope() as session:
        return (await session.execute(select(Task).where(Task.idempotency_key == key))).scalar_one_or_none()


async def _running_repair(slug: str) -> Task | None:
    """The healer's repair of this app, when one is still running."""
    from app.app_platform.store import AppRepair, apps_session
    async with apps_session() as session:
        repair = await session.get(AppRepair, slug)
    child = await _task(repair.task_id) if repair is not None and repair.task_id else None
    return child if child is not None and child.status not in TERMINAL_TASK_STATUSES else None


async def request_change(task_id: str, app_ref: str, request: str, *, fence: dict[str, Any]) -> dict[str, Any]:
    from app import app_platform

    try:
        app = await app_platform.find_app(app_ref)
    except app_platform.AppNotFound:
        return {"found": False, "apps": [item.slug for item in await app_platform.list_apps()],
                "next": "app_change changes an installed app; a new app is the owner's decision."}
    key = f"app-change:{task_id}:{app.slug}"
    child = await _by_key(key)
    if child is None and (joined := await _running_repair(app.slug)) is not None:
        child = joined
    if child is None:
        current = f"the installed app {app.title} (slug {app.slug}, version {app.version})"
        snapshot = await task_service.dispatch(
            goal=(f"Change {current}: {' '.join(request.split())} (Task {task_id[:8]} asked for this and waits "
                  "for it, then continues; keep everything else the app does working.)"),
            title=f"{app.title}: {' '.join(request.split())}"[:120], origin_surface="task",
            execution_kind="workflow", execution_config={"definition": BUILD_WORKFLOW},
            presentation_policy="silent", idempotency_key=key)
        child = snapshot.task
    if child.status in TERMINAL_TASK_STATUSES:
        latest = await app_platform.find_app(app.slug)
        return {"status": child.status, "task_id": child.id, "summary": child.terminal_summary or "",
                "app": latest.slug, "version": latest.version, "functions": latest.summary()["functions"],
                "next": ("Continue the task with the changed app." if child.status == TaskStatus.completed else
                         "The change didn't succeed: continue another way, or say in your result what is missing.")}
    await task_service.publish_progress(task_id, summary=f"Getting {app.title} changed ({child.id[:8]}).",
                                        idempotency_key=f"app-change-progress:{child.id}", **fence)
    await task_service.wait_until(task_id, resume_at=utc_now() + CHANGE_WAIT, reason=wait_reason(child.id),
                                  idempotency_key=f"app-change-wait:{child.id}:{utc_now().isoformat()}", **fence)
    return {"status": "changing", "task_id": child.id, "next": (
        "Stop tools. The task resumes when the change is done; then call app_change again with the same "
        "arguments to get its outcome.")}


async def wake_app_change_waiters() -> int:
    """Resume tasks whose app change or review has ended."""
    woken = 0
    async with session_scope() as session:
        waiting = list((await session.execute(select(Task.id, Task.wait_reason).where(
            Task.status == TaskStatus.waiting_until, or_(Task.wait_reason.like(f"{REASON} (%"), Task.wait_reason.like(f"{REVIEW_REASON} (%"))))).all())
        now = utc_now()
        for task_id, reason in waiting:
            prefix = reason.rpartition("(")[2][:-1]
            child = (await session.execute(select(Task.status).where(Task.id.like(f"{prefix}%")))).scalar_one_or_none()
            if child is None or child not in TERMINAL_TASK_STATUSES:
                continue
            task = await lifecycle.lock_task(session, task_id)
            if task.status == TaskStatus.waiting_until and task.wait_reason == reason:
                task.resume_at = now
                woken += 1
    return woken
