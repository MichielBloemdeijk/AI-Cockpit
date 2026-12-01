"""Typed Jarvis turns: the voice setup's router model, tools and history, answering in text.

GPT-Live takes only audio, so a typed turn skips it and goes to the router that
voice delegates to: the same model, instructions, Jarvis tools and operation
history (`ClientDelegation`). Tool calls cross the coordinator as `shell_call`
events like voice, and the router's final reply becomes Jarvis's message.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
import logging
import time
from typing import Any
from uuid import uuid4

from jsonschema import Draft202012Validator

from app.services.jarvis.voice_session_adapter import (
    ProviderEventHandler,
    VoiceProviderCapabilities,
    VoiceProviderEvent,
    VoiceSessionConnection,
)

TEXT_POLICY = (
    " This turn was typed and the user reads your finish_delegation text; nothing has acknowledged it yet. "
    "After an action, say in a few words what was done, never just 'done'; after starting work, leave out "
    "notification settings, when or how the result arrives, and what the work involves. Plain text, no headings."
)
ROUNDS = 6
TOOL_TIMEOUT_SECONDS = 170


class TextJarvisAdapter:
    name = "jarvis_text"
    capabilities = VoiceProviderCapabilities(
        continuous_conversation=False,
        application_controlled_turns=True,
        supports_candidate_audio_append=False,
        supports_manual_response=False,
        supports_sideband=False,
    )

    def __init__(self) -> None:
        self._handlers: dict[tuple[str, int], ProviderEventHandler] = {}
        self._pending_text: dict[tuple[str, int], tuple[str, str, tuple[int, ...]]] = {}
        self._results: dict[tuple[str, int, str], asyncio.Future] = {}
        # This session's typed exchange, as the router reads a conversation.
        self._conversation: dict[tuple[str, int], list[dict[str, str]]] = {}
        self._tasks: set[asyncio.Task] = set()

    async def connect(self, *, session_id: str, generation: int, context: dict[str, Any],
                      on_event: ProviderEventHandler, sdp_offer: str | None = None,
                      data_channel_id: int | None = None) -> VoiceSessionConnection:
        self._handlers[(session_id, generation)] = on_event
        await self._emit(session_id, generation, f"text-ready:{session_id}:{generation}", "ready",
                         {"context_cursors": context.get("cursors", {})})
        return VoiceSessionConnection()

    async def send_user_text(self, *, session_id: str, generation: int, turn_id: str, text: str,
                             images: tuple[int, ...] = ()) -> None:
        self._require(session_id, generation)
        self._pending_text[(session_id, generation)] = (turn_id, text, tuple(images))

    async def create_response(self, *, session_id: str, generation: int, request_id: str,
                              activation_id: str | None = None, input_item_id: str | None = None,
                              response_kind: str, presentation_ids: tuple[str, ...],
                              facts: tuple[dict[str, Any], ...], context: dict[str, Any]) -> None:
        key = self._require(session_id, generation)
        pending = self._pending_text.pop(key, None)
        if pending is None:
            # Task updates while typing stay with the notifications and the task list.
            await self._emit(session_id, generation, f"text-context:{request_id}", "assistant_update_submitted", {
                "request_id": request_id, "presentation_ids": list(presentation_ids),
                "response_kind": response_kind, "submission_ack": "backend_context_only"})
            return
        response_id = f"text-response:{uuid4()}"
        await self._emit(session_id, generation, f"{response_id}:generating", "assistant_generating", {
            "response_id": response_id, "response_kind": response_kind, "request_id": request_id,
            "activation_id": activation_id, "input_item_id": input_item_id})
        # The router runs outside the coordinator's response gate: its tool calls come back through it.
        task = asyncio.create_task(self._answer(key, response_id, pending, context, request_id=request_id,
                                                response_kind=response_kind, presentation_ids=presentation_ids),
                                   name=f"jarvis-text:{response_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _answer(self, key: tuple[str, int], response_id: str, pending: tuple[str, str, tuple[int, ...]],
                      context: dict[str, Any], *, request_id: str, response_kind: str,
                      presentation_ids: tuple[str, ...]) -> None:
        from app.services import incidents
        turn_id, text, images = pending
        started = time.monotonic()
        mentions: list[dict[str, Any]] = []
        try:
            mentions = await incidents.due_mentions()
            reply = await self._route(key, response_id, text, context, mentions=mentions, images=images)
        except Exception as error:  # noqa: BLE001 - the owner sees that it failed, the log says why
            logging.getLogger(__name__).warning("Typed Jarvis turn failed: %s: %s", type(error).__name__, error,
                                                exc_info=True)
            await incidents.record("typed_turn_failed", "jarvis_text", (
                f"A typed turn failed with {type(error).__name__}: {str(error)[:300]}"),
                key=f"{type(error).__name__}:{str(error)[:120]}", severity="high", evidence={
                    "session_id": key[0], "generation": key[1], "response_id": response_id, "turn_id": turn_id,
                    "request": text[:500], "error": f"{type(error).__name__}: {error}"[:2000]})
            from app.services.jarvis.model_service import describe_failure
            reply = f"I couldn't finish that: {describe_failure(error)}."
            mentions = []
        conversation = self._conversation.setdefault(key, [])
        conversation += [{"role": "user", "content": text}, {"role": "assistant", "content": reply}]
        del conversation[:-40]
        if key in self._handlers:
            await self._emit(*key, f"{response_id}:completed", "assistant_response", {
                "response_id": response_id, "item_id": f"{response_id}:item", "transcript": reply,
                "presentation_ids": list(presentation_ids), "response_kind": response_kind,
                "request_id": request_id, "input_item_id": turn_id})
            await incidents.mark_mentioned([item["id"] for item in mentions])
            return
        # The session closed while the router worked: keep the reply instead of dropping it.
        seconds = round(time.monotonic() - started, 1)
        delivered = await self._deliver_late(key[0], response_id, reply, turn_id)
        await incidents.record("typed_reply_dropped", "jarvis_text", (
            f"A typed reply was ready after {seconds} s but its session had closed"
            + ("; it was added to the conversation late." if delivered else " and it could not be delivered.")),
            key="session_closed_before_reply", severity="high", owner_facing=bool(delivered), evidence={
                "session_id": key[0], "generation": key[1], "response_id": response_id, "turn_id": turn_id,
                "request": text[:500], "reply_characters": len(reply), "seconds": seconds,
                "late_message_id": delivered,
                "mention": (f'My answer to "{text[:80]}" came late; it is in the conversation now.'
                            if delivered else None)})

    @staticmethod
    async def _deliver_late(session_id: str, response_id: str, reply: str, turn_id: str) -> str | None:
        try:
            from app.services.jarvis.coordinator import jarvis_coordinator
            return await jarvis_coordinator.deliver_late_reply(session_id, response_id=response_id,
                                                               transcript=reply, input_item_id=turn_id)
        except Exception:  # noqa: BLE001 - the incident still records the drop
            logging.getLogger(__name__).exception("Could not deliver a late typed reply")
            return None

    async def _route(self, key: tuple[str, int], response_id: str, text: str, context: dict[str, Any],
                     *, mentions: list[dict[str, Any]] = (), images: tuple[int, ...] = ()) -> str:
        from app.services.jarvis.client_delegation import CLARIFICATION_POLICY, FINISH_TOOL, user_message
        from app.services.jarvis.openai_live_adapter import OpenAILiveAdapter, openai_live_adapter
        from app.services.jarvis.session_images import session_images
        from app.services.jarvis.tone import STYLE_OVER_HISTORY
        delegation = openai_live_adapter.client_delegation
        config = OpenAILiveAdapter._router_configuration(context)
        config["instructions"] += CLARIFICATION_POLICY + TEXT_POLICY
        identity = f"text:{response_id}"
        conversation_id = await session_images.conversation_of(key[0])
        exchange: list[dict[str, Any]] = [await user_message(text, conversation_id, list(images))]
        album = await session_images.router_context(conversation_id)
        history = [message for item in delegation.history for message in item["messages"]]
        marker = {"role": "developer", "content": (
            "Previous backend exchanges are private operation history. Already accepted outcomes are handled; "
            "do not admit them again. " + STYLE_OVER_HISTORY
            + "Handle only the typed request immediately following this marker.")}
        notes = [{"role": "developer", "content": (
            "Once, briefly and naturally, at the start or end of your reply, tell the user: "
            + " ".join(item["mention"] for item in mentions))}] if mentions else []
        inputs = (deepcopy(history) + deepcopy(self._conversation.get(key, [])) + notes
                  + ([{"role": "developer", "content": album}] if album else []) + [marker, *deepcopy(exchange)])
        previous = None
        async with delegation.backend_lock:
            for _ in range(ROUNDS):
                response = await delegation.call_backend(config, inputs, previous)
                previous = response["id"]
                calls = [item for item in response.get("output") or [] if item.get("type") == "function_call"]
                finish = [call for call in calls if call.get("name") == "finish_delegation"]
                if finish and len(calls) == 1:
                    reply = json.loads(finish[0].get("arguments") or "{}")
                    Draft202012Validator(FINISH_TOOL["parameters"]).validate(reply)
                    exchange.append({"role": "assistant", "content": json.dumps(reply)})
                    delegation.remember(identity, exchange)
                    # Nothing to say after 'ok' or 'nice' is a valid reply; after an action a word is due.
                    acted = any(item.get("type") == "function_call" for item in exchange)
                    return reply["text"].strip() or ("Done." if acted else "")
                if not calls or finish:
                    raise RuntimeError("The router returned no single action or reply decision")
                inputs = []
                for call in calls:
                    output, attached = await self._call_tool(key, response_id, call, config)
                    result = {"type": "function_call_output", "call_id": call["call_id"],
                              "output": json.dumps(output, ensure_ascii=False, separators=(",", ":"))}
                    inputs.append(result)
                    exchange += [{field: call[field] for field in ("type", "call_id", "name", "arguments")},
                                 deepcopy(result)]
                    for image in attached:
                        message = {"role": "user", "content": [
                            {"type": "input_text", "text": image.label()},
                            {"type": "input_image", "image_url": image.data_url(), "detail": "high"}]}
                        inputs.append(message)
                        exchange.append(deepcopy(message))
                    delegation.remember(identity, exchange)
        raise RuntimeError("The router exceeded its tool-round limit")

    async def _call_tool(self, key: tuple[str, int], response_id: str, call: dict[str, Any],
                         config: dict[str, Any]) -> tuple[dict[str, Any], tuple]:
        call_id, name = str(call.get("call_id") or ""), str(call.get("name") or "")
        definition = next((tool for tool in config["tools"] if tool.get("name") == name), None)
        if not call_id or definition is None:
            raise ValueError("The router requested an unknown or incomplete function")
        arguments = json.loads(call.get("arguments") or "{}")
        Draft202012Validator(definition["parameters"]).validate(arguments)
        future = asyncio.get_running_loop().create_future()
        self._results[(*key, call_id)] = future
        try:
            await self._emit(*key, f"text-tool:{response_id}:{call_id}", "shell_call", {
                "response_id": response_id, "call_id": call_id, "name": name, "arguments": arguments,
                "presentation_ids": [], "response_kind": "user_turn"})
            return await asyncio.wait_for(future, TOOL_TIMEOUT_SECONDS)
        finally:
            self._results.pop((*key, call_id), None)

    async def send_tool_result(self, *, session_id: str, generation: int, call_id: str,
                               output: dict[str, Any], images: tuple = ()) -> None:
        future = self._results.get((session_id, generation, call_id))
        if future is not None and not future.done():
            from app.services.jarvis.admission_timing import model_facing
            future.set_result((model_facing(output), tuple(images)))

    async def cancel_response(self, *, session_id: str, generation: int, response_id: str | None = None) -> None:
        return None

    async def discard_candidate_items(self, *, session_id: str, generation: int, item_ids: tuple[str, ...]) -> None:
        return None

    def is_connected(self, *, session_id: str, generation: int) -> bool:
        return (session_id, generation) in self._handlers

    async def close(self, *, session_id: str, generation: int, reason: str, emit_event: bool = True) -> None:
        key = (session_id, generation)
        if key not in self._handlers:
            return
        if emit_event:
            await self._emit(session_id, generation, f"text-disconnected:{session_id}:{generation}:{reason}",
                             "disconnected", {"reason": reason})
        self._handlers.pop(key, None)
        self._pending_text.pop(key, None)
        self._conversation.pop(key, None)

    def _require(self, session_id: str, generation: int) -> tuple[str, int]:
        if (session_id, generation) not in self._handlers:
            raise ValueError("Typed Jarvis session is not connected")
        return session_id, generation

    async def _emit(self, session_id: str, generation: int, event_id: str, kind: str,
                    payload: dict[str, Any]) -> None:
        handler = self._handlers.get((session_id, generation))
        if handler is not None:
            await handler(session_id, generation, VoiceProviderEvent(event_id=event_id, kind=kind, payload=payload))


text_jarvis_adapter = TextJarvisAdapter()
