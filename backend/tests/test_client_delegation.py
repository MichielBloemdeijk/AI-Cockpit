"""Network-blocked tests for the production client-delegation path."""
import json
import asyncio
from contextlib import nullcontext

import pytest

from app.config import settings
from app.services.jarvis.client_delegation import ClientDelegation
from app.services.jarvis.coordinator import jarvis_coordinator, restricted_brain_gateway
from app.services.jarvis.openai_live_adapter import ClientDelegatingLiveAdapter
from app.services.jarvis.voice_session_adapter import VoiceProviderEvent
from app.services.tasks.service import task_service
from test_openai_live_adapter import FakeLiveSocket, wait_for_sideband


class Recorder:
    def __init__(self):
        self.events = []

    def record(self, stream, event, **_kwargs):
        self.events.append((stream, event))


def reply(response_id, text, kind="receipt", task_ids=()):
    return {"id": response_id, "output": [{"type": "function_call", "name": "finish_delegation",
        "call_id": "finish-" + response_id,
        "arguments": json.dumps({"kind": kind, "text": text, "task_ids": list(task_ids)})}]}


@pytest.mark.asyncio
async def test_client_router_refresh_keeps_clarification_guidance():
    from types import SimpleNamespace
    from app.services.jarvis.client_delegation import CLARIFICATION_POLICY
    experiment = ClientDelegation(object(), Recorder())
    experiment.configs["provider"] = {"instructions": "old"}
    await experiment.send(SimpleNamespace(provider_session_id="provider"), {
        "type": "session.update", "session": {"delegation": {"type": "responses",
            "responses": {"instructions": "fresh task context"}}}})
    assert experiment.configs["provider"]["instructions"] == "fresh task context" + CLARIFICATION_POLICY


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["success", "failure", "partial_failure", "correction", "consumed_context", "clarification", "status", "end_session"])
async def test_client_router_uses_guarded_gateway_and_routes_actual_outcome(monkeypatch, mode):
    await jarvis_coordinator.accept_text_turn("Existing context", idempotency_key=f"client-test-{mode}")
    live = await jarvis_coordinator.get_active_session()
    assert live is not None
    monkeypatch.setattr(settings, "openai_api_key", "fixture-key")
    socket = FakeLiveSocket()

    async def creator(**_kwargs):
        return {"session": {"id": "provider"}, "transport": {"sdp": "answer"}}

    async def connector(*_args, **_kwargs):
        return socket

    adapter = ClientDelegatingLiveAdapter(session_creator=creator, websocket_connector=connector)
    await adapter.connect(session_id=live.id, generation=live.generation, context={},
                          on_event=jarvis_coordinator.handle_provider_event, sdp_offer="offer")
    await wait_for_sideband(adapter, (live.id, live.generation))
    monkeypatch.setattr("app.services.jarvis.coordinator.get_voice_session_adapter", lambda _name: adapter)
    recorder = Recorder()
    experiment = adapter.client_delegation
    experiment.recorder = recorder
    session = adapter._sessions[(live.id, live.generation)]
    delegation = adapter._delegation(session, "delegation")
    if mode in {"correction", "consumed_context"}:
        delegation.offset_ms = 100
    adapter._observe_delegation(session, "delegation", "response")
    experiment.configs["provider"] = adapter._router_configuration({})
    experiment.fragments[(live.id, live.generation)] = [{"role": "user", "text": "Prepare a report."}]
    if mode == "consumed_context":
        experiment.fragments[(live.id, live.generation)] = [{"role": "user",
            "text": "Prepare a report using updated figures.", "start_ms": 0, "end_ms": 900}]
    if mode in {"correction", "consumed_context"}:
        await jarvis_coordinator.handle_provider_event(live.id, live.generation, VoiceProviderEvent(
            event_id="client-correction-fragment", kind="user_transcript_delta",
            payload={"delta": " Use the updated figures.", "start_ms": 500, "end_ms": 900}))

    async def ready(_key):
        return None

    monkeypatch.setattr(experiment, "wait_for_context", ready)
    calls = []

    async def backend(_config, inputs, previous=None):
        calls.append((inputs, previous))
        if mode == "end_session":
            return {"id": "model-1", "output": [{"type": "function_call", "name": "end_voice_session",
                "call_id": "end", "arguments": "{}"}]}
        if mode == "clarification":
            return reply("model-1", "Which reference should I use?", "clarification")
        if mode == "status" and len(calls) == 1:
            return {"id": "model-1", "output": [{"type": "function_call", "name": "list_tasks",
                "call_id": "status-call", "arguments": "{}"}]}
        if len(calls) == 1:
            output = [{"type": "function_call", "name": "dispatch_task", "call_id": "task-call",
                "arguments": json.dumps({"goal": "Prepare a report using updated figures" if mode == "consumed_context" else "Prepare a report", "intent_id": "report", "notification_intent": "requested",
                                         "notification_reason": "The user asked to be told."})}]
            if mode == "partial_failure":
                output.append({"type": "function_call", "name": "dispatch_task", "call_id": "second-call",
                    "arguments": json.dumps({"goal": "Prepare a second report", "intent_id": "second-report",
                        "notification_intent": "requested", "notification_reason": "The user asked to be told."})})
            return {"id": "model-1", "output": output}
        if mode == "correction" and len(calls) == 2:
            stale = json.loads(inputs[0]["output"])
            assert stale["result"]["status"] == "request_context_advanced"
            assert "updated figures" in stale["result"]["later_user_context"]["fragments"][0]["text"]
            return {"id": "model-2", "output": [{"type": "function_call", "name": "dispatch_task", "call_id": "task-call-2",
                "arguments": json.dumps({"goal": "Prepare a report using updated figures", "intent_id": "report",
                    "notification_intent": "requested", "notification_reason": "The user asked to be told."})}]}
        return reply("model-2", "The task service was unavailable." if mode in {"failure", "partial_failure"}
            else "No active tasks were found." if mode == "status" else "Task accepted.",
            "failure" if mode in {"failure", "partial_failure"} else "answer" if mode == "status" else "receipt")


    monkeypatch.setattr(experiment, "call_backend", backend)
    if mode in {"failure", "partial_failure"}:
        original_execute = restricted_brain_gateway.execute
        async def unavailable(**kwargs):
            if mode == "partial_failure" and kwargs.get("arguments", {}).get("goal") != "Prepare a second report":
                return await original_execute(**kwargs)
            raise ValueError("Task service was unavailable")
        monkeypatch.setattr("app.services.jarvis.coordinator.restricted_brain_gateway.execute", unavailable)

    try:
        if mode == "end_session":
            task = asyncio.create_task(experiment.run(session, "delegation", "response"))
            session.tool_tasks.add(task)
            task.add_done_callback(session.tool_tasks.discard)
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=10)
            assert task.cancelled()
            assert not adapter.is_connected(session_id=live.id, generation=live.generation)
            assert not experiment.pending_results
            assert not any(m["type"] == "session.commentary.append" for m in socket.sent)
            assert not await task_service.list_tasks()
            return
        with nullcontext():
            await experiment.run(session, "delegation", "response")
        results = [m for m in socket.sent if m["type"] in {"session.thinking.append", "session.commentary.append"}
                   and m.get("delegation_id") == "delegation"]
        if mode in {"success", "correction", "consumed_context"}:
            # Live announced nothing beforehand: the receipt is what it says once the task exists.
            assert [m["content"] for m in results] == ["Task accepted."]
            assert not any(e.get("type") == "delegation.completed_without_speech" for _, e in recorder.events)
        else:
            assert len(results) == 1
            assert results[0]["type"] == "session.commentary.append"
            assert results[0]["delegation_id"] == "delegation"
        if mode == "clarification":
            assert "No application action or notification change was confirmed" in results[0]["content"]
            assert not (await task_service.list_tasks())
            return
        if mode == "status":
            assert json.loads(calls[1][0][0]["output"])["ok"] is True
            assert not (await task_service.list_tasks())
            return
        if mode == "partial_failure":
            assert "unavailable" in results[0]["content"].lower(), [e for _, e in recorder.events if e.get("type") == "routing.failed"]
            assert len(await task_service.list_tasks()) == 1
            assert not any(e.get("type") == "delegation.completed_without_speech" for _, e in recorder.events)
            return
        body = json.loads(calls[-1][0][0]["output"])
        assert body["ok"] is (mode != "failure")
        if mode != "failure":
            tasks = await task_service.list_tasks()
            expected_goal = "Prepare a report using updated figures" if mode in {"correction", "consumed_context"} else "Prepare a report"
            assert any(item.task.goal == expected_goal for item in tasks)
            if mode == "correction":
                assert not any(item.task.goal == "Prepare a report" for item in tasks)
            assert body["result"]["notification_intent"] == "requested"
        else:
            assert "unavailable" in results[0]["content"].lower()
    finally:
        await adapter.close(session_id=live.id, generation=live.generation, reason="test", emit_event=False)
