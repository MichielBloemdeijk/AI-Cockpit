"""Errors apps report from their UI, deduplicated per app version and message.

They are the evidence a repair starts from: `status` shows them to Jarvis and
`fix_app` passes them to the builder.
"""
from __future__ import annotations

from hashlib import sha256
from typing import Any

from sqlalchemy import delete, select

from app.app_platform.lifecycle import get_active
from app.app_platform.store import AppError, apps_session, utc_now

KEPT_PER_APP = 50


async def record_error(slug: str, message: str, detail: str = "") -> None:
    app = await get_active(slug)
    message, detail = " ".join(message.split())[:1000] or "Unknown error", detail[:4000]
    fingerprint = sha256(f"{app.version}\n{message}".encode()).hexdigest()
    async with apps_session() as session:
        row = (await session.execute(select(AppError).where(AppError.app_slug == slug,
            AppError.fingerprint == fingerprint))).scalar_one_or_none()
        if row is not None:
            row.count += 1
            row.last_seen_at = utc_now()
            row.detail = detail or row.detail
            return
        session.add(AppError(app_slug=slug, version=app.version, fingerprint=fingerprint,
                             message=message, detail=detail))
        await session.flush()
        stale = select(AppError.id).where(AppError.app_slug == slug).order_by(
            AppError.last_seen_at.desc()).offset(KEPT_PER_APP)
        await session.execute(delete(AppError).where(AppError.id.in_(stale)))


async def recent_errors(slug: str, limit: int = 10) -> list[dict[str, Any]]:
    """The installed version's errors. Those of a replaced version describe code that is gone, so a repair or
    status never carries them along; after a rollback the restored version's errors count again."""
    app = await get_active(slug)
    async with apps_session() as session:
        rows = (await session.execute(select(AppError).where(AppError.app_slug == slug, AppError.version == app.version)
            .order_by(AppError.last_seen_at.desc()).limit(limit))).scalars()
        return [{"version": row.version, "message": row.message, "detail": row.detail, "count": row.count,
                 "last_seen_at": row.last_seen_at.isoformat()} for row in rows]


def repair_goal(app, errors: list[dict[str, Any]], problem: str = "") -> str:
    """The builder's goal for fixing an app, from what the owner said and what it reported."""
    current = f"the installed app {app.title} (slug {app.slug}, version {app.version})"
    reported = "; ".join(f"v{error['version']}: {error['message']} (x{error['count']})" for error in errors)
    return (f"Fix {current}. Problem: {problem or 'it reported errors'}."
            + (f" Errors it reported: {reported}" if reported else ""))


# Errors only the owner can fix: a setting, not code. A repair can't help, so none starts for them.
_SETUP_MARKERS = (
    "SetupError:",
    "the owner connects it",            # OAuth: not connected, or Google refused the sign-in
    "accessNotConfigured", "SERVICE_DISABLED", "has not been used in project",  # a Google API not enabled
    "is not set in Settings",
)


def classify(message: str) -> str:
    """setup when only the owner can fix it, else code."""
    return "setup" if any(marker in message for marker in _SETUP_MARKERS) else "code"


def setup_fix(message: str) -> str:
    """The plain fix a setup error names, or a pointer to where it is fixed."""
    if " | fix: " in message:
        return message.split(" | fix: ", 1)[1].strip()
    if "the owner connects it" in message:
        return "Connect the app's Google account again in Settings, App access."
    if any(marker in message for marker in ("accessNotConfigured", "SERVICE_DISABLED", "has not been used in project")):
        link = next((word for word in message.split() if word.startswith("https://console.developers.google.com")
                     or word.startswith("https://console.cloud.google.com")), None)
        return "Enable the Google API in the Google Cloud project" + (f": {link.rstrip('.,;')}" if link else ".")
    return "Change the setting the error names in Settings, App access."
