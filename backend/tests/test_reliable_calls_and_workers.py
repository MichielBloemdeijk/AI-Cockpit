"""Calls that stay up and workers that survive (plan 21, stages 1 and 2)."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import time

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from app.config import settings
from app.db.session import session_scope
from app.db.tables import Incident
from app.services.healer import classify
from app.services.jarvis import notes as assistant_notes
from app.services.jarvis.append_limit import APPEND_TOKEN_LIMIT, estimated_tokens, fit_append, fit_lines
from app.services.jarvis.coordinator import jarvis_coordinator
from app.services.jarvis.openai_live_adapter import OpenAILiveAdapter
from app.services.tasks.pool_supervisor import TaskPoolSupervisor
from app.services.tasks.service import task_service
from app.services.tasks.worker_coordinator import worker_coordinator
from app.services.updates.presentations import task_presentation_service
from tests.test_openai_live_adapter import FakeLiveSocket, wait_for_sideband

TOO_LONG = {"type": "invalid_request_error", "code": "invalid_value", "param": "content",
            "message": "Context append text must not exceed 500 tokens."}


# --- calls -------------------------------------------------------------------

def test_appends_fit_under_the_limit_whatever_they_hold() -> None:
    for text in ("word " * 5000, "1234567890" * 500, "é" * 4000, "C:\\a\\b-" * 900, "een kort bericht"):
        fitted = fit_append(text)
        assert estimated_tokens(fitted) <= APPEND_TOKEN_LIMIT
    assert fit_append("een kort bericht") == "een kort bericht"
    brief = fit_lines([("First:", [f"- item {n} " + "x " * 60 for n in range(50)]), ("Second:", ["- kept"])], 400)
    assert estimated_tokens(brief) <= 400 and "more; look them up" in brief and "- item 0" in brief


@pytest.mark.asyncio
async def test_fifty_long_results_stay_under_the_limit_and_asked_for_ones_come_first(monkeypatch) -> None:
    await jarvis_coordinator.accept_text_turn("Begin", idempotency_key="many-start")
    live = await jarvis_coordinator.get_active_session()
    for number in range(50):
        asked = number == 3
        task = (await task_service.dispatch(
            goal=f"Task number {number} with a rather long description of what it should do", origin_surface="test",
            idempotency_key=f"many-{number}",
            **({"notification_intent": "requested", "notification_reason": "Tell me"} if asked else {}))).task
        await task_service.complete(task.id, summary="A long result. " * 60, idempotency_key=f"many-done-{number}")
    await task_presentation_service.sync_candidates()
    async with session_scope() as db:
        rendered = await assistant_notes.render(db, session_id=live.id)
    assert estimated_tokens(rendered["brief"]) <= APPEND_TOKEN_LIMIT
    assert "Task number 3 " in rendered["brief"] and "more; look them up" in rendered["brief"]
    assert "Task number 40" in rendered["text"]  # the full notes still start a new call


@pytest.mark.asyncio
async def test_a_rejected_update_leaves_the_call_open_and_other_errors_end_it(monkeypatch) -> None:
    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    socket, events = FakeLiveSocket(), []

    async def create(**_):
        return {"session": {"id": "live_reject"}, "transport": {"sdp": "answer"}}

    async def connect(*_, **__):
        return socket

    async def on_event(_session, _generation, event):
        events.append((event.kind, event.payload))

    adapter = OpenAILiveAdapter(session_creator=create, websocket_connector=connect)
    await adapter.connect(session_id="s", generation=1, context={"assistant_notes": {"text": "n", "signature": "1"}},
                          on_event=on_event, sdp_offer="offer")
    await wait_for_sideband(adapter, ("s", 1))
    live = adapter._sessions[("s", 1)]
    await adapter._send_notes_update(live, request_id="r", facts=(), notes={"text": "long " * 3000, "signature": "2"})
    sent = socket.sent[-1]
    assert estimated_tokens(sent["content"]) <= APPEND_TOKEN_LIMIT
    live.pending_commentary["jarvis-live-update:r2:0"] = ("r2", ("p1",), "{}")
    for request in ("r2", "r3"):
        await adapter._handle_event(live, {"type": "error", "error": {**TOO_LONG,
                                                                     "client_event_id": f"jarvis-live-update:{request}:0"}})
    kinds = [kind for kind, _ in events]
    assert "provider_error" not in kinds and not live.closing
    ack = next(payload for kind, payload in events if payload.get("submission_ack") == "rejected")
    assert ack["presentation_ids"] == ["p1"] and ack["request_id"] == "r2"
    async with session_scope() as db:
        rows = (await db.execute(select(Incident).where(Incident.kind == "live_update_rejected"))).scalars().all()
    assert [row.count for row in rows] == [2]  # different ids, one incident
    assert classify("live_update_rejected", 1, rows[0].evidence_json) == "code"

    for error in ({"type": "authentication_error", "code": "invalid_api_key"}, {**TOO_LONG, "client_event_id": "other"}):
        await adapter._handle_event(live, {"type": "error", "error": error})
    assert [kind for kind, _ in events].count("provider_error") == 2
    await adapter.close(session_id="s", generation=1, reason="test", emit_event=False)
    assert live.close_reason == "test"


def test_a_refused_request_and_a_second_worker_death_are_jarvis_own_faults() -> None:
    assert classify("response_lost", 1, {"error_type": "invalid_request_error"}) == "code"
    assert classify("response_lost", 1, {"reason": "socket closed"}) == "transient"
    assert classify("worker_died", 1, {}) == "transient" and classify("worker_died", 2, {}) == "code"


# --- workers -----------------------------------------------------------------

def _hold_write_lock(seconds: float) -> None:
    path = make_url(settings.resolved_database_url).database
    connection = sqlite3.connect(path, timeout=30, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        time.sleep(seconds)
        connection.execute("COMMIT")
    finally:
        connection.close()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="Supervised child containment is currently Windows-only")
async def test_a_busy_database_costs_no_worker(monkeypatch) -> None:
    """The food tracker build died like this: the write lock was held past the supervisor's lease."""
    # The worker child is its own process: without these it would open the owner's database.
    monkeypatch.setenv("DATABASE_URL", settings.database_url)
    monkeypatch.setenv("ALEMBIC_INI_PATH", str(settings.alembic_config_path))
    monkeypatch.setenv("TASK_WORKSPACES_DIR", str(settings.task_workspaces_path))
    monkeypatch.setattr(settings, "supervisor_lease_ttl_seconds", 1.0)
    monkeypatch.setattr(settings, "worker_poll_interval_seconds", 0.1)
    monkeypatch.setattr(settings, "worker_standby_count", 1)
    stop, supervisor = asyncio.Event(), TaskPoolSupervisor()
    running = asyncio.create_task(supervisor.run(stop))
    try:
        async with asyncio.timeout(40):
            while not any([await worker_coordinator.worker_id_for_identity(child) for child in list(supervisor.children)]):
                assert not running.done()
                await asyncio.sleep(0.2)
        before = {child.process.pid for child in supervisor.children.values()}
        await asyncio.to_thread(_hold_write_lock, 5.0)
        await asyncio.sleep(3)
        assert not running.done(), running.exception()
        assert before <= {child.process.pid for child in supervisor.children.values()
                          if child.process.returncode is None}
    finally:
        stop.set()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_newer_owner_still_stops_the_workers(monkeypatch) -> None:
    monkeypatch.setattr(settings, "supervisor_lease_ttl_seconds", 0.5)
    causes = []

    class Coordinator:
        owned = True

        async def acquire_supervisor(self, owner):
            return 1

        async def heartbeat_supervisor(self, owner, generation):
            return self.owned

        async def release_supervisor(self, owner, generation):
            pass

    coordinator = Coordinator()
    supervisor = TaskPoolSupervisor(coordinator=coordinator)

    async def failing_step(generation):
        raise ValueError("Supervisor assignment authority is stale")

    async def stop_children(cause):
        causes.append(cause)

    monkeypatch.setattr(supervisor, "_step", failing_step)
    monkeypatch.setattr(supervisor, "_stop_children", stop_children)
    running = asyncio.create_task(supervisor.run(asyncio.Event()))
    await asyncio.sleep(1.2)
    assert not running.done() and not causes  # a failing step alone ends nothing
    coordinator.owned = False
    with pytest.raises(RuntimeError, match="lost its generation lease"):
        async with asyncio.timeout(15):
            await running
    assert causes == ["another supervisor took over the task pool"]


@pytest.mark.asyncio
async def test_a_locked_database_during_renewal_does_not_fail_the_task(monkeypatch) -> None:
    from app.services.tasks.worker import TaskWorker
    from app.services.agent_execution import AgentExecutionResult

    monkeypatch.setattr(settings, "worker_heartbeat_interval_seconds", 0.05)

    class Runtime:
        async def execute(self, context, sink, *, cancellation_requested):
            await asyncio.sleep(0.6)
            await sink.complete("Done.", "Done.")
            return AgentExecutionResult(status="completed", summary="Done.")

    created = await task_service.dispatch(goal="Survive", origin_surface="test", idempotency_key="survive-lock")
    worker = TaskWorker(runtime=Runtime())
    assert await worker.activate()
    real, calls = worker.coordinator.renew_claim, []

    async def locked_once(*args, **kwargs):
        calls.append(1)
        if len(calls) in {1, 3, 4}:  # at the start, then twice while it runs
            raise OperationalError("UPDATE", {}, sqlite3.OperationalError("database is locked"))
        return await real(*args, **kwargs)

    monkeypatch.setattr(worker.coordinator, "renew_claim", locked_once)
    result = await worker.run_once()
    assert result.status == "completed" and len(calls) > 4
    assert (await task_service.get_task(created.task.id)).task.status == "completed"


@pytest.mark.asyncio
async def test_a_worker_death_is_recorded_with_its_cause_and_a_shutdown_is_not() -> None:
    for key, cause, recorded in (("death", "the supervisor stopped (x)", 1), ("stop", "shutdown", 0)):
        created = await task_service.dispatch(goal=f"Die {key}", origin_surface="test", idempotency_key=f"die-{key}")
        worker = await worker_coordinator.activate(process_identity=f"host:{key}", worker_id=f"worker-{key}")
        assert (await worker_coordinator.claim_next(worker.worker_id)).task.task_id == created.task.id
        await worker_coordinator.worker_exited(worker.worker_id, process_identity=f"host:{key}", exit_code=1, cause=cause)
        async with session_scope() as db:
            rows = (await db.execute(select(Incident).where(Incident.kind == "worker_died"))).scalars().all()
        mine = [row for row in rows if row.evidence_json.get("task") == created.task.id]
        assert len(mine) == recorded and all(cause in row.summary for row in mine)
