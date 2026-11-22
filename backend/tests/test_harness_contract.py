"""Both harnesses must leave the same durable record of the same work.

Each scenario is written once as neutral intent, rendered in each harness's own
native protocol, translated by that adapter and driven through the real worker
and shared runtime. A new harness joins by adding a renderer here.
"""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

from claude_agent_sdk import (AssistantMessage, RateLimitEvent, RateLimitInfo, ResultMessage, SystemMessage,
                              TextBlock, ThinkingBlock, ToolResultBlock, ToolUseBlock, UserMessage)
import pytest
import pytest_asyncio

from app.config import settings
from app.services.agent_task_runtime import agent_task_runtime
from app.services.harness import execution_model, harness, harness_order, route_harnesses
from app.services.harness.claude import (ClaudeHarness, ClaudeSession, Translator, mcp_tool, native_item,
                                         runtime_environment, skill_plugin, usage_report)
from app.services.harness.codex import CodexHarness, translate
from app.services.harness.types import (ActionStarted, AuthUnavailable, ItemCompleted, QuotaReport, Steered,
                                        SubagentItem, TurnEnded)
from app.services.runtime_auth_routes import profile_revision, select_route, task_subscription_denials
from app.services.tasks.service import task_service
from app.services.tasks.worker import TaskWorker


TOOLS = ("task_history", "task_question", "task_finish")
SOURCE = "https://example.com/source"
WORK = [("message", "Looking"), ("reasoning", "Thinking it over"), ("mcp", "task_history"), ("search", "tomato"),
        ("subagent", "Check it"), ("message", "Finished: the result")]
# The turn holds here until a message is steered into it.
PAUSE = ("pause", None)


def usage(tokens: int) -> dict:
    breakdown = {"totalTokens": tokens, "inputTokens": tokens - 1, "cachedInputTokens": 0, "cacheWriteInputTokens": 0,
                 "outputTokens": 1, "reasoningOutputTokens": 0}
    return {"threadId": "thread", "turnId": "turn", "tokenUsage": {"total": breakdown, "last": breakdown}}


def codex_native(steps, *, status="completed", error=None):
    """Steps as App Server notifications."""
    frames = []
    for index, (kind, value) in enumerate(steps):
        item = {"id": f"i{index}"}
        if kind == "pause":
            frames.append(PAUSE)
            continue
        if kind == "message":
            item |= {"type": "agentMessage", "text": value}
        elif kind == "reasoning":
            item |= {"type": "reasoning", "summary": [value]}
        elif kind == "mcp":
            item |= {"type": "mcpToolCall", "tool": value, "server": "jarvis_task", "result": "{}"}
        elif kind == "search":
            item |= {"type": "webSearch", "query": value, "action": {"type": "search", "urls": [SOURCE]}}
        else:
            item |= {"type": "collabAgentToolCall", "prompt": value}
        if kind in {"mcp", "search", "subagent"}:
            frames.append(("item/started", {"item": item}))
        frames.append(("item/completed", {"item": item}))
    frames.append(("thread/tokenUsage/updated", usage(80)))
    frames.append(("turn/completed", {"turn": {"status": status, "error": error}}))
    return frames


def claude_native(steps, *, status="completed", error=None):
    """Steps as SDK messages."""
    def said(block, parent=None, *, failure=None):
        return AssistantMessage(content=[block], model="claude-sonnet-5-5", parent_tool_use_id=parent,
                                error=failure, uuid=f"u{id(block)}")
    def tool(identifier, name, arguments, result):
        return [said(ToolUseBlock(identifier, name, arguments)),
                UserMessage(content=[ToolResultBlock(identifier, result)])]
    frames = [SystemMessage("init", {"tools": []})]
    for index, (kind, value) in enumerate(steps):
        if kind == "pause":
            frames.append(PAUSE)
        elif kind == "message":
            frames.append(said(TextBlock(value)))
        elif kind == "reasoning":
            frames.append(said(ThinkingBlock(value, "signature")))
        elif kind == "mcp":
            frames += tool(f"t{index}", mcp_tool("jarvis_task", value), {}, "{}")
        elif kind == "search":
            frames += tool(f"t{index}", "WebSearch", {"query": value}, f"Links: {SOURCE}")
        else:
            frames += tool(f"t{index}", "Agent", {"prompt": value}, "done")
    frames.append(ResultMessage(subtype="success" if status == "completed" else "error_during_execution",
        duration_ms=1, duration_api_ms=1, is_error=status != "completed", num_turns=1, session_id="thread",
        total_cost_usd=0.01, errors=[error] if error else None,
        terminal_reason="completed" if status != "interrupted" else "aborted_tools",
        model_usage={"claude-sonnet-5-5": {"inputTokens": 79, "outputTokens": 1}}))
    return frames


class FakeSession:
    """A real adapter translator over a scripted native stream."""

    def __init__(self, identifier, frames, request, inventory=None, *, accepts=True):
        self.identifier, self.frames, self.request = identifier, frames, request
        self.events = asyncio.Queue()
        self.thread_id, self.turn_id = "", ""
        self.inventory, self.opened, self.interrupted, self.closed = inventory, {}, False, False
        self.accepts, self.steered, self.rest = accepts, [], []

    async def verify_boundary(self):
        return None

    async def summarize(self, prompt, *, model):
        return "summary"

    async def open_thread(self, *, resume, instructions, model, effort):
        self.opened = {"resume": resume, "model": model, "effort": effort, "instructions": instructions}
        self.thread_id = resume or "thread"
        return self.thread_id

    async def tool_inventory(self):
        return sorted(self.inventory if self.inventory is not None
                      else [f"jarvis_task.{name}" for name in self.request.server.tools])

    async def start_turn(self, prompt, *, effort):
        self.turn_id, self.prompt = "turn", prompt
        self.translator = Translator(thread_id=self.thread_id, allowed=frozenset(
            ["Agent", "WebSearch", "WebFetch", *(mcp_tool("jarvis_task", name) for name in self.request.server.tools)]))
        frames = list(self.frames)
        if PAUSE in frames:
            frames, self.rest = frames[:frames.index(PAUSE)], frames[frames.index(PAUSE) + 1:]
        await self.play(frames)
        return "turn"

    async def steer(self, key, text):
        """Each harness's own acceptance: Codex answers the steer call, Claude echoes the message."""
        self.steered.append(text)
        if self.accepts:
            if self.identifier == "codex":
                self.events.put_nowait(Steered(key))
            else:
                self.translator.steering[text] = key
                await self.play([UserMessage(content=text)])
        rest, self.rest = self.rest, []
        await self.play(rest)

    async def play(self, frames):
        translator = self.translator
        for frame in frames:
            if self.identifier == "codex":
                method, payload = frame
                if method == "turn/completed":
                    self.ended = payload["turn"]
                    continue
                translated = translate(method, payload, thread_id=self.thread_id, turn_id="turn")
            else:
                translated = await self.hooked(frame) + translator.translate(frame)
            for event in translated:
                self.events.put_nowait(event)
        if self.identifier == "codex" and hasattr(self, "ended") and not self.rest:
            self.events.put_nowait(TurnEnded(self.ended["status"], None, self.ended.get("denial")))

    async def hooked(self, frame):
        """What the real pre-tool hook records for this message."""
        started = []
        async def record(item, thread, turn):
            started.append(ActionStarted(item))
        hook = ClaudeSession(SimpleNamespace(on_action_started=record, server=self.request.server,
                                             resolved={"tools": ["native.subagents"], "approved_skills": []}, local_trusted=False))
        if isinstance(frame, AssistantMessage):
            for block in frame.content:
                if isinstance(block, ToolUseBlock):
                    hook.allowed |= {block.name}
                    await hook._before_tool({"tool_name": block.name, "tool_input": block.input}, block.id, None)
        return started

    async def interrupt(self):
        self.interrupted = True

    async def close(self):
        self.closed = True


RENDER = {"codex": codex_native, "claude": claude_native}


@pytest.fixture
def scripted(monkeypatch, tmp_path):
    """Selects one harness and replaces how its host opens, nothing else."""
    def install(identifier, frames, *, inventory=None, refuse=None, accepts=True):
        sessions = []
        monkeypatch.setattr(settings, "task_harness_order", identifier)
        monkeypatch.setattr(settings, "task_command_mode", "trusted")
        monkeypatch.setattr(settings, "openai_api_key", "fixture")
        monkeypatch.setattr(settings, "anthropic_api_key", "fixture")
        monkeypatch.setattr(settings, "codex_profiles_dir", str(tmp_path / "codex"))
        monkeypatch.setattr(settings, "claude_profiles_dir", str(tmp_path / "claude"))
        async def opened(self, request):
            if refuse and self.id == refuse:
                raise AuthUnavailable("subscription_auth_unavailable")
            sessions.append(FakeSession(self.id, frames if callable(frames) is False else frames(self.id), request,
                                        inventory, accepts=accepts))
            return sessions[-1]
        for kind in (CodexHarness, ClaudeHarness):
            monkeypatch.setattr(kind, "open_worker", opened)
            monkeypatch.setattr(kind, "require_runtime", lambda self: None)
        return sessions
    return install


def timeline(detail) -> list:
    """What a reader of the task can tell about the work, free of native identifiers."""
    rows = []
    for event in detail.events:
        item = event.payload_json.get("item") or {}
        if event.event_type.startswith("agent.native.") and event.event_type != "agent.native.event":
            rows.append((event.event_type, item.get("type"), item.get("tool"), item.get("query")))
        elif not event.event_type.startswith("agent.native."):
            rows.append((event.event_type,))
    return rows


@pytest_asyncio.fixture
async def worker():
    active = TaskWorker(runtime=agent_task_runtime)
    assert await active.activate(process_identity="contract-worker")
    return active


async def run_task(worker, key):
    task = await task_service.dispatch(goal="Do the work", origin_surface="test", idempotency_key=key)
    result = await worker.run_once()
    return result, await task_service.get_task(task.task.id)


@pytest.mark.asyncio
async def test_same_work_leaves_the_same_durable_record(scripted, worker):
    from app.db.session import session_scope
    from app.db.tables import TaskAttempt
    records = {}
    for identifier in ("codex", "claude"):
        sessions = scripted(identifier, RENDER[identifier](WORK))
        result, detail = await run_task(worker, key=f"same-{identifier}")
        assert result.status == "completed" and sessions[0].closed
        assert detail.artifacts[0].content_text == "Finished: the result"
        binding = await task_service.latest_native_binding(detail.task.id)
        assert binding.compatibility_json["harness"] == identifier
        assert binding.runtime_version == harness(identifier).runtime_version
        async with session_scope() as session:
            attempt = await session.get(TaskAttempt, detail.attempts[0].id)
        assert attempt.usage_summary_json["total"]["totalTokens"] == 80
        assert attempt.agent_runtime_reference == f"{identifier}:thread:turn"
        records[identifier] = timeline(detail)
    assert records["codex"] == records["claude"]


@pytest.mark.parametrize("identifier", ["codex", "claude"])
@pytest.mark.asyncio
async def test_research_is_provable_from_either_harness(scripted, identifier, worker):
    from app.db.session import session_scope
    from app.services.native_research import is_research_event, validate_research_evidence
    scripted(identifier, RENDER[identifier](WORK))
    _, detail = await run_task(worker, key=f"research-{identifier}")
    event = next(item for item in detail.events if is_research_event(item))
    assert SOURCE in event.payload_json["item"]["action"]["urls"]
    async with session_scope() as session:
        await validate_research_evidence(session, detail.task.id, {"capabilities": ["research.native@1"]},
            {"source_event_sequences": [event.sequence],
             "sources": [{"source_event_sequence": event.sequence, "url": SOURCE, "title": "Source"}]})


@pytest.mark.parametrize("identifier", ["codex", "claude"])
@pytest.mark.asyncio
async def test_an_unexpected_tool_inventory_fails_closed(scripted, identifier, worker):
    scripted(identifier, RENDER[identifier](WORK), inventory=["jarvis_task.shell"])
    result, detail = await run_task(worker, key=f"inventory-{identifier}")
    assert result.status == "failed" and "inventory failed closed" in detail.task.terminal_summary


@pytest.mark.parametrize("identifier", ["codex", "claude"])
@pytest.mark.asyncio
async def test_a_failed_turn_fails_the_task_with_its_reason(scripted, identifier, worker):
    scripted(identifier, RENDER[identifier]([("message", "Partial")], status="failed", error=None))
    result, detail = await run_task(worker, key=f"failed-{identifier}")
    assert result.status == "failed" and "status failed" in detail.task.terminal_summary


@pytest.mark.asyncio
async def test_a_refused_subscription_opens_the_next_route_before_any_turn(scripted, monkeypatch, worker):
    from app.services.runtime_auth_routes import AuthRoute
    sessions = scripted("claude", codex_native(WORK), refuse="claude")
    async def routes(context, *, exclude, unavailable=None):
        if unavailable:
            return AuthRoute("api", unavailable["claude"], harness("codex").worker_api_profile("t"), harness="codex")
        return AuthRoute("subscription", "eligible_subscription_owner", harness("claude").subscription_profile(), harness="claude")
    monkeypatch.setattr("app.services.runtime_auth_routes.worker_route", routes)
    result, detail = await run_task(worker, key="fallback")
    assert result.status == "completed" and [item.identifier for item in sessions] == ["codex"]
    fallback = next(event for event in detail.events if event.event_type == "task.auth.fallback")
    assert fallback.payload_json == {"route": "api", "harness": "codex", "reason": "subscription_auth_unavailable", "before_turn": True}
    assert sessions[0].opened["model"] == settings.codex_task_model


@pytest.mark.asyncio
async def test_a_harness_change_starts_a_new_thread_from_portable_context(scripted, monkeypatch, worker):
    first = scripted("codex", codex_native(WORK))
    _, detail = await run_task(worker, key="handoff")
    assert first[0].opened["resume"] is None
    second = scripted("claude", claude_native(WORK))
    await task_service.continue_task(detail.task.id, content="Now continue", origin="test", idempotency_key="handoff-2")
    assert (await worker.run_once()).status == "completed"
    assert second[0].opened["resume"] is None and "Portable task context" in second[0].prompt
    binding = await task_service.latest_native_binding(detail.task.id)
    assert binding.compatibility_json["harness"] == "claude"


@pytest.mark.parametrize("identifier", ["codex", "claude"])
@pytest.mark.asyncio
async def test_the_same_harness_resumes_its_thread(scripted, identifier, worker):
    sessions = scripted(identifier, RENDER[identifier](WORK))
    _, detail = await run_task(worker, key=f"resume-{identifier}")
    await task_service.continue_task(detail.task.id, content="Again", origin="test", idempotency_key=f"resume-next-{identifier}")
    assert (await worker.run_once()).status == "completed"
    assert sessions[1].opened["resume"] == "thread"


async def started(sessions):
    while not sessions or not getattr(sessions[-1], "prompt", None):
        await asyncio.sleep(0.05)


@pytest.mark.parametrize("identifier", ["codex", "claude"])
@pytest.mark.asyncio
async def test_a_message_reaches_the_running_turn(scripted, identifier, worker):
    from app.db.session import session_scope
    from app.db.tables import TaskExecutionRun, TaskTurn
    sessions = scripted(identifier, RENDER[identifier]([("message", "Looking"), PAUSE, ("message", "Done in metres")]))
    task = await task_service.dispatch(goal="Measure it", origin_surface="test", idempotency_key=f"steer-{identifier}")
    running = asyncio.create_task(worker.run_once())
    await started(sessions)
    admitted = await task_service.continue_task(task.task.id, content="Use metric units", origin="tasks_ui",
                                                idempotency_key=f"steer-message-{identifier}")
    assert (await asyncio.wait_for(running, 10)).status == "completed"
    assert sessions[0].steered == ["Message from the owner while you work: Use metric units"]
    detail = await task_service.get_task(task.task.id)
    steered = next(event for event in detail.events if event.event_type == "task.turn.steered")
    assert steered.payload_json["turn_id"] == admitted.turn.id and steered.payload_json["harness"] == identifier
    assert detail.task.status == "completed" and detail.artifacts[0].content_text.endswith("Done in metres")
    async with session_scope() as session:
        turn = await session.get(TaskTurn, admitted.turn.id)
        assert turn.execution_run_id == task.task.current_run_id
        assert await session.get(TaskExecutionRun, admitted.run.id) is None


@pytest.mark.parametrize("identifier", ["codex", "claude"])
@pytest.mark.asyncio
async def test_a_message_the_turn_never_took_in_becomes_the_next_run(scripted, identifier, worker):
    sessions = scripted(identifier, RENDER[identifier]([PAUSE, ("message", "Done")]), accepts=False)
    task = await task_service.dispatch(goal="Measure it", origin_surface="test", idempotency_key=f"late-{identifier}")
    running = asyncio.create_task(worker.run_once())
    await started(sessions)
    await task_service.continue_task(task.task.id, content="Use metric units", origin="tasks_ui",
                                     idempotency_key=f"late-message-{identifier}")
    assert (await asyncio.wait_for(running, 10)).status == "completed"
    detail = await task_service.get_task(task.task.id)
    assert not any(event.event_type == "task.turn.steered" for event in detail.events)
    assert detail.task.status == "queued"
    sessions = scripted(identifier, RENDER[identifier]([("message", "Done")]))
    assert (await worker.run_once()).status == "completed"
    assert sessions[0].prompt.startswith("Use metric units")


@pytest.mark.parametrize("identifier", ["codex", "claude"])
@pytest.mark.asyncio
async def test_a_message_reaches_a_running_app_build(scripted, identifier, worker, monkeypatch):
    """A remark during an app build (a workflow run, started from its brief) reaches the builder mid-turn."""
    from app.services.tasks.workflows import load_workflow
    monkeypatch.setattr(settings, "task_workflow_allowlist", f"build_app@1:{load_workflow('build_app@1').digest}")
    sessions = scripted(identifier, RENDER[identifier]([("message", "Scaffolding the app"), PAUSE,
                                                        ("message", "Added the retire warning")]))
    task = await task_service.dispatch(goal="Build a new app: running shoes\n- Track mileage per shoe",
        origin_surface="jarvis", idempotency_key=f"build-steer-{identifier}", execution_kind="workflow",
        execution_config={"definition": "build_app@1"}, briefing=True)
    await task_service.update_brief(task.task.id, start=True, idempotency_key=f"build-steer-go-{identifier}")
    running = asyncio.create_task(worker.run_once())
    await started(sessions)
    admitted = await task_service.continue_task(task.task.id, content="Also warn me near the retire mileage",
                                                origin="jarvis", idempotency_key=f"build-steer-msg-{identifier}")
    await asyncio.wait_for(running, 10)
    assert sessions[0].steered == ["Message from the owner while you work: Also warn me near the retire mileage"]
    detail = await task_service.get_task(task.task.id)
    assert [event.payload_json["turn_id"] for event in detail.events
            if event.event_type == "task.turn.steered"] == [admitted.turn.id]
    # The remark joined the build's own run: no second run waits behind it.
    assert [run.status for run in detail.runs if run.status == "pending"] == []
    assert next(turn for turn in detail.turns if turn.id == admitted.turn.id).execution_run_id == detail.runs[0].id


@pytest.mark.asyncio
async def test_a_message_asking_for_its_own_result_waits_for_its_own_run(scripted, worker):
    sessions = scripted("codex", codex_native([PAUSE, ("message", "Done")]))
    task = await task_service.dispatch(goal="Measure it", origin_surface="test", idempotency_key="own-run")
    running = asyncio.create_task(worker.run_once())
    await started(sessions)
    await task_service.continue_task(task.task.id, content="Now a page", origin="tasks_ui", idempotency_key="own-run-2",
                                     execution_config={"tools": {"remove": ["native.research"]}})
    await asyncio.sleep(0.8)
    assert sessions[0].steered == []
    sessions[0].accepts = False
    await sessions[0].steer("nothing", "release the turn")
    assert (await asyncio.wait_for(running, 10)).status == "completed"
    assert (await task_service.get_task(task.task.id)).task.status == "queued"


def fence_subscription(monkeypatch, tmp_path, identifier):
    folder = tmp_path / f"{identifier}-subscription"
    folder.mkdir()
    (folder / harness(identifier).credential_file).write_text("{}")
    monkeypatch.setattr(settings, f"{identifier}_subscription_profile", str(folder))
    monkeypatch.setattr(settings, f"{identifier}_subscription_enabled", True)


async def route(tmp_path, **kwargs):
    return await select_route(owner_kind="worker", owner_id="owner", pid=100, stamp=1000, contained=True,
        api_profile=lambda item: tmp_path / f"{item.id}-api", **kwargs)


@pytest.mark.asyncio
async def test_every_subscription_is_tried_before_any_api_key(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "task_harness_order", "claude,codex")
    monkeypatch.setattr(settings, "anthropic_api_key", "fixture")
    monkeypatch.setattr(settings, "openai_api_key", "fixture")
    fence_subscription(monkeypatch, tmp_path, "claude")
    fence_subscription(monkeypatch, tmp_path, "codex")
    first = await route(tmp_path)
    assert (first.harness, first.route) == ("claude", "subscription")
    second = await route(tmp_path, unavailable={"claude": "subscription_quota_exhausted"})
    assert (second.harness, second.route) == ("codex", "subscription")
    last = await route(tmp_path, unavailable={"claude": "subscription_quota_exhausted", "codex": "subscription_auth_denied"})
    assert (last.harness, last.route, last.reason) == ("claude", "api", "subscription_quota_exhausted")


@pytest.mark.asyncio
async def test_a_reset_quota_window_no_longer_denies_the_subscription(tmp_path, monkeypatch):
    fence_subscription(monkeypatch, tmp_path, "claude")
    task = await task_service.dispatch(goal="Quota", origin_surface="test", idempotency_key="quota-window")
    claude = harness("claude")
    await task_service.record_event(task.task.id, event_type="task.auth.unavailable", idempotency_key="past",
        payload={"reason": "subscription_quota_exhausted", "harness": "claude", "profile_revision": profile_revision(claude), "resets_at": 1})
    assert await task_subscription_denials(task.task.id) == {}
    await task_service.record_event(task.task.id, event_type="task.auth.unavailable", idempotency_key="future",
        payload={"reason": "subscription_quota_exhausted", "harness": "claude", "profile_revision": profile_revision(claude), "resets_at": 4102444800})
    assert await task_subscription_denials(task.task.id) == {"claude": "subscription_quota_exhausted"}


def test_models_belong_to_their_harness(monkeypatch):
    monkeypatch.setattr(settings, "task_harness_order", "claude,codex")
    assert [item.id for item in harness_order()] == ["claude", "codex"]
    assert execution_model({"model": "gpt-5.6-luna"}, harness("claude")) == settings.claude_task_model
    assert execution_model({"model": "claude-opus-5-5"}, harness("claude")) == "claude-opus-5-5"
    explicit = {"model": "claude-opus-5-5", "override_reason": "Harder problem"}
    assert [item.id for item in route_harnesses(explicit)] == ["claude"]
    assert [item.id for item in route_harnesses({"model": settings.codex_task_model})] == ["claude", "codex"]


def test_unknown_harness_order_is_rejected(monkeypatch):
    monkeypatch.setattr(settings, "task_harness_order", "claude,other")
    with pytest.raises(ValueError, match="TASK_HARNESS_ORDER"):
        harness_order()


def translator(*allowed):
    return Translator(thread_id="thread", allowed=frozenset(allowed))


def test_claude_inventory_outside_the_allowlist_fails_closed():
    with pytest.raises(RuntimeError, match="inventory failed closed"):
        translator("WebSearch").translate(SystemMessage("init", {"tools": ["WebSearch", "Bash"]}))


def test_claude_subagent_calls_stay_attributed():
    active = translator()
    active.translate(AssistantMessage(content=[ToolUseBlock("child", mcp_tool("jarvis_task", "task_history"), {})],
                                      model="m", parent_tool_use_id="agent-call"))
    events = active.translate(UserMessage(content=[ToolResultBlock("child", "{}")], parent_tool_use_id="agent-call"))
    item = next(event for event in events if isinstance(event, SubagentItem))
    assert item.thread_id == "agent-call" and item.item["type"] == "mcpToolCall"
    assert not any(isinstance(event, ItemCompleted) for event in events)


def test_claude_exhausted_quota_becomes_a_timed_denial():
    active = translator()
    info = RateLimitInfo(status="rejected", resets_at=1234, rate_limit_type="five_hour",
                         raw={"unifiedWindows": {"five_hour": {"utilization": 1.0}}})
    quota = active.translate(RateLimitEvent(rate_limit_info=info, uuid="u", session_id="thread"))
    assert isinstance(quota[0], QuotaReport) and quota[0].windows == {"five_hour": {"utilization": 1.0}}
    ended = active.translate(ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1,
                                           is_error=True, num_turns=1, session_id="thread"))[-1]
    assert (ended.status, ended.denial, ended.resets_at) == ("failed", "subscription_quota_exhausted", 1234)


@pytest.mark.parametrize("error,denial", [("authentication_failed", "subscription_auth_denied"),
    ("billing_error", "subscription_quota_exhausted"), ("rate_limit", "subscription_rate_limited")])
def test_claude_account_errors_use_the_shared_denials(error, denial):
    active = translator()
    active.translate(AssistantMessage(content=[TextBlock("Nope")], model="m", error=error))
    ended = active.translate(ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                                           is_error=True, num_turns=1, session_id="thread"))[-1]
    assert (ended.status, ended.denial) == ("failed", denial)


def test_claude_interruption_is_not_a_failure():
    ended = translator().translate(ResultMessage(subtype="error_during_execution", duration_ms=1, duration_api_ms=1,
        is_error=True, num_turns=1, session_id="thread", terminal_reason="aborted_tools"))[-1]
    assert ended.status == "interrupted" and ended.error is None


def test_claude_usage_counts_the_helper_models():
    report = usage_report(SimpleNamespace(total_cost_usd=0.02, model_usage={
        "claude-sonnet-5-5": {"inputTokens": 10, "cacheReadInputTokens": 5, "outputTokens": 2},
        "claude-haiku-5-5": {"inputTokens": 40, "outputTokens": 3, "thinkingTokens": 1}}))
    assert report["total"]["inputTokens"] == 50 and report["total"]["cachedInputTokens"] == 5
    assert report["total"]["reasoningOutputTokens"] == 1 and report["cost_usd"] is None


def test_claude_web_fetch_keeps_its_page():
    item = native_item({"id": "t", "name": "WebFetch", "input": {"url": SOURCE}}, "Page text", False)
    assert item["type"] == "webSearch" and item["action"] == {"type": "openPage", "url": SOURCE, "urls": []}


def session_for(tools, *, approved=(), builtin=()):
    calls = []
    async def started(item, thread, turn):
        calls.append(item)
    request = SimpleNamespace(on_action_started=started, resolved={"tools": list(builtin), "approved_skills": list(approved)},
                              server=SimpleNamespace(name="jarvis_task", tools=tools), local_trusted=False)
    return ClaudeSession(request), calls


@pytest.mark.asyncio
async def test_claude_hook_denies_anything_off_the_list_and_records_subagents_first():
    session, calls = session_for(("task_history",), builtin=("native.subagents",))
    denied = await session._before_tool({"tool_name": "Bash", "tool_input": {}}, "t1", None)
    assert denied["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert await session._before_tool({"tool_name": mcp_tool("jarvis_task", "task_history")}, "t2", None) == {}
    assert calls == []
    assert await session._before_tool({"tool_name": "Agent", "tool_input": {"prompt": "Go"}}, "t3", None) == {}
    assert calls == [{"id": "t3", "type": "collabAgentToolCall", "prompt": "Go"}]


def test_claude_runs_with_none_of_the_surrounding_session(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "desktop-token")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://desktop")
    environment = runtime_environment(tmp_path)
    assert environment["CLAUDE_CODE_OAUTH_TOKEN"] == "" and environment["ANTHROPIC_BASE_URL"] == ""
    assert environment["ANTHROPIC_API_KEY"] == "" and environment["CLAUDE_CONFIG_DIR"] == str(tmp_path)
    monkeypatch.setenv("CLAUDE_SUBSCRIPTION_ENABLED", "true")
    assert "CLAUDE_SUBSCRIPTION_ENABLED" not in runtime_environment(tmp_path)


def test_the_long_lived_login_saves_the_token_from_a_terminal_screen_without_printing_it(monkeypatch, tmp_path, capsys):
    from app.services.harness import claude
    token = "sk-ant-oat01-Abc_123-xyz"
    chunks = iter(["\x1b]0;Claude\x07\x1b[?25lSigning in\r\n",
                   f"Your token:\x1b[1C\x1b[38;5;2m{token}\x1b[0m\x1b[3CStore this token securely\r\n"])
    class Terminal:
        def read(self, size):
            try:
                return next(chunks)
            except StopIteration:
                raise EOFError from None
        def terminate(self, force):
            assert force
    env = tmp_path / ".env"
    env.write_text("OTHER=1\n", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "winpty", SimpleNamespace(PtyProcess=SimpleNamespace(spawn=lambda *a, **k: Terminal())))
    monkeypatch.setattr(claude, "cli_path", lambda: tmp_path / "claude.exe")
    monkeypatch.setitem(type(settings).model_config, "env_file", env)
    assert claude.long_lived_login() == 0
    assert env.read_text(encoding="utf-8") == f"OTHER=1\nCLAUDE_OAUTH_TOKEN={token}\n"
    assert token not in capsys.readouterr().out


def test_the_long_lived_token_only_reaches_the_subscription_route(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "claude_oauth_token", "long-lived")
    monkeypatch.setattr(settings, "anthropic_api_key", "api-key")
    subscription = runtime_environment(tmp_path)
    assert subscription["CLAUDE_CODE_OAUTH_TOKEN"] == "long-lived" and subscription["ANTHROPIC_API_KEY"] == ""
    api = runtime_environment(tmp_path, "api")
    assert "long-lived" not in api.values() and api["ANTHROPIC_API_KEY"] == "api-key"


@pytest.mark.asyncio
async def test_the_long_lived_token_lets_owners_work_in_parallel(tmp_path, monkeypatch):
    from sqlalchemy import select
    from app.db.session import session_scope
    from app.db.tables import RuntimeCredentialLease
    monkeypatch.setattr(settings, "task_harness_order", "claude")
    monkeypatch.setattr(settings, "claude_subscription_enabled", True)
    monkeypatch.setattr(settings, "claude_subscription_profile", str(tmp_path / "profile"))
    monkeypatch.setattr(settings, "claude_oauth_token", "long-lived")
    first = await route(tmp_path)
    second = await select_route(owner_kind="background", owner_id="other", pid=101, stamp=1001, contained=True,
        api_profile=lambda item: tmp_path / "api")
    assert first.route == second.route == "subscription"
    async with session_scope() as session:
        assert not (await session.execute(select(RuntimeCredentialLease))).scalars().all()


def test_saving_the_token_replaces_only_its_own_line(tmp_path):
    from app.services.harness.claude import save_token
    env = tmp_path / ".env"
    env.write_text("KEEP=1\nCLAUDE_OAUTH_TOKEN=old\nALSO=2\n", encoding="utf-8")
    save_token(env, "new")
    assert env.read_text(encoding="utf-8") == "KEEP=1\nALSO=2\nCLAUDE_OAUTH_TOKEN=new\n"


def test_a_workers_own_commands_get_no_credentials_and_their_own_home(tmp_path):
    from app.services.harness.claude import runtime_environment
    env = runtime_environment(tmp_path / "profile", "subscription", tmp_path / "scratch")
    # Claude Code strips its own credentials from the commands it runs; Jarvis blanks the rest.
    assert env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    assert env["OPENAI_API_KEY"] == env["CODEX_HOME"] == env["AI_COCKPIT_HOME"] == ""
    assert env["TEMP"] == env["TMP"] == str(tmp_path / "scratch")
    assert "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB" not in runtime_environment(tmp_path / "profile", "subscription")


def test_claude_skills_are_only_the_approved_paths(tmp_path):
    source = tmp_path / "library" / "kept-skill"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("---\nname: kept-skill\ndescription: x\n---\nBody")
    plugin, names = skill_plugin(tmp_path / "scratch", [str(source / "SKILL.md")])
    assert names == ["jarvis-approved:kept-skill"]
    assert (plugin / "skills" / "kept-skill" / "SKILL.md").is_file()
    assert (plugin / ".claude-plugin" / "plugin.json").is_file()


@pytest.mark.parametrize("content,kind,status", [
    ([{"type": "text", "text": "Done"}], "assistant", "terminal"),
    ([{"type": "tool_use", "id": "t"}], "assistant", "uncertain"),
    ([{"type": "tool_result", "tool_use_id": "t"}], "user", "uncertain"),
])
def test_claude_inspection_only_trusts_a_turn_that_ended_in_text(monkeypatch, tmp_path, content, kind, status):
    import claude_agent_sdk
    monkeypatch.setattr(claude_agent_sdk, "get_session_messages",
                        lambda thread: [SimpleNamespace(type=kind, message={"content": content})])
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    observed = harness("claude").inspect_background({"profile": str(tmp_path), "thread_id": "thread", "turn_id": "turn"})
    assert observed == {"type": "inspection", "thread_id": "thread", "turn_id": "turn", "status": status, "turn_statuses": []}


def test_bridge_arguments_survive_a_spawn_that_drops_empty_values(monkeypatch):
    from app.services.agent_task_runtime import task_mcp_arguments
    monkeypatch.setattr(settings, "task_project_roots", "")
    monkeypatch.setattr(settings, "task_workflow_allowlist", "")
    context = SimpleNamespace(task_id="t", execution_run_id="r", attempt_id="a", claim_token="c", workspace_path="w")
    arguments = task_mcp_arguments(context, workflow={"output_schema": "s", "capabilities": []})
    assert all(arguments) and "--project-roots=" in arguments and "--workflow-allowlist=" in arguments


def test_desktop_profiles_are_never_the_jarvis_profile():
    assert harness("claude").desktop_profile() == (Path.home() / ".claude").resolve()
    assert harness("codex").desktop_profile() == (Path.home() / ".codex").resolve()


def test_a_claude_worker_keeps_claude_codes_prompt_and_background_work_does_not(tmp_path):
    """Plan 19: a plain system prompt replaces Claude Code's own; workers append to it instead."""
    from app.services.harness.claude import base_options
    from app.services.harness.types import ToolServer

    server = ToolServer("jarvis_task", sys.executable, (), ("task_finish",))
    worker = base_options(tmp_path, tmp_path, route=None, instructions="Jarvis rules", model="m",
                          server=server, tools=[], claude_code=True)
    assert worker.system_prompt == {"type": "preset", "preset": "claude_code"}
    # From a file, not the command line: an app build's instructions would pass Windows' limit there.
    prompt_file = worker.extra_args["append-system-prompt-file"]
    assert open(prompt_file, encoding="utf-8").read() == "Jarvis rules"
    background = base_options(tmp_path, tmp_path, route=None, instructions="Decide", model="m", server=server, tools=[])
    assert background.system_prompt == "Decide"


def test_core_changes_think_harder_than_other_work():
    from app.services.tasks.workflows import WORKFLOW_EFFORT

    assert WORKFLOW_EFFORT == {"change_core": "high"} and settings.task_reasoning_effort == "medium"
