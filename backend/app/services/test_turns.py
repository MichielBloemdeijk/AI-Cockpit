"""A worker's test turn to Jarvis (docs/jarvis-tasks/17-self-debugging.md, workstream C).

On a task's test instance a test turn is an ordinary typed turn: the instance is
a copy, so it can take the whole path (coordinator, watchdog, tools, late
replies) and nothing reaches the owner.

On the running Jarvis a test turn is isolated: the typed router runs with
Jarvis's tools and instructions in its own conversation (`test:<task>`), never
in the owner's conversation or the delegation history, and nothing is spoken,
presented or notified. Tools that only read run for real, so the answer is the
one the owner would get; tools that change something return what they would
have done instead.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import time
from typing import Any

from jsonschema import Draft202012Validator

ROUNDS = 6
# Reads run for real. call_app_function runs for real only for functions without an external effect.
REAL_TOOLS = frozenset({"list_tasks", "get_task", "list_reminders", "history_grep", "list_apps", "query_app_data",
                        "app_status", "check_health", "read_file", "call_app_function"})
_conversations: dict[str, list[dict[str, Any]]] = {}
COVERS = ("Only the router, Jarvis's tools and their results. Not covered: the coordinator (sessions, the "
          "response watchdog, delivery of the reply, voice). A problem with timing, a missing or late reply, or a "
          "closed session can't show here: reproduce it on a test instance (core_instance, then debug_jarvis_turn "
          "with instance test) before concluding it doesn't happen.")


async def isolated_turn(text: str, *, conversation: str) -> dict[str, Any]:
    """One typed turn on the running Jarvis that leaves no trace in the owner's state."""
    from app.services.jarvis.client_delegation import CLARIFICATION_POLICY, FINISH_TOOL
    from app.services.jarvis.openai_live_adapter import OpenAILiveAdapter, openai_live_adapter
    from app.services.jarvis.text_adapter import TEXT_POLICY

    delegation = openai_live_adapter.client_delegation
    config = OpenAILiveAdapter._router_configuration({})
    config["instructions"] += CLARIFICATION_POLICY + TEXT_POLICY
    history = _conversations.setdefault(conversation, [])
    inputs: list[dict[str, Any]] = deepcopy(history) + [{"role": "user", "content": text}]
    exchange: list[dict[str, Any]] = [{"role": "user", "content": text}]
    calls_made: list[dict[str, Any]] = []
    usage: list[dict[str, Any]] = []
    started = time.monotonic()
    previous = None
    reply: str | None = None
    for _ in range(ROUNDS):
        response = await delegation.call_backend(config, inputs, previous)
        usage.append(response.get("usage") or {})
        previous = response["id"]
        calls = [item for item in response.get("output") or [] if item.get("type") == "function_call"]
        finish = [call for call in calls if call.get("name") == "finish_delegation"]
        if finish and len(calls) == 1:
            decision = json.loads(finish[0].get("arguments") or "{}")
            Draft202012Validator(FINISH_TOOL["parameters"]).validate(decision)
            reply = decision["text"].strip() or "Done."
            break
        if not calls or finish:
            raise RuntimeError("The router returned no single action or reply decision")
        inputs = []
        for call in calls:
            name = str(call.get("name") or "")
            arguments = json.loads(call.get("arguments") or "{}")
            moment = time.monotonic()
            output = await _tool(name, arguments, call_id=str(call.get("call_id")), conversation=conversation)
            calls_made.append({"name": name, "arguments": arguments, "seconds": round(time.monotonic() - moment, 2),
                               "real": output.pop("_real", False), "result": _summary(output)})
            inputs.append({"type": "function_call_output", "call_id": call["call_id"],
                           "output": json.dumps(output, ensure_ascii=False, separators=(",", ":"), default=str)})
    if reply is None:
        raise RuntimeError("The router exceeded its tool-round limit")
    exchange.append({"role": "assistant", "content": reply})
    history += exchange
    del history[:-20]
    return {"reply": reply, "seconds": round(time.monotonic() - started, 2), "tool_calls": calls_made,
            "usage": _total(usage), "model": config["model"], "instance": "running", "isolated": True,
            "covers": COVERS}


async def _tool(name: str, arguments: dict[str, Any], *, call_id: str, conversation: str) -> dict[str, Any]:
    from app.services.jarvis.brain import restricted_brain_gateway

    if name not in REAL_TOOLS or (name == "call_app_function" and await _external(arguments)):
        return {"ok": True, "result": {"test_conversation": True, "would_have": {"tool": name, "arguments": arguments},
                "speak": "This is a test conversation: say what you would have done."}}
    try:
        result = await asyncio.wait_for(restricted_brain_gateway.execute(
            tool_name=name, arguments=arguments, call_id=f"test:{call_id}", conversation_id=conversation,
            origin_turn_id=None), timeout=170)
        return {"ok": True, "result": result.output, "_real": True}
    except Exception as error:  # noqa: BLE001 - reported to the router as Jarvis would see it
        return {"ok": False, "error": f"{type(error).__name__}: {error}"[:500], "_real": True}


async def _external(arguments: dict[str, Any]) -> bool:
    from app import app_platform
    from app.app_platform.effects import is_external
    try:
        app = await app_platform.find_app(str(arguments.get("app") or ""))
    except app_platform.AppNotFound:
        return False
    return is_external(app, str(arguments.get("function") or ""))


def _summary(output: dict[str, Any]) -> Any:
    text = json.dumps(output, ensure_ascii=False, default=str)
    return output if len(text) <= 3_000 else text[:3_000] + "…"


def _total(usage: list[dict[str, Any]]) -> dict[str, int]:
    total: dict[str, int] = {"responses": len(usage)}
    for item in usage:
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            if isinstance(item.get(key), int):
                total[key] = total.get(key, 0) + item[key]
    return total


async def instance_turn(text: str, *, idempotency_key: str, timeout: float = 200) -> dict[str, Any]:
    """On a test instance: an ordinary typed turn, then what came of it."""
    from sqlalchemy import select

    from app.db.session import session_scope
    from app.db.tables import Incident, JarvisLiveEvent
    from app.services.conversations.store import conversation_store
    from app.services.jarvis.coordinator import jarvis_coordinator

    async with session_scope() as session:
        before = int((await session.execute(select(JarvisLiveEvent.sequence).order_by(
            JarvisLiveEvent.sequence.desc()).limit(1))).scalar_one_or_none() or 0)
        incidents_before = {row.id: row.count for row in (await session.execute(select(Incident))).scalars()}
    started = time.monotonic()
    accepted = await jarvis_coordinator.accept_text_turn(text, idempotency_key=idempotency_key)
    reply = None
    while time.monotonic() - started < timeout:
        messages = await conversation_store.list_messages(accepted.conversation.id)
        after = [message for message in messages if message.role == "assistant" and message.content
                 and message.created_at >= accepted.message.created_at]
        if after:
            reply = after[-1].content
            break
        await asyncio.sleep(0.25)
    seconds = round(time.monotonic() - started, 2)
    await asyncio.sleep(0.5)
    async with session_scope() as session:
        events = (await session.execute(select(JarvisLiveEvent).where(JarvisLiveEvent.sequence > before)
                                        .order_by(JarvisLiveEvent.sequence).limit(200))).scalars().all()
        new_incidents = [{"kind": row.kind, "summary": row.summary, "evidence": row.evidence_json}
                         for row in (await session.execute(select(Incident))).scalars()
                         if incidents_before.get(row.id) != row.count]
    late = any(item["kind"] == "typed_reply_dropped" for item in new_incidents)
    return {"reply": reply, "answered": reply is not None and not late, "late": late, "seconds": seconds,
            "events": [{"sequence": event.sequence, "type": event.event_type,
                        "payload": _summary(event.payload_json or {})} for event in events],
            "incidents": new_incidents, "instance": "test"}
