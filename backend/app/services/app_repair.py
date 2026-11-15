"""Repairs the app runtime starts on its own when an app reports new errors.

A repair is an ordinary `build_app@1` task, so it is fenced, recoverable and
notifies on completion like any build; nothing announces its start.

Errors are classified first (`app_platform.errors.classify`): a setup error
(an API not enabled, an account not connected) is the owner's to fix, so no
repair starts; it becomes an `app_setup` incident that Jarvis brings up when
the owner next uses the app, or at once when the app runs in the background.
Code errors become an `app_error` incident linked to the repair, which the
healer follows up (docs/jarvis-tasks/17-self-debugging.md, workstream D).
"""
from __future__ import annotations

from hashlib import sha256
from typing import Any

from app import app_platform
from app.services import incidents
from app.services.tasks.service import task_service

BUILD_WORKFLOW = "build_app@1"


def _background(errors: list[dict[str, Any]]) -> bool:
    """Errors from a schedule or event: nobody was there to see them."""
    return any("(schedule)" in error["message"] or "(event)" in error["message"] for error in errors)


async def start_app_repair(app: app_platform.ActiveApp, errors: list[dict[str, Any]]) -> str | None:
    from app.app_platform.errors import classify, setup_fix

    setup = [error for error in errors if classify(error["message"]) == "setup"]
    code = [error for error in errors if error not in setup]
    for error in setup:
        fix = setup_fix(error["message"])
        background = _background([error])
        await incidents.record("app_setup", app.slug, f"{app.title} needs a setting changed: "
                               f"{error['message'].split(' | fix: ')[0][:300]}", key=error["message"][:300],
                               severity="medium", owner_facing=background, evidence={
                                   "app": app.slug, "version": app.version, "error": error, "fix": fix,
                                   "background": background,
                                   "mention": f"{app.title} needs you to change a setting: {fix}"})
    if not code:
        return None
    fingerprint = sha256("\n".join(sorted(error["message"] for error in code)).encode()).hexdigest()[:16]
    try:
        snapshot = await task_service.dispatch(
            goal=app_platform.repair_goal(app, code, "it reported these errors while in use"),
            origin_surface="app_platform", execution_kind="workflow",
            execution_config={"definition": BUILD_WORKFLOW},
            idempotency_key=f"app-repair:{app.slug}:{app.version}:{fingerprint}")
    except ValueError:
        return None  # the builder is not enabled; the next repair check tries again a day later
    incident = await incidents.record("app_error", app.slug, f"{app.title} reported errors: "
                                      + "; ".join(error["message"][:150] for error in code[:3]),
                                      key=f"{app.version}:{fingerprint}", severity="medium", evidence={
                                          "app": app.slug, "version": app.version, "errors": code[:10],
                                          "background": _background(code)})
    if incident is not None:
        await incidents.link_fix(incident, snapshot.task.id)
    return snapshot.task.id


async def setup_needs(slug: str) -> list[dict[str, Any]]:
    """What the owner must do for an app before it fully works; said when they use the app."""
    from sqlalchemy import select

    from app.db.session import session_scope
    from app.db.tables import Incident

    async with session_scope() as session:
        rows = (await session.execute(select(Incident).where(
            Incident.component == slug, Incident.status.in_(("open", "unfixed")),
            Incident.kind.in_(("app_setup", "app_error"))))).scalars().all()
        needs = [{"problem": row.summary, "what_to_do": (row.evidence_json or {}).get("fix")
                  or "It couldn't be repaired automatically; look at it with the owner."}
                 for row in rows if row.kind == "app_setup" or row.status == "unfixed"]
        for row in rows:
            if row.kind == "app_setup" or row.status == "unfixed":
                row.mentioned_at = row.mentioned_at or incidents.utc_now()
    return needs
