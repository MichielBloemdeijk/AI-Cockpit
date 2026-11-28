"""Network-blocked acceptance probes; these do not grade generated language.

The screenshot contract is deliberately an ordinary assertion, not an xfail:
the experimental client must preserve supported behavior before promotion.
"""
import asyncio
from contextlib import asynccontextmanager, nullcontext
import json
import httpx

import pytest

from app.config import settings
from app.services.jarvis.client_delegation import ClientDelegation, BackendToolResult
from app.services.jarvis.model_service import ModelServiceError
from app.services.jarvis.openai_live_adapter import OpenAILiveAdapter, ClientDelegatingLiveAdapter
from app.services.jarvis.screen_look import ContextImage
from test_client_delegation import Recorder, reply
from test_openai_live_adapter import FakeLiveSocket, wait_for_sideband


@asynccontextmanager
async def opened(monkeypatch, client):
    monkeypatch.setattr(settings, "openai_api_key", "fixture-key")
    sockets = []
    configs = []

    async def creator(**kwargs):
        configs.append(kwargs["session_config"])
        return {"session": {"id": f"provider-{len(configs)}"}, "transport": {"sdp": "answer"}}

    async def connector(*_args, **_kwargs):
        socket = FakeLiveSocket()
        sockets.append(socket)
        return socket

    async def on_event(*_args):
        pass

    adapter = (ClientDelegatingLiveAdapter if client else OpenAILiveAdapter)(session_creator=creator, websocket_connector=connector)
    recorder = Recorder()
    experiment = adapter.client_delegation if client else None
    if experiment:
        experiment.recorder = recorder
    with nullcontext():
        await adapter.connect(session_id="s", generation=1, context={}, on_event=on_event, sdp_offer="offer")
        await wait_for_sideband(adapter, ("s", 1))
        try:
            yield adapter, experiment, recorder, sockets, configs, on_event
        finally:
            for session_id, generation in list(adapter._sessions):
                await adapter.close(session_id=session_id, generation=generation, reason="test", emit_event=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("client", [False, True], ids=["current-managed", "candidate-client"])
async def test_screen_tool_result_keeps_supported_image_contract(monkeypatch, client):
    async with opened(monkeypatch, client) as (adapter, experiment, _, sockets, _, _):
        if client:
            # This is the exact future created by execute_tool for an outstanding
            # tool call. Deliver the same payload used by the current route.
            future = asyncio.get_running_loop().create_future()
            experiment.pending_results[("s", 1, "look")] = future
        else:
            await adapter.handle_event("s", 1, {"type": "session.delegation.created", "offset_ms": 0,
                "delegation": {"id": "d", "target": "responses", "response_id": "r"}})
            for event in [
                {"type": "response.created", "response": {"id": "r"}},
                {"type": "response.output_item.done", "response_id": "r", "item": {
                    "type": "function_call", "call_id": "look", "name": "look_at_screen",
                    "arguments": '{"question":"What colour is the panel?"}'}},
                {"type": "response.completed", "response": {"id": "r"}},
            ]:
                await adapter.handle_event("s", 1, {"type": "response.event", "delegation_id": "d", "event": event})
        image = ContextImage(capture_id="capture", captured_at="2026-11-04T22:00:00+00:00", jpeg=b"\xff\xd8fixture")
        await adapter.send_tool_result(session_id="s", generation=1, call_id="look",
            output={"ok": True, "result": {"screenshot_attached": True}}, images=(image,))
        if client:
            # An implementation may choose a different envelope, but the image
            # must survive into the app-owned backend's tool result.
            assert future.done()
            assert future.result().images == (image,)
        else:
            assert any(part.get("type") == "input_image" for row in sockets[0].sent
                for part in row.get("item", {}).get("content", []))


async def start_client(adapter, experiment, delegation_id, *, offset=100):
    await adapter.handle_event("s", 1, {"type": "session.delegation.created", "offset_ms": offset,
        "delegation": {"id": delegation_id, "target": "client"}})


@pytest.mark.asyncio
async def test_request_scope_keeps_all_sentences_after_previous_delegation(monkeypatch):
    async with opened(monkeypatch, True) as (adapter, experiment, _, _, _, _):
        session = adapter._sessions[("s", 1)]
        adapter._delegation(session, "earlier").offset_ms = 1000
        adapter._delegation(session, "current").offset_ms = 12000
        experiment.fragments[("s", 1)] = [
            {"role": "user", "text": "Old task.", "start_ms": 100, "end_ms": 900},
            {"role": "user", "text": "Research noise reduction.", "start_ms": 3000, "end_ms": 7000},
            {"role": "user", "text": " Tell me when it is ready.", "start_ms": 9000, "end_ms": 11500},
        ]
        scope = experiment.request_context(session, "current")
        assert scope["text"] == "Research noise reduction. Tell me when it is ready."


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [True, False])
async def test_only_verified_saved_preferences_are_confirmed(monkeypatch, verified):
    async with opened(monkeypatch, True) as (adapter, experiment, _, sockets, _, _):
        experiment.fragments[("s", 1)] = [{"role": "user", "text": "Tell me when that task finishes."}]
        calls = 0
        async def ready(_key):
            pass
        async def backend(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"id": "r1", "output": [{"type": "function_call", "name": "set_task_update_policy",
                    "call_id": "preference", "arguments": "{}"}]}
            return reply("r2", "Preference saved." if verified else "The preference could not be saved.",
                         "receipt" if verified else "failure")
        async def tool(*_args):
            return BackendToolResult({"ok": verified, "result": {
                "task_id": "task", "notification_intent": "requested"} if verified else {"error": "unavailable"}})
        monkeypatch.setattr(experiment, "wait_for_context", ready)
        monkeypatch.setattr(experiment, "call_backend", backend)
        monkeypatch.setattr(experiment, "execute_tool", tool)
        await experiment.run(adapter._sessions[("s", 1)], "preference", "r")
        messages = [row for row in sockets[0].sent if row["type"] == "session.commentary.append"]
        # A verified save is confirmed in its receipt's few words; a failure is reported.
        assert [m["content"] for m in messages] == (["Preference saved."] if verified
                                                     else ["The preference could not be saved."])


@pytest.mark.asyncio
async def test_overlapping_delegations_deliver_to_their_own_ids(monkeypatch, record_property):
    async with opened(monkeypatch, True) as (adapter, experiment, _, sockets, _, _):
        experiment.fragments[("s", 1)] = [
            {"role": "user", "text": "Prepare a report.", "start_ms": 0, "end_ms": 90},
            {"role": "user", "text": "Prepare a checklist.", "start_ms": 900, "end_ms": 990},
        ]
        entered = 0
        calls = []

        async def ready(_key):
            pass

        async def backend(config, inputs, previous=None):
            nonlocal entered
            entered += 1
            calls.append(inputs)
            await asyncio.sleep(0)
            return reply(f"response-{entered}", "Which source should I use?", "clarification")

        monkeypatch.setattr(experiment, "wait_for_context", ready)
        monkeypatch.setattr(experiment, "call_backend", backend)
        await start_client(adapter, experiment, "first", offset=100)
        await start_client(adapter, experiment, "second", offset=1000)
        await asyncio.wait_for(asyncio.gather(*list(adapter._sessions[("s", 1)].tool_tasks)), 3)
        delivered = [row["delegation_id"] for row in sockets[0].sent if row["type"] == "session.commentary.append"]
        assert sorted(delivered) == ["first", "second"]
        # Retain actual inputs for manual contract review. Correct response IDs
        # alone do not prove the backend knows which request each job represents.
        assert calls[0][-1]["content"] == "Prepare a report."
        assert calls[1][-1]["content"] == "Prepare a checklist."
        assert calls[0] != calls[1]
        record_property("first_request_offset_ms", 100)
        record_property("second_request_offset_ms", 1000)
        record_property("first_backend_input", json.dumps(calls[0]))
        record_property("second_backend_input", json.dumps(calls[1]))


@pytest.mark.asyncio
async def test_replayed_delegation_starts_one_backend_job(monkeypatch):
    async with opened(monkeypatch, True) as (adapter, experiment, _, _, _, _):
        runs = []

        async def run(*args):
            runs.append(args)

        monkeypatch.setattr(experiment, "run", run)
        await start_client(adapter, experiment, "same")
        await start_client(adapter, experiment, "same")
        await asyncio.gather(*list(adapter._sessions[("s", 1)].tool_tasks))
        assert len(runs) == 1


@pytest.mark.asyncio
async def test_close_cancels_backend_before_new_generation(monkeypatch):
    async with opened(monkeypatch, True) as (adapter, experiment, _, sockets, _, on_event):
        experiment.fragments[("s", 1)] = [{"role": "user", "text": "Prepare a report."}]
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def ready(_key):
            pass

        async def backend(*_args, **_kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(experiment, "wait_for_context", ready)
        monkeypatch.setattr(experiment, "call_backend", backend)
        await start_client(adapter, experiment, "old")
        await asyncio.wait_for(entered.wait(), 3)
        await adapter.close(session_id="s", generation=1, reason="reconnect", emit_event=False)
        assert cancelled.is_set()
        assert not experiment.pending_results
        assert not any(row["type"] == "session.commentary.append" for row in sockets[0].sent)
        await adapter.connect(session_id="s", generation=2, context={}, on_event=on_event, sdp_offer="offer")
        await wait_for_sideband(adapter, ("s", 2))
        assert ("s", 1) not in experiment.fragments
        assert ("s", 2) not in experiment.fragments
        # Old transcript is not accidentally reused. This does not prove the
        # relevant old context has been restored for a terse new follow-up.


@pytest.mark.asyncio
async def test_images_and_confirmed_tool_history_survive_replacement_router(monkeypatch, tmp_path):
    async with opened(monkeypatch, True) as (adapter, experiment, recorder, _, _, _):
        recorder.root = tmp_path
        experiment.history_path = tmp_path / "client-backend-history.json"
        experiment.fragments[("s", 1)] = [{"role": "user", "text": "What colour is the panel?"}]
        image = ContextImage(capture_id="capture", captured_at="2026-11-04T22:00:00+00:00", jpeg=b"\xff\xd8fixture")
        calls = []

        async def ready(_key):
            pass

        async def tool(*_args):
            return BackendToolResult({"ok": True, "result": {"screenshot_attached": True}}, (image,))

        async def backend(config, inputs, previous=None):
            calls.append(inputs)
            if len(calls) == 1:
                return {"id": "r1", "output": [{"type": "function_call", "call_id": "look",
                    "name": "look_at_screen", "arguments": '{"question":"What colour is the panel?"}'}]}
            assert any(part.get("type") == "input_image" and part["image_url"] == image.data_url()
                       for message in inputs for part in message.get("content", []) if isinstance(part, dict))
            return reply("r2", "The panel is blue.", "answer")

        monkeypatch.setattr(experiment, "wait_for_context", ready)
        monkeypatch.setattr(experiment, "execute_tool", tool)
        monkeypatch.setattr(experiment, "call_backend", backend)
        await experiment.run(adapter._sessions[("s", 1)], "screen", "r")
        assert len(calls) == 2
        restored = ClientDelegation(adapter, recorder)
        restored.configs = experiment.configs
        restored.fragments[("s", 1)] = [{"role": "user", "text": "What about the text at the top?"}]
        monkeypatch.setattr(restored, "wait_for_context", ready)
        monkeypatch.setattr(restored, "call_backend", backend)
        await restored.run(adapter._sessions[("s", 1)], "followup", "next")
        assert len(calls) == 3
        assert any(message.get("type") == "function_call_output" for message in calls[-1])



@pytest.mark.asyncio
async def test_close_releases_outstanding_tool_future(monkeypatch):
    async with opened(monkeypatch, True) as (adapter, experiment, _, _, _, _):
        experiment.fragments[("s", 1)] = [{"role": "user", "text": "Check my tasks."}]
        async def ready(_key):
            pass
        async def backend(*_args, **_kwargs):
            return {"id": "r", "output": [{"type": "function_call", "call_id": "waiting",
                "name": "list_tasks", "arguments": "{}"}]}
        monkeypatch.setattr(experiment, "wait_for_context", ready)
        monkeypatch.setattr(experiment, "call_backend", backend)
        await start_client(adapter, experiment, "waiting")
        async def waiting():
            while not experiment.pending_results:
                await asyncio.sleep(0)
        await asyncio.wait_for(waiting(), 3)
        await adapter.close(session_id="s", generation=1, reason="reconnect", emit_event=False)
        assert not experiment.pending_results


@pytest.mark.asyncio
async def test_confirmed_action_is_saved_before_final_inference_can_be_cancelled(monkeypatch, tmp_path):
    async with opened(monkeypatch, True) as (adapter, experiment, recorder, _, _, _):
        recorder.root = tmp_path
        experiment.history_path = tmp_path / "client-backend-history.json"
        experiment.fragments[("s", 1)] = [{"role": "user", "text": "Prepare a report."}]
        final_inference = asyncio.Event()
        calls = 0
        async def ready(_key):
            pass
        async def backend(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {"id": "r1", "output": [{"type": "function_call", "call_id": "admit",
                    "name": "dispatch_task", "arguments": '{"goal":"Prepare a report","intent_id":"report"}'}]}
            final_inference.set()
            await asyncio.Event().wait()
        async def tool(*_args):
            return BackendToolResult({"ok": True, "result": {"accepted": True, "task_id": "confirmed-task"}})
        monkeypatch.setattr(experiment, "wait_for_context", ready)
        monkeypatch.setattr(experiment, "call_backend", backend)
        monkeypatch.setattr(experiment, "execute_tool", tool)
        await start_client(adapter, experiment, "admit")
        await asyncio.wait_for(final_inference.wait(), 3)
        await adapter.close(session_id="s", generation=1, reason="reconnect", emit_event=False)
        restored = ClientDelegation(adapter, recorder)
        outputs = [message for item in restored.history for message in item["messages"]
                   if message.get("type") == "function_call_output"]
        assert json.loads(outputs[0]["output"])["result"]["task_id"] == "confirmed-task"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code", [(401, "invalid_api_key"), (429, "insufficient_quota"), (400, "billing_not_active"), (200, "billing_not_active")])
async def test_router_preserves_provider_errors_for_spending_stop(monkeypatch, status, code):
    from app.selftest.harness import provider_state_failure
    async with opened(monkeypatch, True) as (adapter, experiment, recorder, _, _, _):
        def respond(request):
            return httpx.Response(status, json={"status": "failed", "error": {"code": code, "type": "provider_error"}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            async def shared():
                return client
            monkeypatch.setattr(adapter, "_shared_http_client", shared)
            with pytest.raises(ModelServiceError if status != 200 else RuntimeError):
                await experiment.call_backend(adapter._router_configuration({}), [{"role": "user", "content": "A request"}])
        rows = [{"stream": stream, "event": event} for stream, event in recorder.events]
        assert provider_state_failure({"provider_events": rows})


@pytest.mark.asyncio
async def test_stale_proposal_is_reselected_before_any_action(monkeypatch):
    async with opened(monkeypatch, True) as (adapter, experiment, _, _, _, _):
        session = adapter._sessions[("s", 1)]
        adapter._delegation(session, "printer").offset_ms = 1000
        experiment.fragments[("s", 1)] = [{"role": "user", "text": "Prepare a printer checklist.", "start_ms": 0, "end_ms": 900}]
        calls, actions = [], []
        async def ready(_key):
            pass
        async def backend(config, inputs, previous=None):
            calls.append((inputs, previous))
            if len(calls) == 1:
                experiment.fragments[("s", 1)].append({"role": "user", "text": " Separately research backups.",
                    "start_ms": 2000, "end_ms": 2900})
                adapter._delegation(session, "backups").offset_ms = 3000
            if len(calls) <= 2:
                goal = "Wrong stale proposal" if len(calls) == 1 else "Prepare a printer checklist"
                return {"id": f"r{len(calls)}", "output": [{"type": "function_call", "name": "dispatch_task",
                    "call_id": f"call{len(calls)}", "arguments": json.dumps({"goal": goal, "intent_id": "printer"})}]}
            return reply("r3", "Accepted.", "receipt")
        async def tool(session, delegation_id, response_id, call, config, context_offset):
            actions.append((json.loads(call["arguments"]), context_offset))
            return BackendToolResult({"ok": True, "result": {"accepted": True, "task_id": "printer-task"}})
        monkeypatch.setattr(experiment, "wait_for_context", ready)
        monkeypatch.setattr(experiment, "call_backend", backend)
        monkeypatch.setattr(experiment, "execute_tool", tool)
        await experiment.run(session, "printer", "r")
        assert actions == [({"goal": "Prepare a printer checklist", "intent_id": "printer"}, 2900)]
        assert calls[1][1] is None
        assert calls[1][0][-1]["content"] == "Prepare a printer checklist."


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["suppressed", "empty", "requested", "discretionary", "unknown_pending"])
async def test_private_bookkeeping_does_not_prompt_speech_but_due_facts_still_do(monkeypatch, mode):
    async with opened(monkeypatch, True) as (adapter, experiment, _, sockets, _, _):
        intent = mode if mode in {"suppressed", "requested", "discretionary"} else None
        fact = {"presentation_id": "p", "goal": "Fixture", "notification": {"intent": intent},
                "commentary": mode == "requested"}
        facts = (fact,) if intent else ()
        items = [{"facts": fact}] if intent else ([{"summary": "Pending fact"}] if mode == "unknown_pending" else [])
        context = {"assistant_notes": {"signature": "updated", "text": "Private task notes"},
                   "attention_context": {"items": items, "total_pending": len(items)}}
        await adapter.create_response(session_id="s", generation=1, request_id="update",
            response_kind="task_update", presentation_ids=("p",) if intent else (), facts=facts, context=context)
        appends = [row for row in sockets[0].sent if row["type"] in {"session.thinking.append", "session.commentary.append"}]
        assert bool(appends) == (mode in {"requested", "discretionary", "unknown_pending"})
        assert experiment.application_contexts["provider-1"]["assistant_notes"]["signature"] == "updated"


@pytest.mark.asyncio
async def test_unexecuted_receipt_is_rejected_and_recovered_without_false_speech(monkeypatch):
    async with opened(monkeypatch, True) as (adapter, experiment, _, sockets, _, _):
        experiment.fragments[("s", 1)] = [{"role": "user", "text": "Prepare a website update checklist."}]
        calls, actions = [], []
        async def ready(_key):
            pass
        async def backend(config, inputs, previous=None):
            calls.append(inputs)
            if len(calls) == 1:
                return reply("r1", "Got it.", "receipt")
            if len(calls) == 2:
                assert json.loads(inputs[0]["output"])["ok"] is False
                return {"id": "r2", "output": [{"type": "function_call", "name": "dispatch_task",
                    "call_id": "dispatch", "arguments": '{"goal":"Prepare a website update checklist","intent_id":"checklist"}'}]}
            return reply("r3", "", "receipt")
        async def tool(*args):
            actions.append(args)
            return BackendToolResult({"ok": True, "result": {"accepted": True, "task_id": "checklist"}})
        monkeypatch.setattr(experiment, "wait_for_context", ready)
        monkeypatch.setattr(experiment, "call_backend", backend)
        monkeypatch.setattr(experiment, "execute_tool", tool)
        await experiment.run(adapter._sessions[("s", 1)], "checklist", "r")
        assert len(actions) == 1
        assert not any(row["type"] == "session.commentary.append" for row in sockets[0].sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("retried", [True, False], ids=["retry-resolves", "other-tool-fails"])
async def test_a_failure_resolved_by_retry_does_not_block_the_receipt(monkeypatch, retried):
    # 2026-11-28: continue_task refused a session image, the retry without it was
    # accepted, and every receipt after it was rejected until the round limit.
    async with opened(monkeypatch, True) as (adapter, experiment, _, sockets, _, _):
        experiment.fragments[("s", 1)] = [{"role": "user", "text": "Make the food app look like this."}]
        calls, actions = [], []
        def call(call_id, name):
            return {"id": call_id, "output": [{"type": "function_call", "name": name, "call_id": call_id,
                "arguments": '{"task_reference":"food app","content":"Match the screen"}'}]}
        async def ready(_key):
            pass
        async def backend(config, inputs, previous=None):
            calls.append(inputs)
            if len(calls) == 1:
                return call("first", "continue_task" if retried else "look_at_screen")
            if len(calls) == 2:
                return call("second", "continue_task")
            if len(calls) == 3:
                return reply("r3", "Started on the new look.", "receipt")
            rejection = json.loads(inputs[0]["output"])
            assert rejection["ok"] is False and "look_at_screen: no screen" in rejection["error"]
            return reply("r4", "I started it, but I couldn't see your screen.", "failure")
        async def tool(_session, _delegation, _response, call, *_args):
            actions.append(call["call_id"])
            if call["call_id"] == "first":
                return BackendToolResult({"ok": False, "result": {"error": "no screen" if not retried
                    else "Session images are handed to agent tasks; a workflow takes its own screen context"}})
            return BackendToolResult({"ok": True, "result": {"accepted": True, "task_id": "food"}})
        monkeypatch.setattr(experiment, "wait_for_context", ready)
        monkeypatch.setattr(experiment, "call_backend", backend)
        monkeypatch.setattr(experiment, "execute_tool", tool)
        await experiment.run(adapter._sessions[("s", 1)], "food", "r")
        spoken = [row["content"] for row in sockets[0].sent if row["type"] == "session.commentary.append"]
        assert actions == ["first", "second"]
        assert spoken == (["Started on the new look."] if retried
                          else ["I started it, but I couldn't see your screen."])
        assert len(calls) == (3 if retried else 4)


@pytest.mark.asyncio
async def test_backend_http_requires_an_action_or_explicit_reply(monkeypatch):
    async with opened(monkeypatch, True) as (adapter, experiment, _, _, _, _):
        def respond(request):
            payload = json.loads(request.content)
            assert payload["tool_choice"] == "required"
            assert "never emit an ordinary assistant message" in payload["instructions"]
            assert any(tool["name"] == "finish_delegation" for tool in payload["tools"])
            return httpx.Response(200, json={"status": "completed", **reply("r", "Which document?", "clarification")})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            async def shared():
                return client
            monkeypatch.setattr(adapter, "_shared_http_client", shared)
            await experiment.call_backend(adapter._router_configuration({}), [{"role": "user", "content": "Prepare the document."}])


@pytest.mark.asyncio
async def test_incomplete_provider_response_retains_usage_and_reason_without_accepting_output(monkeypatch):
    async with opened(monkeypatch, True) as (adapter, experiment, recorder, _, _, _):
        def respond(request):
            return httpx.Response(200, json={"id": "partial", "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": {"input_tokens": 120, "output_tokens": 30},
                "output": [{"type": "function_call", "name": "dispatch_task"}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            async def shared():
                return client
            monkeypatch.setattr(adapter, "_shared_http_client", shared)
            with pytest.raises(RuntimeError, match="incomplete: max_output_tokens"):
                await experiment.call_backend(adapter._router_configuration({}), [{"role": "user", "content": "Read the screen"}])
        event = next(event for stream, event in recorder.events if event.get("type") == "responses.incomplete")
        assert event["id"] == "partial"
        assert event["usage"] == {"input_tokens": 120, "output_tokens": 30}
        assert event["incomplete_details"] == {"reason": "max_output_tokens"}


@pytest.mark.asyncio
async def test_normal_runtime_uses_client_wire_config_and_database_scoped_history(monkeypatch):
    from app.services.jarvis.openai_live_adapter import openai_live_adapter
    assert isinstance(openai_live_adapter, ClientDelegatingLiveAdapter)
    async with opened(monkeypatch, True) as (adapter, router, _, _, configs, _):
        assert configs[0]["delegation"] == {"type": "client"}
        assert router.history_path == settings.database_path.parent / "jarvis-live/client-backend-history.json"
        router.remember("confirmed", [{"role": "assistant", "content": "Verified record"}])
        await adapter.shutdown()
        assert adapter._client_delegation is None
        assert adapter.client_delegation.history == [{"identity": "confirmed", "messages": [
            {"role": "assistant", "content": "Verified record"}]}]


@pytest.mark.asyncio
async def test_normal_client_diagnostics_excludes_opaque_provider_content(monkeypatch):
    from app.services.jarvis.client_delegation import ClientTrafficRecorder
    async with opened(monkeypatch, True) as (adapter, _, _, _, _, _):
        received = []
        class Observer:
            def received(self, **kwargs):
                received.append(kwargs)
        adapter.traffic_observer = Observer()
        try:
            ClientTrafficRecorder(adapter).record("client", {"type": "responses.completed", "id": "r",
                "output": [{"type": "reasoning", "encrypted_content": "opaque-test"}],
                "usage": {"input_tokens": 12, "output_tokens": 4}})
        finally:
            adapter.traffic_observer = None
        assert len(received) == 1
        assert received[0]["session_id"] == "s"
        assert received[0]["event"]["event"]["usage"]["input_tokens"] == 12
        assert "opaque-test" not in json.dumps(received)


@pytest.mark.asyncio
async def test_client_tool_delivery_preserves_receipt_without_internal_timings(monkeypatch):
    async with opened(monkeypatch, True) as (adapter, router, _, _, _, _):
        future = asyncio.get_running_loop().create_future()
        router.pending_results[("s", 1, "call")] = future
        result = {"ok": True, "admission_timing": {"private": 1}, "result": {
            "accepted": True, "task_id": "task", "admission_timing": {"private": 2}}}
        await adapter.send_tool_result(session_id="s", generation=1, call_id="call", output=result)
        delivery = future.result()
        assert delivery.output == {"ok": True, "result": {"accepted": True, "task_id": "task"}}
        assert result["result"]["admission_timing"] == {"private": 2}
