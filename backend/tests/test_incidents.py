"""Silent failures become incidents (docs/jarvis-tasks/17-self-debugging.md, stage 1)."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.config import settings
from app.db.session import session_scope
from app.db.tables import Incident
from app.services import incidents
from app.services.conversations.store import conversation_store
from app.services.jarvis.coordinator import _ResponseAttempt, _ResponseGate, jarvis_coordinator
from app.services.jarvis.openai_live_adapter import openai_live_adapter
from app.services.jarvis.voice_session_adapter import VoiceProviderEvent


def _finish(text: str) -> dict:
    return {"id": "r", "status": "completed", "output": [{"type": "function_call", "call_id": "c",
            "name": "finish_delegation", "arguments": json.dumps({"kind": "answer", "text": text, "task_ids": []})}]}


async def _rows(kind: str | None = None) -> list[Incident]:
    async with session_scope() as session:
        query = select(Incident)
        if kind:
            query = query.where(Incident.kind == kind)
        return list((await session.execute(query)).scalars().all())


async def _wait_for(kind: str) -> Incident:
    for _ in range(200):
        rows = await _rows(kind)
        if rows:
            return rows[0]
        await asyncio.sleep(0.05)
    raise AssertionError(f"No {kind} incident")


@pytest.fixture
def router(monkeypatch):
    """Script the typed router; each entry is a reply text or a callable run before replying."""
    monkeypatch.setattr(settings, "jarvis_typed_adapter", "jarvis_text")
    delegation = openai_live_adapter.client_delegation
    monkeypatch.setattr(delegation, "history", [])
    monkeypatch.setattr(delegation, "history_path", None)
    calls: list[dict] = []
    script: list = []

    async def call_backend(config, inputs, previous=None):
        calls.append({"inputs": inputs})
        step = script.pop(0)
        if callable(step):
            step = await step()
        return _finish(step)

    monkeypatch.setattr(delegation, "call_backend", call_backend)
    return SimpleNamespace(calls=calls, script=script)


@pytest.mark.asyncio
async def test_a_reply_whose_session_closed_arrives_late_and_is_mentioned_once(router) -> None:
    from app.services.jarvis.text_adapter import text_jarvis_adapter

    async def close_then_answer():
        session = await jarvis_coordinator.get_active_session()
        await text_jarvis_adapter.close(session_id=session.id, generation=session.generation,
                                        reason="response_watchdog_timeout")
        return "You have 3 unread messages."

    router.script.append(close_then_answer)
    accepted = await jarvis_coordinator.accept_text_turn("What's in my inbox?", idempotency_key="late-1")
    incident = await _wait_for("typed_reply_dropped")
    assert incident.severity == "high" and incident.owner_facing and incident.mentioned_at is None
    assert "added to the conversation late" in incident.summary
    messages = await conversation_store.list_messages(accepted.conversation.id)
    assert [m.content for m in messages if m.role == "assistant"] == ["You have 3 unread messages."]

    # The next typed turn tells the owner once; the one after doesn't.
    router.script += ["Sure.", "Fine."]
    await jarvis_coordinator.accept_text_turn("Thanks", idempotency_key="late-2")
    for _ in range(200):
        if len(router.calls) == 2 and (await _rows("typed_reply_dropped"))[0].mentioned_at:
            break
        await asyncio.sleep(0.05)
    notes = [item["content"] for item in router.calls[1]["inputs"] if item.get("role") == "developer"]
    assert any("came late" in note and "What's in my inbox?" in note for note in notes)
    await jarvis_coordinator.accept_text_turn("And the calendar?", idempotency_key="late-3")
    for _ in range(200):
        if len(router.calls) == 3:
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.1)
    assert not any("came late" in str(item.get("content")) for item in router.calls[2]["inputs"])


@pytest.mark.asyncio
async def test_a_failed_typed_turn_is_an_incident(router) -> None:
    async def fail():
        raise RuntimeError("router answered 500")

    router.script.append(fail)
    await jarvis_coordinator.accept_text_turn("Plan my day", idempotency_key="failed-1")
    incident = await _wait_for("typed_turn_failed")
    assert "RuntimeError: router answered 500" in incident.evidence_json["error"]
    assert incident.evidence_json["request"] == "Plan my day"


@pytest.mark.asyncio
async def test_a_watchdog_close_names_what_the_response_was_doing(monkeypatch) -> None:
    import app.services.jarvis.coordinator as coordinator_module

    key = ("watchdog-incident", 2)
    now = time.monotonic()
    gate = _ResponseGate()
    gate.attempt = _ResponseAttempt(request_id="request-1", reason="user_turn", presentation_ids=(),
                                    state="generating", started_monotonic=now, last_activity_monotonic=now)

    class Adapter:
        async def cancel_response(self, **kwargs):
            return None

        async def send_tool_result(self, **kwargs):
            return None

    async def current_session(session_id):
        return SimpleNamespace(generation=key[1], provider_adapter="fake")

    monkeypatch.setattr(jarvis_coordinator, "get_session", current_session)
    monkeypatch.setattr(coordinator_module, "get_voice_session_adapter", lambda name: Adapter())
    jarvis_coordinator._response_gates[key] = gate
    try:
        await jarvis_coordinator._observe_controlled_response(*key, VoiceProviderEvent(
            event_id="tool-1", kind="shell_call",
            payload={"request_id": "request-1", "call_id": "call-1", "name": "call_app_function"}))
        await jarvis_coordinator._send_tool_result(Adapter(), session_id=key[0], generation=key[1],
                                                   call_id="call-1", ok=True, output={"done": True})
        gate.attempt.last_activity_monotonic = time.monotonic() - 60
        watchdog = asyncio.create_task(jarvis_coordinator._watch_response(*key, "request-1"))
        incident = await _wait_for("response_watchdog_closed")
        watchdog.cancel()
    finally:
        jarvis_coordinator._response_gates.pop(key, None)
    assert incident.evidence_json["last_tool"] == "call_app_function"
    assert incident.evidence_json["silent_seconds"] >= 15 and "call_app_function" in incident.summary


@pytest.mark.asyncio
async def test_repeats_count_up_and_a_resolved_one_reopens() -> None:
    first = await incidents.record("typed_turn_failed", "jarvis_text", "Boom", key="boom")
    again = await incidents.record("typed_turn_failed", "jarvis_text", "Boom again", key="boom")
    assert first == again
    async with session_scope() as session:
        row = await session.get(Incident, first)
        assert row.count == 2 and row.summary == "Boom again"
        row.status = "resolved"
    await incidents.record("typed_turn_failed", "jarvis_text", "Boom", key="boom")
    async with session_scope() as session:
        row = await session.get(Incident, first)
        assert row.status == "open" and row.count == 3


@pytest.mark.asyncio
async def test_host_incident_lines_and_deploy_failures_are_imported_once(tmp_path) -> None:
    lines = tmp_path / "incidents.jsonl"
    incidents.append_host_incident("service_start_failed", "backend", "The backend exited 0.4 s after starting",
                                   key="backend:1", severity="high", path=lines)
    with lines.open("a", encoding="utf-8") as output:
        output.write('{"kind": "half')  # a line still being written waits
    assert await incidents.import_host_incidents(lines) == 1
    assert await incidents.import_host_incidents(lines) == 0
    assert (await _rows("service_start_failed"))[0].count == 1

    history = tmp_path / "history.jsonl"
    history.write_text(json.dumps({"id": "old", "action": "deploy", "outcome": "rolled_back", "commit": "a" * 40}) + "\n")
    assert await incidents.import_deploy_outcomes(history) == 0  # history before the first import is old news
    with history.open("a", encoding="utf-8") as output:
        output.write(json.dumps({"id": "new", "action": "deploy", "outcome": "rolled_back", "commit": "b" * 40,
                                 "reason": "The backend crashed 3 times"}) + "\n")
        output.write(json.dumps({"id": "fine", "action": "deploy", "outcome": "deployed", "commit": "c" * 40}) + "\n")
    assert await incidents.import_deploy_outcomes(history) == 1
    [row] = await _rows("deploy_failed")
    assert "bbbbbbbbbbbb was rolled back: The backend crashed 3 times" in row.summary


@pytest.mark.asyncio
async def test_diagnose_and_check_health_show_incidents() -> None:
    from app.services.diagnostics import diagnose
    from app.services.jarvis.brain import RestrictedBrainGateway

    await incidents.record("typed_turn_failed", "jarvis_text", "A typed turn failed", key="x")
    async with session_scope() as session:
        findings = await diagnose(session, live=False)
    assert any(finding.get("kind") == "typed_turn_failed" and finding["proposed_fix"] for finding in findings)

    result = await RestrictedBrainGateway().execute(tool_name="check_health", arguments={}, call_id="c1",
                                                    conversation_id="c", origin_turn_id=None)
    assert result.output["problems"][0]["what"] == "A typed turn failed"
    assert result.output["problems"][0]["needs_you"] is False


def test_a_service_that_dies_at_start_writes_an_incident_line(tmp_path) -> None:
    from tests.test_personal_host import Rig

    recorded = []
    rig = Rig(tmp_path)
    rig.supervisor.incident = lambda *args, **kwargs: recorded.append((args, kwargs))
    rig.run(1)
    rig.services["backend"].process.crash()
    rig.run(0.5)
    (kind, component, summary), details = recorded[0]
    assert kind == "service_start_failed" and component == "backend" and "without any output" in summary
    assert details["evidence"]["exit"] == 1
