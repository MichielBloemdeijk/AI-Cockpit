"""What Jarvis writes while nothing happens, and what it says when a worker keeps dying (plan 21, stage 3)."""
from __future__ import annotations

import pytest
from sqlalchemy import event, select, text

from app.config import settings
from app.db import session as db_session
from app.db.session import session_scope
from app.db.tables import Incident, NotificationOutbox, TaskPresentation
from app.services.orchestration.service import task_orchestration_service
from app.services.orchestration.visibility import visible_attention
from app.services.runtime_health import runtime_health_service
from app.services.tasks.service import task_service
from app.services.tasks.worker import TaskWorker
from app.services.tasks.worker_coordinator import plain_cause, worker_coordinator
from app.services.updates import notifications
from app.services.updates.presentations import task_presentation_service


@pytest.fixture
def writes():
    """Write statements sent to the database."""
    seen: list[str] = []
    engine = db_session._engine.sync_engine

    def before(_conn, _cursor, statement, *_):
        if statement.lstrip()[:6].upper() in {"INSERT", "UPDATE", "DELETE"}:
            seen.append(" ".join(statement.split())[:80])

    event.listen(engine, "before_cursor_execute", before)
    yield seen
    event.remove(engine, "before_cursor_execute", before)


@pytest.mark.asyncio
async def test_tests_never_flush_to_disk() -> None:
    async with session_scope() as db:
        assert (await db.execute(text("PRAGMA synchronous"))).scalar_one() == 0
    assert type(settings).model_fields["sqlite_synchronous"].default == "FULL"  # the owner's data is flushed


@pytest.mark.asyncio
async def test_an_idle_jarvis_takes_no_write_lock(writes) -> None:
    worker = await worker_coordinator.activate(process_identity="idle", worker_id="idle")
    generation = await worker_coordinator.acquire_supervisor("owner")
    await worker_coordinator.assign_next(worker.worker_id, owner_identity="owner", generation=generation)
    await task_orchestration_service.intake()
    await notifications.route_pending_task_notifications(voice_connected=False)
    task_worker = TaskWorker(externally_supervised=True)
    task_worker.worker_id = worker.worker_id
    await task_worker.run_once()
    await runtime_health_service.healthy("loop", force=True)
    writes.clear()
    for _ in range(5):
        assert (await worker_coordinator.assign_next(
            worker.worker_id, owner_identity="owner", generation=generation)).task is None
        await task_orchestration_service.intake()
        await notifications.route_pending_task_notifications(voice_connected=False)
        await runtime_health_service.healthy("loop")
        await task_worker.run_once()
    # Asking for an assignment still checks with a write that matches nothing; everything else is quiet.
    assert [w for w in writes if "state = ?" not in w and "worker_instances SET heartbeat_at" not in w] == []
    assert len(writes) <= 5


@pytest.mark.asyncio
async def test_a_queued_task_is_still_handed_out_at_once() -> None:
    worker = await worker_coordinator.activate(process_identity="ready", worker_id="ready")
    generation = await worker_coordinator.acquire_supervisor("owner")
    await worker_coordinator.assign_next(worker.worker_id, owner_identity="owner", generation=generation)
    created = await task_service.dispatch(goal="Go", origin_surface="test", idempotency_key="go-now")
    claim = await worker_coordinator.assign_next(worker.worker_id, owner_identity="owner", generation=generation)
    assert claim.task is not None and claim.task.task_id == created.task.id


@pytest.mark.asyncio
async def test_a_held_notification_is_not_rewritten(monkeypatch, writes) -> None:
    monkeypatch.setattr(settings, "task_orchestration_enabled", True)
    await task_service.dispatch(goal="Fails", origin_surface="test", idempotency_key="held")

    class Broken:
        async def execute(self, context, sink, *, cancellation_requested):
            raise RuntimeError("It broke")

    failing = TaskWorker(runtime=Broken())
    assert await failing.activate()
    assert (await failing.run_once()).status == "failed"
    await task_orchestration_service.intake()
    async with session_scope() as db:
        assert (await db.execute(select(NotificationOutbox.status))).scalars().all() == ["queued"]
    writes.clear()
    for _ in range(3):
        assert await notifications.route_pending_task_notifications(voice_connected=False) == 0
    assert not [w for w in writes if "next_attempt_at" in w and "status=?" not in w]


async def _die(task_id: str, name: str, cause: str | None) -> None:
    worker = await worker_coordinator.activate(process_identity=name, worker_id=name)
    assert (await worker_coordinator.claim_next(worker.worker_id)).task.task_id == task_id
    await worker_coordinator.worker_exited(worker.worker_id, process_identity=name, exit_code=1, cause=cause)


@pytest.mark.asyncio
async def test_after_one_retry_the_owner_hears_that_a_worker_keeps_dying(monkeypatch) -> None:
    monkeypatch.setattr(settings, "task_orchestration_enabled", True)
    created = await task_service.dispatch(goal="Build the tracker", origin_surface="test", idempotency_key="dies")
    await _die(created.task.id, "first", "the supervisor stopped (OperationalError: database is locked)")
    await task_orchestration_service.intake()
    async with session_scope() as db:  # the background's retry comes first: nothing is said yet
        assert (await db.execute(select(TaskPresentation.id).where(visible_attention()))).scalars().all() == []

    await task_service.retry(created.task.id, idempotency_key="again")
    await _die(created.task.id, "second", "the supervisor stopped (OperationalError: database is locked)")
    await task_orchestration_service.intake()
    async with session_scope() as db:
        shown = (await db.execute(select(TaskPresentation).where(visible_attention()))).scalars().all()
        outbox = (await db.execute(select(NotificationOutbox))).scalars().all()
        died = (await db.execute(select(Incident).where(Incident.kind == "worker_died"))).scalars().one()
    assert len(shown) == 1 and shown[0].candidate_type == "terminal_result"
    assert [row.event_kind for row in outbox] == ["task.interrupted"]
    assert died.count == 2
    task = (await task_service.get_task(created.task.id)).task
    assert "stopped twice" in task.terminal_summary and "database was too busy" in task.terminal_summary
    assert await notifications.route_pending_task_notifications(voice_connected=False) == 1


@pytest.mark.asyncio
async def test_a_restart_of_jarvis_is_not_a_death(monkeypatch) -> None:
    monkeypatch.setattr(settings, "task_orchestration_enabled", False)
    created = await task_service.dispatch(goal="Interrupted", origin_surface="test", idempotency_key="restart")
    await _die(created.task.id, "deploy", "shutdown")
    await task_presentation_service.sync_candidates()
    async with session_scope() as db:
        assert (await db.execute(select(TaskPresentation.id))).scalars().all() == []


def test_causes_are_plain() -> None:
    assert plain_cause("ValueError: Supervisor assignment authority is stale") == "Jarvis's database was too busy"
    assert plain_cause(None) == "the worker process ended on its own"
    assert "locked" not in plain_cause("OperationalError: database is locked")
