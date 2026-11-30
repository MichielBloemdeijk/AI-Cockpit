"""Typed Jarvis turns run the voice router in text: same tools, same coordinator path."""
from __future__ import annotations

import asyncio
import json

import pytest

from app.config import settings
from app.services.conversations.store import conversation_store
from app.services.jarvis.coordinator import jarvis_coordinator
from app.services.jarvis.openai_live_adapter import openai_live_adapter
from app.services.tasks.service import task_service
from app.services.tasks.workflows import load_workflow


def _call(name: str, arguments: dict, call_id: str) -> dict:
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": json.dumps(arguments)}


async def _reply(conversation_id: str, after: int) -> str:
    """Jarvis's next message in the log, once the background router finished."""
    for _ in range(200):
        messages = await conversation_store.list_messages(conversation_id)
        replies = [message for message in messages[after:] if message.role == "assistant" and message.content]
        if replies:
            return replies[-1].content
        await asyncio.sleep(0.05)
    raise AssertionError("Jarvis did not reply")


@pytest.mark.asyncio
async def test_a_typed_build_request_opens_a_brief_and_says_so(monkeypatch) -> None:
    monkeypatch.setattr(settings, "jarvis_typed_adapter", "jarvis_text")
    monkeypatch.setattr(settings, "task_workflow_allowlist", f"build_app@1:{load_workflow('build_app@1').digest}")
    requests: list[dict] = []
    scripted = iter([
        {"id": "r1", "status": "completed", "output": [_call("build_app", {
            "request": "Track my running shoes", "brief": "- Mileage per shoe", "ask_first": True}, "c1")]},
        {"id": "r2", "status": "completed", "output": [_call("finish_delegation", {
            "kind": "clarification", "text": "The brief is up. Kilometres or miles?", "task_ids": []}, "c2")]},
    ])

    async def router(config, inputs, previous=None):
        requests.append({"config": config, "inputs": inputs, "previous": previous})
        return next(scripted)

    delegation = openai_live_adapter.client_delegation
    monkeypatch.setattr(delegation, "call_backend", router)
    monkeypatch.setattr(delegation, "history", [])
    monkeypatch.setattr(delegation, "history_path", None)

    accepted = await jarvis_coordinator.accept_text_turn("Build me an app for my running shoes",
                                                         idempotency_key="typed-build")
    reply = await _reply(accepted.conversation.id, after=0)
    assert reply == "The brief is up. Kilometres or miles?"
    session = await jarvis_coordinator.get_active_session()
    assert session is not None and session.provider_adapter == "jarvis_text"

    # The same router setup as voice: its tools, its instructions, the typed request last.
    first = requests[0]
    assert {tool["name"] for tool in first["config"]["tools"]} >= {"build_app", "update_brief", "continue_task"}
    assert "This turn was typed" in first["config"]["instructions"]
    assert first["inputs"][-1] == {"role": "user", "content": "Build me an app for my running shoes"}
    # The tool result went back to the router as the next input.
    output = json.loads(requests[1]["inputs"][0]["output"])
    assert requests[1]["previous"] == "r1" and output["ok"] is True and output["result"]["briefing"] is True
    task = await task_service.get_task(output["result"]["task_id"])
    assert task.task.status == "briefing" and task.task.goal.endswith("- Mileage per shoe")


@pytest.mark.asyncio
async def test_a_typed_turn_after_a_restart_opens_a_new_session(monkeypatch) -> None:
    from app.services.jarvis.text_adapter import text_jarvis_adapter
    monkeypatch.setattr(settings, "jarvis_typed_adapter", "jarvis_text")

    async def router(config, inputs, previous=None):
        return {"id": "r", "status": "completed", "output": [_call("finish_delegation", {
            "kind": "answer", "text": "Here.", "task_ids": []}, "c")]}

    delegation = openai_live_adapter.client_delegation
    monkeypatch.setattr(delegation, "call_backend", router)
    monkeypatch.setattr(delegation, "history", [])
    monkeypatch.setattr(delegation, "history_path", None)
    first = await jarvis_coordinator.accept_text_turn("Are you there?", idempotency_key="restart-1")
    assert await _reply(first.conversation.id, after=0) == "Here."
    before = await jarvis_coordinator.get_active_session()
    text_jarvis_adapter._handlers.clear()  # what a restarted process holds
    second = await jarvis_coordinator.accept_text_turn("Still there?", idempotency_key="restart-2")
    messages = await conversation_store.list_messages(second.conversation.id)
    assert await _reply(second.conversation.id, after=len(messages) - 1) == "Here."
    assert (await jarvis_coordinator.get_active_session()).id != before.id
