"""A worker gets an installed app changed and carries on (plan 19, workstream C)."""
from __future__ import annotations

import argparse
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from app import app_platform
from app.app_platform.store import AppRepair, apps_session
from app.db.session import session_scope
from app.db.tables import Task
from app.jarvis_tasks import task_mcp
from app.services.tasks.app_changes import wake_app_change_waiters
from app.timestamps import utc_now
from tests.test_app_functions import clippings
from tests.test_core_changes import claimed
from tests.test_self_healing import builders  # noqa: F401 (fixture)


@pytest_asyncio.fixture(autouse=True)
async def clippings_installed():
    for slug in ("pages", "recipes"):
        await app_platform.uninstall(slug)
    await app_platform.install_package(clippings())


async def _task(task_id: str) -> Task:
    async with session_scope() as session:
        return (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()


async def _set(task_id: str, **values) -> None:
    async with session_scope() as session:
        task = (await session.execute(select(Task).where(Task.id == task_id))).scalar_one()
        for key, value in values.items():
            setattr(task, key, value)


def _args(claim) -> argparse.Namespace:
    return argparse.Namespace(task_id=claim.task_id, attempt_id=claim.attempt_id, run_id=claim.execution_run_id,
                              claim_token=claim.claim_token, workspace=Path(claim.workspace_path))


CHANGE = {"app": "clippings", "request": "Add a function that reads one whole clipping by id."}


@pytest.mark.asyncio
async def test_a_worker_gets_an_app_changed_waits_and_gets_the_outcome(builders) -> None:
    claim = await claimed("app-change")
    started = await task_mcp._call("app_change", dict(CHANGE), _args(claim))
    assert started["status"] == "changing" and "Stop tools" in started["next"]
    child = await _task(started["task_id"])
    assert child.origin_surface == "task" and child.presentation_policy == "silent"
    assert "slug clippings" in child.goal and claim.task_id[:8] in child.goal
    parent = await _task(claim.task_id)
    assert parent.status == "waiting_until" and parent.wait_reason.startswith("Waiting for an app change")

    # Nothing wakes while the change runs; its end does.
    assert await wake_app_change_waiters() == 0
    await _set(child.id, status="completed", terminal_summary="Clippings: read one clipping")
    assert await wake_app_change_waiters() == 1
    assert (await _task(claim.task_id)).resume_at is not None

    # The resumed worker asks again with the same arguments and gets the outcome, not a second change.
    await _set(claim.task_id, status="running")
    outcome = await task_mcp._call("app_change", dict(CHANGE), _args(claim))
    assert outcome["status"] == "completed" and outcome["task_id"] == child.id
    assert outcome["summary"] == "Clippings: read one clipping" and "functions" in outcome


@pytest.mark.asyncio
async def test_a_worker_joins_the_repair_already_running_for_that_app(builders) -> None:
    repair = await claimed("healer-repair-of-clippings")
    async with apps_session() as session:
        session.add(AppRepair(app_slug="clippings", task_id=repair.task_id, started_at=utc_now()))
    claim = await claimed("joins-repair")
    started = await task_mcp._call("app_change", dict(CHANGE), _args(claim))
    assert started["status"] == "changing" and started["task_id"] == repair.task_id


@pytest.mark.asyncio
async def test_app_change_never_creates_an_app(builders) -> None:
    claim = await claimed("no-new-app")
    missing = await task_mcp._call("app_change", {"app": "budget", "request": "Track my spending"}, _args(claim))
    assert missing["found"] is False and "owner's decision" in missing["next"]
    with pytest.raises(ValueError):
        await task_mcp._call("app_change", {"app": "clippings"}, _args(claim))
