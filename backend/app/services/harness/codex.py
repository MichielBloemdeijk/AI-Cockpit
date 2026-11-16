"""Codex App Server adapter; SDK shapes stay in `app.services.codex_native`."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from app.config import settings
from app.services.codex_native import (
    CODEX_RUNTIME_PIN,
    TOOLLESS,
    approved_skill_config,
    client_config,
    json_value,
    mcp_tool_inventory,
    message_text,
    read_thread,
    require_pinned_runtime,
    require_sandbox_boundary,
    start_turn,
    subagent_observations,
    verify_native_workload,
    walk_items,
)
from app.services.harness.types import (
    COMPACTION_INSTRUCTIONS,
    ActionStarted,
    AssistantText,
    AuthUnavailable,
    Emit,
    HarnessEvent,
    ItemCompleted,
    ItemStarted,
    Signal,
    Steered,
    SubagentItem,
    ToolServer,
    TurnEnded,
    UsageReport,
    WorkerRequest,
)
from app.services.tasks.worker_tool_policy import native_overrides, sandbox_policy


def provider_denial(error: dict | None) -> str | None:
    """Only the pinned structured protocol classifies a known provider denial."""
    if not isinstance(error, dict):
        return None
    code = error.get("codexErrorInfo") or error.get("codex_error_info")
    return {"unauthorized": "subscription_auth_denied", "usageLimitExceeded": "subscription_quota_exhausted",
        "rateLimitExceeded": "subscription_rate_limited"}.get(code) if isinstance(code, str) else None


def redacted(error: Any) -> str:
    text = json.dumps(error, ensure_ascii=True)
    if settings.openai_api_key:
        text = text.replace(settings.openai_api_key, "[redacted]")
    return text[:1500]


def worker_overrides(request: WorkerRequest) -> list[str]:
    overrides = native_overrides(request.resolved)
    server, scratch = request.server, str(request.scratch)
    overrides.extend((
        f"mcp_servers.{server.name}.command={json.dumps(server.command)}",
        f"mcp_servers.{server.name}.args={json.dumps(list(server.args))}",
        f"mcp_servers.{server.name}.enabled_tools={json.dumps(list(server.tools))}",
        f"mcp_servers.{server.name}.required=true", f"mcp_servers.{server.name}.startup_timeout_sec=10",
        # Test suites, builds and core setup run inside one tool call.
        f"mcp_servers.{server.name}.tool_timeout_sec=1800",
        # A command runs the code of the tree it is in, which is its own home, not the release's.
        'shell_environment_policy.exclude=["OPENAI_API_KEY","CODEX_HOME","AI_COCKPIT_HOME"]',
        f"shell_environment_policy.set.TEMP={json.dumps(scratch)}",
        f"shell_environment_policy.set.TMP={json.dumps(scratch)}",
        f"shell_environment_policy.set.TMPDIR={json.dumps(scratch)}",
        "sandbox_workspace_write.exclude_tmpdir_env_var=true",
        "sandbox_workspace_write.exclude_slash_tmp=true",
        f"sandbox_workspace_write.network_access={str(request.resolved['command_network']).lower()}",
    ))
    overrides.extend(f'mcp_servers.{server.name}.tools.{tool}.approval_mode="approve"' for tool in server.tools)
    if browser := request.browser:
        # Chrome starts on first use; a browser that won't start leaves the worker without one, not stopped.
        overrides.extend((
            f"mcp_servers.{browser.name}.command={json.dumps(browser.command)}",
            f"mcp_servers.{browser.name}.args={json.dumps(list(browser.args))}",
            f"mcp_servers.{browser.name}.enabled_tools={json.dumps(list(browser.tools))}",
            f"mcp_servers.{browser.name}.required=false", f"mcp_servers.{browser.name}.startup_timeout_sec=120",
            f"mcp_servers.{browser.name}.tool_timeout_sec=300"))
        overrides.extend(f'mcp_servers.{browser.name}.tools.{tool}.approval_mode="approve"' for tool in browser.tools)
    overrides.append(f"sandbox_workspace_write.writable_roots={json.dumps([str(root) for root in request.roots])}")
    return overrides


def translate(method: str, payload: Any, *, thread_id: str, turn_id: str) -> list[HarnessEvent]:
    """One App Server notification as neutral events, in the order they must be retained."""
    events: list[HarnessEvent] = []
    if method == "thread/tokenUsage/updated" and isinstance(payload, dict):
        from app.services.orchestration.telemetry import token_usage
        if usage := token_usage(payload, thread_id=thread_id, turn_id=turn_id):
            events.append(UsageReport(usage))
    for item in walk_items(payload):
        if text := message_text(item):
            events.append(AssistantText(text))
        if item.get("id") and method == "item/started" and item.get("type") in {
                "commandExecution", "fileChange", "collabAgentToolCall"}:
            events.append(ActionStarted(item))
        elif item.get("id") and method == "item/started" and item.get("type") in {"mcpToolCall", "webSearch"}:
            events.append(ItemStarted(item))
        if item.get("id") and method.endswith("completed"):
            events.append(ItemCompleted(item, method))
    events.append(Signal(method))
    return events


class CodexSession:
    def __init__(self, client: Any, request: WorkerRequest) -> None:
        self.client, self.request = client, request
        self.events: asyncio.Queue[HarnessEvent | BaseException] = asyncio.Queue()
        self.thread_id = ""
        self.skill_config: dict | None = None
        self.thread: Any = None
        self.handle: Any = None
        self.descendants: set[str] = set()
        self.pump: asyncio.Task | None = None

    async def verify_boundary(self) -> None:
        # M0's host-specific check is an execution gate, not merely a
        # one-time development report.  Probe a disposable work root and
        # refuse to run if read-only, in-root write, or escape behavior
        # differs on this machine/runtime combination.
        if self.request.local_enabled:
            await asyncio.to_thread(require_sandbox_boundary, self.client, self.request.workspace)
            await asyncio.to_thread(verify_native_workload, self.client, self.request.workspace)
        self.skill_config = await asyncio.to_thread(approved_skill_config, self.client,
            self.request.workspace, self.request.resolved)

    async def summarize(self, prompt: str, *, model: str) -> str:
        from openai_codex import ApprovalMode, Codex, Sandbox
        from openai_codex.generated.v2_all import ReasoningEffort
        request = self.request
        compact_client = Codex(client_config(request.profile, workspace=request.workspace, overrides=TOOLLESS,
            client_name="jarvis_task_compactor", client_title="Jarvis Task Compactor"))
        try:
            compact_thread = await asyncio.to_thread(
                compact_client.thread_start,
                model=model, cwd=str(request.workspace), ephemeral=True,
                approval_mode=ApprovalMode.deny_all, sandbox=Sandbox.read_only,
                service_name="jarvis_task_compactor",
                developer_instructions=COMPACTION_INSTRUCTIONS,
            )
            result = await asyncio.to_thread(
                compact_thread.run, prompt, effort=ReasoningEffort.low, sandbox=Sandbox.read_only,
            )
            return str(result.final_response or "")
        finally:
            await asyncio.to_thread(compact_client.close)

    async def open_thread(self, *, resume: str | None, instructions: str, model: str, effort: str) -> str:
        from openai_codex import ApprovalMode, Sandbox
        request = self.request
        sandbox_mode = (Sandbox.full_access if request.local_trusted else Sandbox.workspace_write
                        if request.local_enabled else Sandbox.read_only)
        if resume:
            self.thread = await asyncio.to_thread(
                self.client.thread_resume, resume, include_turns=True, cwd=str(request.workspace), model=model,
                approval_mode=ApprovalMode.deny_all, sandbox=sandbox_mode, config=self.skill_config)
        else:
            self.thread = await asyncio.to_thread(
                self.client.thread_start, model=model, cwd=str(request.workspace),
                approval_mode=ApprovalMode.deny_all, sandbox=sandbox_mode, service_name="jarvis_task_runtime",
                config=self.skill_config, developer_instructions=instructions)
        self.thread_id = self.thread.id
        return self.thread_id

    async def tool_inventory(self) -> list[str]:
        prefix = f"{self.request.server.name}."
        return [tool for tool in await asyncio.to_thread(mcp_tool_inventory, self.client, self.thread_id)
                if tool.startswith(prefix)]

    async def start_turn(self, prompt: str, *, effort: str) -> str:
        request = self.request
        self.handle = await asyncio.to_thread(start_turn, self.thread, prompt, effort=effort,
            policy=sandbox_policy(list(request.roots), local=request.local_enabled, network=request.resolved["command_network"],
                                  trusted=request.local_trusted))
        self.pump = asyncio.create_task(self._pump())
        return self.handle.id

    async def steer(self, key: str, text: str) -> None:
        # The App Server accepts steering only while the turn is still active.
        try:
            await asyncio.to_thread(self.handle.steer, text)
        except Exception:  # noqa: BLE001 - not delivered; it stays waiting for the next run
            return
        self.events.put_nowait(Steered(key))

    async def _pump(self) -> None:
        loop = asyncio.get_running_loop()
        finished = object()
        queue: asyncio.Queue[Any] = asyncio.Queue()

        def consume() -> None:
            try:
                for event in self.handle.stream():
                    loop.call_soon_threadsafe(queue.put_nowait, event)
            except BaseException as exc:  # surfaced in the async owner
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, finished)

        consumer = asyncio.create_task(asyncio.to_thread(consume))
        status, error, denial = "", None, None
        try:
            while True:
                event = await queue.get()
                if event is finished:
                    break
                if isinstance(event, BaseException):
                    raise event
                payload = json_value(event.payload)
                if event.method == "turn/completed" and isinstance(payload, dict):
                    turn = payload.get("turn") or {}
                    status = str(turn.get("status") or "")
                    if turn.get("error"):
                        error = redacted(turn["error"])
                    if status == "failed":
                        denial = provider_denial(turn.get("error"))
                for translated in translate(event.method, payload, thread_id=self.thread_id, turn_id=self.handle.id):
                    self.events.put_nowait(translated)
                    if isinstance(translated, ItemCompleted):
                        self.descendants.update(str(value) for value in translated.item.get("receiverThreadIds", [])
                            if value and value != self.thread_id)
                        if translated.item.get("type") == "collabAgentToolCall":
                            await self._retain_descendants()
            await consumer
            await self._retain_descendants(stop_active=True)
            self.events.put_nowait(TurnEnded(status, error, denial))
        except Exception as exc:  # noqa: BLE001 - the shared runtime classifies it
            self.events.put_nowait(exc)

    async def _retain_descendants(self, *, stop_active: bool = False) -> None:
        for observation in await subagent_observations(self.client, self.thread_id, self.descendants, stop_active=stop_active):
            self.events.put_nowait(SubagentItem(observation["thread_id"], observation["turn_id"], observation["item"]))

    async def interrupt(self) -> None:
        await asyncio.to_thread(self.handle.interrupt)

    async def close(self) -> None:
        if self.pump is not None:
            self.pump.cancel()
            await asyncio.gather(self.pump, return_exceptions=True)
        await asyncio.to_thread(self.client.close)


class CodexHarness:
    id = "codex"
    runtime_version = CODEX_RUNTIME_PIN
    native_sandbox = True
    credential_file = "auth.json"
    inspection_uses_credentials = True

    def require_runtime(self) -> None:
        require_pinned_runtime()

    def subscription_enabled(self) -> bool:
        return settings.codex_subscription_enabled

    def subscription_profile(self) -> Path:
        return settings.codex_subscription_profile_path

    def subscription_ready(self) -> bool:
        return self.credential_path().is_file()

    def subscription_exclusive(self) -> bool:
        return True  # One rotating auth.json must have one refresh owner.

    def credential_path(self) -> Path:
        return self.subscription_profile() / self.credential_file

    def desktop_profile(self) -> Path:
        return (Path.home() / ".codex").resolve()

    def api_key(self) -> str:
        return settings.openai_api_key

    def worker_api_profile(self, task_id: str) -> Path:
        return (settings.codex_profiles_path / task_id).resolve()

    def background_api_profile(self) -> Path:
        return settings.task_orchestration_profile_path

    def default_model(self) -> str:
        return settings.codex_task_model

    def background_model(self) -> str:
        return settings.task_orchestration_model

    def owns_model(self, model: str) -> bool:
        return not model.startswith("claude-")

    def compatibility(self) -> dict[str, Any]:
        return {"windows_backend": settings.task_windows_sandbox if os.name == "nt" else None}

    async def open_worker(self, request: WorkerRequest) -> CodexSession:
        from openai_codex import Codex
        config = client_config(request.profile, workspace=request.workspace, overrides=worker_overrides(request),
                               client_name="jarvis_task_runtime", client_title="Jarvis Task Runtime")
        client = Codex(config)
        try:
            account = await asyncio.to_thread(client.account, refresh_token=False)
            account_type = str((json_value(account).get("account") or {}).get("type") or "")
            if request.route == "subscription" and (account.account is None or account_type != "chatgpt"):
                # No turn has started. Stop the subscription host before the
                # next route opens; native restoration checks the profile.
                raise AuthUnavailable("subscription_auth_unavailable")
            if account.account is None and settings.openai_api_key and request.route == "api":
                await asyncio.to_thread(client.login_api_key, settings.openai_api_key)
                account = await asyncio.to_thread(client.account, refresh_token=False)
            if account.account is None:
                raise RuntimeError("Selected Jarvis authentication route is unavailable")
            account_type = str((json_value(account).get("account") or {}).get("type") or "")
            if request.route == "api" and account_type not in {"apiKey", "apikey"}:
                raise RuntimeError("Selected Jarvis profile has an incompatible authentication type")
        except BaseException:
            await asyncio.to_thread(client.close)
            raise
        return CodexSession(client, request)

    def inspect_background(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Only thread/read: no resume/start, tool server or credential mutation."""
        from openai_codex import Codex
        profile = Path(payload["profile"]).resolve()
        if not (profile / self.credential_file).is_file():
            raise RuntimeError("Dedicated orchestration authentication profile is unavailable")
        with Codex(client_config(profile, client_name="jarvis_orchestration_inspection")) as client:
            return inspect_thread(client, payload)

    def run_background(self, payload: dict[str, Any], instructions: str, prompt: str,
                       server: ToolServer, emit: Emit) -> None:
        from openai_codex import ApprovalMode, Codex, Sandbox
        profile = Path(payload["profile"]).resolve()
        workspace = Path(payload["workspace"]).resolve()
        route = payload.get("auth_route")
        # Only the selected Jarvis profile and already authorized API credential.
        # Desktop authentication is never opened or copied.
        if not (profile / self.credential_file).is_file() and route == "subscription":
            emit({"type": "auth_unavailable", "reason": "subscription_auth_unavailable", "before_turn": True})
            return
        overrides = [
            *TOOLLESS,
            f"mcp_servers.{server.name}.command={json.dumps(server.command)}",
            f"mcp_servers.{server.name}.args={json.dumps(list(server.args))}",
            f"mcp_servers.{server.name}.enabled_tools={json.dumps(list(server.tools))}",
            f"mcp_servers.{server.name}.required=true", f"mcp_servers.{server.name}.startup_timeout_sec=10.0",
        ]
        overrides.extend(f'mcp_servers.{server.name}.tools.{name}.approval_mode="approve"' for name in server.tools)
        client = Codex(client_config(profile, workspace=workspace, overrides=overrides,
                                     client_name="jarvis_orchestration", client_title="Jarvis background decisions"))
        try:
            account = json_value(client.account(refresh_token=False))
            if not account.get("account") and route == "api":
                if settings.openai_api_key:
                    client.login_api_key(settings.openai_api_key)
                    account = json_value(client.account(refresh_token=False))
            account_type = (account.get("account") or {}).get("type")
            expected = {"chatgpt"} if route == "subscription" else {"apiKey", "apikey"}
            if account_type not in expected:
                if route == "subscription":
                    emit({"type": "auth_unavailable", "reason": "subscription_auth_unavailable", "before_turn": True})
                    return
                raise RuntimeError("Selected orchestration profile has an incompatible authentication type")
            thread = client.thread_start(
                model=payload["model"], cwd=str(workspace), approval_mode=ApprovalMode.deny_all,
                sandbox=Sandbox.read_only, service_name="jarvis_orchestration",
                developer_instructions=instructions,
            )
            actual = mcp_tool_inventory(client, thread.id)
            if actual != sorted(f"{server.name}.{name}" for name in server.tools):
                raise RuntimeError("Orchestration MCP inventory differs from the exact allowlist")
            emit({"type": "connected", "thread_id": thread.id, "tools": actual})
            turn = thread.turn(prompt, effort=payload["effort"], sandbox=Sandbox.read_only)
            emit({"type": "binding", "thread_id": thread.id, "turn_id": turn.id})
            completed: dict | None = None
            messages: list[str] = []
            for event in turn.stream():
                converted = json_value(event.payload)
                if event.method == "turn/completed":
                    completed = converted.get("turn") or {}
                if event.method == "item/completed":
                    messages.extend(text for item in walk_items(converted) if (text := message_text(item)))
                if event.method == "thread/tokenUsage/updated":
                    from app.services.orchestration.telemetry import token_usage
                    if usage := token_usage(converted, thread_id=thread.id, turn_id=turn.id):
                        emit({"type": "usage", "usage": usage})
                # Persist original structured events through the supervised parent;
                # no credentials are included in this protocol.
                emit({"type": "event", "event_type": str(event.method), "payload": converted})
            if not completed or completed.get("status") != "completed":
                if route == "subscription" and completed and completed.get("status") == "failed":
                    if reason := provider_denial(completed.get("error")):
                        emit({"type": "auth_unavailable", "reason": reason, "before_turn": False, "turn_id": turn.id})
                raise RuntimeError(json.dumps((completed or {}).get("error") or completed or "Uncertain native turn outcome"))
            emit({"type": "result", "status": "completed", "reason": "\n".join(messages)[-2000:]})
        finally:
            client.close()


def inspect_thread(client: Any, payload: dict) -> dict:
    response = read_thread(client, payload["thread_id"])
    thread = response.get("thread") or {}
    if thread.get("id") != payload["thread_id"]:
        raise ValueError("Stored thread identity mismatch")
    turns = thread.get("turns")
    if not isinstance(turns, list):
        raise ValueError("Stored thread history is unavailable")
    turn_id = payload.get("turn_id")
    selected = [turn for turn in turns if turn.get("id") == turn_id] if turn_id else turns
    statuses = [turn.get("status") for turn in selected]
    terminal = {"completed", "failed", "interrupted"}
    known = (not turn_id or len(selected) == 1) and all(status in terminal for status in statuses)
    return {"type": "inspection", "thread_id": thread["id"], "turn_id": turn_id,
            "status": "terminal" if known else "uncertain", "turn_statuses": statuses[-10:]}


codex_harness = CodexHarness()
