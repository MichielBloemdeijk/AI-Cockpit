"""Claude Agent SDK adapter over the pinned bundled Claude Code CLI."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
from typing import Any
from uuid import uuid4

from app.config import settings
from app.services.harness.types import (
    COMPACTION_INSTRUCTIONS,
    AssistantText,
    AuthUnavailable,
    Emit,
    HarnessEvent,
    ItemCompleted,
    ItemStarted,
    QuotaReport,
    Signal,
    Steered,
    SubagentItem,
    ToolServer,
    TurnEnded,
    UsageReport,
    WorkerRequest,
)


CLAUDE_RUNTIME_PIN = "0.2.178"
SKILL_PLUGIN = "jarvis-approved"
TERMINAL_SEQUENCE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]|\x1b[=>]")
_URL = re.compile(r"https?://[^\s\"'\)\]\\>,]+")
_DENIALS = {"authentication_failed": "subscription_auth_denied", "billing_error": "subscription_quota_exhausted",
            "rate_limit": "subscription_rate_limited"}


def mcp_tool(server: str, tool: str) -> str:
    return f"mcp__{server}__{tool}"


def plain(value: Any) -> Any:
    """SDK dataclasses as plain JSON values."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: plain(getattr(value, field.name)) for field in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value if isinstance(value, (str, int, float, bool, type(None))) else str(value)


def cli_path() -> Path:
    import claude_agent_sdk
    return Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")


def runtime_environment(profile: Path, route: str | None = "subscription",
                        scratch: Path | None = None) -> dict[str, str]:
    """Nothing from a surrounding Claude session or the owner's own setup reaches the CLI."""
    inherited = {key: "" for key in os.environ if key.startswith(("CLAUDE", "ANTHROPIC"))
                 and key.lower() not in type(settings).model_fields}  # Jarvis's own settings reach its tool bridge.
    token = {"CLAUDE_CODE_OAUTH_TOKEN": settings.claude_oauth_token} if route == "subscription" and settings.claude_oauth_token else {}
    commands = {} if scratch is None else {
        # The worker's own commands get no credential and run the code of the tree they are in,
        # which is its own home, not the release's (empty means unset to config.py).
        "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1", "AI_COCKPIT_HOME": "", "OPENAI_API_KEY": "", "CODEX_HOME": "",
        "CLAUDE_CODE_USE_POWERSHELL_TOOL": "1",
        "TEMP": str(scratch), "TMP": str(scratch), "TMPDIR": str(scratch)}
    return inherited | token | commands | {"CLAUDE_CONFIG_DIR": str(profile),
                                "ANTHROPIC_API_KEY": settings.anthropic_api_key if route == "api" else "",
                                # Test suites, builds and core setup run inside one tool call.
                                "MCP_TOOL_TIMEOUT": "1800000"}


def account_status(profile: Path) -> dict[str, Any]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE", "ANTHROPIC"))}
    finished = subprocess.run([str(cli_path()), "auth", "status"], capture_output=True, timeout=20,
        env=environment | {"CLAUDE_CONFIG_DIR": str(profile)},
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        return json.loads(finished.stdout)
    except ValueError:
        return {}


def login(profile: Path) -> int:
    """Anthropic's own browser sign-in into the dedicated Jarvis profile."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE", "ANTHROPIC"))}
    subprocess.run([str(cli_path()), "auth", "login", "--claudeai"], check=False,
                   env=environment | {"CLAUDE_CONFIG_DIR": str(profile)})
    status = account_status(profile)
    print(json.dumps({"success": bool(status.get("loggedIn")), "profile": str(profile),
                      "plan": status.get("subscriptionType"), "expires": status.get("loginExpiresAt")}), flush=True)
    return 0 if status.get("loggedIn") else 1


def save_token(path: Path, token: str) -> None:
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not line.startswith("CLAUDE_OAUTH_TOKEN=")]
    path.write_text("\n".join([*lines, f"CLAUDE_OAUTH_TOKEN={token}"]) + "\n", encoding="utf-8")


def find_token(screen: str) -> str | None:
    found = re.search(r"sk-ant-oat[A-Za-z0-9_-]+", TERMINAL_SEQUENCE.sub(" ", screen))
    return found.group(0) if found else None


def long_lived_login() -> int:
    """Anthropic's sign-in for a one-year token, saved to .env and never printed."""
    from winpty import PtyProcess  # type: ignore[import-untyped]  # setup-token only signs in on a real terminal.

    environment = {key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE", "ANTHROPIC"))}
    terminal = PtyProcess.spawn([str(cli_path()), "setup-token"], env=environment,
                                dimensions=(50, 400))  # Wide enough that the token never wraps.
    received: list[str] = []

    def pump() -> None:
        with contextlib.suppress(EOFError):
            while True:
                received.append(terminal.read(65536))

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    seen, token = -1, None
    for _ in range(1800):  # An hour to approve; the CLI waits for a keypress after showing the token.
        reader.join(2)
        token = find_token("".join(received))
        if not reader.is_alive() or (token and len(received) == seen):
            break
        seen = len(received)
    terminal.terminate(force=True)
    if token is None:
        print(json.dumps({"success": False}), flush=True)
        return 1
    save_token(Path(str(type(settings).model_config["env_file"])), token)
    print(json.dumps({"success": True, "saved_as": "CLAUDE_OAUTH_TOKEN"}), flush=True)
    return 0


def require_account(route: str, profile: Path) -> None:
    if route == "api":
        if not settings.anthropic_api_key:
            raise RuntimeError("Selected Jarvis authentication route is unavailable")
        return
    if settings.claude_oauth_token:
        return  # The token has no local status; a refused turn reports the denial.
    status = account_status(profile)
    if not status.get("loggedIn") or status.get("authMethod") != "claude.ai":
        raise AuthUnavailable("subscription_auth_unavailable")


# Claude Code's own file, search and shell tools; in trusted mode a worker has them (plan 18).
LOCAL_TOOLS = ["Read", "Glob", "Grep", "Edit", "Write", "NotebookEdit", "Bash", "PowerShell"]
# The path argument of each file tool, checked against the access policy before it runs.
PATH_ARGUMENTS = {"Read": "file_path", "Edit": "file_path", "Write": "file_path", "NotebookEdit": "notebook_path",
                  "Glob": "path", "Grep": "path"}
WRITE_TOOLS = frozenset({"Edit", "Write", "NotebookEdit"})


def deny(reason: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def builtin_tools(resolved: dict[str, Any], *, local: bool = False) -> list[str]:
    selected = set(resolved["tools"])
    tools = list(LOCAL_TOOLS) if local and "native.local" in selected else []
    if "native.research" in selected:
        tools += ["WebSearch", "WebFetch"]
    if "native.subagents" in selected:
        tools += ["Agent"]
    if "native.skills" in selected and resolved["approved_skills"]:
        tools += ["Skill"]
    return tools


def skill_plugin(root: Path, approved: list[str]) -> tuple[Path, list[str]]:
    """Approved skills are named by path; the SDK enables them by plugin name."""
    plugin = root / "jarvis-skills"
    shutil.rmtree(plugin, ignore_errors=True)
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(
        {"name": SKILL_PLUGIN, "version": "1.0.0", "description": "Skills the owner approved for Jarvis workers"}), encoding="utf-8")
    names = []
    for path in approved:
        source = Path(path).parent
        shutil.copytree(source, plugin / "skills" / source.name)
        names.append(f"{SKILL_PLUGIN}:{source.name}")
    return plugin, names


def result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return json.dumps(plain(content))


def native_item(use: dict[str, Any], content: Any, failed: bool | None) -> dict[str, Any]:
    """A finished Claude tool call in the stored item vocabulary."""
    name, text = use["name"], result_text(content)
    base = {"id": use["id"], "status": "failed" if failed else "completed"}
    if name.startswith("mcp__"):
        _, server, tool = name.split("__", 2)
        return base | {"type": "mcpToolCall", "server": server, "tool": tool, "arguments": use["input"], "result": text}
    if name in {"WebSearch", "WebFetch"}:
        urls = list(dict.fromkeys(_URL.findall(text)))[:20]
        action = ({"type": "search", "query": use["input"].get("query"), "urls": urls} if name == "WebSearch"
                  else {"type": "openPage", "url": use["input"].get("url"), "urls": urls})
        return base | {"type": "webSearch", "query": use["input"].get("query") or use["input"].get("url"), "action": action}
    if name in {"Agent", "Task"}:
        return base | {"type": "collabAgentToolCall", "prompt": str(use["input"].get("prompt")), "result": text}
    return base | {"type": "skill" if name == "Skill" else "toolCall", "tool": name, "arguments": use["input"], "result": text}


def started_item(use: dict[str, Any]) -> dict[str, Any]:
    """A Claude tool call that just began, in the stored item vocabulary."""
    item = native_item(use, "", None) | {"status": "inProgress"}
    item.pop("result", None)
    return item


def user_text(content: Any) -> str:
    """The text of an echoed user message; tool results have none."""
    if isinstance(content, str):
        return content
    return "".join(str(getattr(block, "text", "")) for block in content
                   if type(block).__name__ == "TextBlock")


def usage_report(result: Any) -> dict[str, Any] | None:
    """Whole-tree usage, including the helper models a search runs on."""
    models = result.model_usage or {}
    if not models:
        return None
    fields = {"inputTokens": "inputTokens", "cachedInputTokens": "cacheReadInputTokens",
              "cacheWriteInputTokens": "cacheCreationInputTokens", "outputTokens": "outputTokens",
              "reasoningOutputTokens": "thinkingTokens"}
    total = {name: sum(int(usage.get(source) or 0) for usage in models.values()) for name, source in fields.items()}
    total["totalTokens"] = total["inputTokens"] + total["cachedInputTokens"] + total["cacheWriteInputTokens"] + total["outputTokens"]
    return {"total": total, "last": total, "models": sorted(models), "list_price_estimate_usd": result.total_cost_usd,
            "cost_usd": None, "cost_status": "provider_cost_unavailable"}


class Translator:
    """SDK messages as neutral events; fails closed on an unexpected tool inventory."""

    def __init__(self, *, thread_id: str, allowed: frozenset[str]) -> None:
        self.thread_id, self.allowed = thread_id, allowed
        self.uses: dict[str, dict[str, Any]] = {}
        self.denial: str | None = None
        self.resets_at: int | None = None
        # Messages sent into the running turn, by text; the CLI echoes each one as it takes it in.
        self.steering: dict[str, str] = {}

    def _item(self, item: dict[str, Any], parent: str | None) -> HarnessEvent:
        return SubagentItem(parent, None, item) if parent else ItemCompleted(item)

    def translate(self, message: Any) -> list[HarnessEvent]:
        from claude_agent_sdk import (AssistantMessage, RateLimitEvent, ResultMessage, SystemMessage, TextBlock,
                                      ThinkingBlock, ToolResultBlock, ToolUseBlock, UserMessage)
        events: list[HarnessEvent] = []
        if isinstance(message, SystemMessage):
            if message.subtype == "init" and not set(message.data.get("tools") or []) <= self.allowed:
                raise RuntimeError(f"Claude tool inventory failed closed: {message.data.get('tools')}")
        elif isinstance(message, RateLimitEvent):
            info = message.rate_limit_info
            events.append(QuotaReport(info.status, info.raw.get("unifiedWindows") or {
                str(info.rate_limit_type): {"status": info.status, "utilization": info.utilization, "resetsAt": info.resets_at}}))
            if info.status == "rejected":
                self.denial, self.resets_at = "subscription_quota_exhausted", info.resets_at
        elif isinstance(message, AssistantMessage):
            parent = message.parent_tool_use_id
            if message.error in _DENIALS:
                self.denial = self.denial or _DENIALS[message.error]
            for index, block in enumerate(message.content):
                identity = f"{message.uuid or message.message_id}:{index}"
                if isinstance(block, ToolUseBlock):
                    self.uses[block.id] = {"id": block.id, "name": block.name, "input": block.input, "parent": parent}
                    # Subagents already have a durable start from the pre-tool hook.
                    if parent is None and block.name not in {"Agent", "Task"}:
                        events.append(ItemStarted(started_item(self.uses[block.id])))
                elif isinstance(block, ThinkingBlock) and block.thinking.strip():
                    events.append(self._item({"type": "reasoning", "id": identity, "summary": [block.thinking]}, parent))
                elif isinstance(block, TextBlock) and block.text.strip():
                    if parent is None:
                        events.append(AssistantText(block.text.strip()))
                    events.append(self._item({"type": "agentMessage", "id": identity, "text": block.text.strip()}, parent))
        elif isinstance(message, UserMessage) and (key := self.steering.pop(user_text(message.content), None)):
            events.append(Steered(key))
        elif isinstance(message, UserMessage) and isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock) and block.tool_use_id in self.uses:
                    use = self.uses.pop(block.tool_use_id)
                    events.append(self._item(native_item(use, block.content, block.is_error),
                                             use["parent"] or message.parent_tool_use_id))
        elif isinstance(message, ResultMessage):
            if usage := usage_report(message):
                events.append(UsageReport(usage))
            status = ("interrupted" if str(message.terminal_reason or "").startswith("aborted")
                      else "failed" if message.is_error else "completed")
            error = None if status != "failed" else json.dumps(
                {"subtype": message.subtype, "status": message.api_error_status,
                 "errors": message.errors, "result": message.result}, ensure_ascii=True)[:1500]
            events.append(Signal(f"claude/{type(message).__name__}"))
            events.append(TurnEnded(status, error, self.denial if status == "failed" else None, self.resets_at))
            return events
        events.append(Signal(f"claude/{type(message).__name__}"))
        return events


# Jarvis's worker instructions, appended to Claude Code's own system prompt from a file (plan 19).
INSTRUCTIONS_FILE = ".jarvis-instructions.md"


def base_options(profile: Path, workspace: Path, *, route: str | None, instructions: str, model: str,
                 server: ToolServer, tools: list[str], thinking: bool = True, scratch: Path | None = None,
                 browser: ToolServer | None = None, claude_code: bool = False, **extra: Any) -> Any:
    """claude_code keeps Claude Code's own system prompt (its way of working through a task) and appends
    Jarvis's instructions; without it the instructions replace that prompt (plan 19).

    The appended instructions go in a file: an app build's run to about 27,000 characters, and with the
    tool servers on the same command line that passes Windows' 32,767-character limit, which the CLI
    reports as "Claude Code not found"."""
    from claude_agent_sdk import ClaudeAgentOptions
    servers = [server] + ([browser] if browser else [])
    system_prompt: Any = instructions
    if claude_code:
        prompt_file = workspace / INSTRUCTIONS_FILE
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(instructions, encoding="utf-8")
        system_prompt = {"type": "preset", "preset": "claude_code"}
        extra["extra_args"] = {**extra.get("extra_args", {}), "append-system-prompt-file": str(prompt_file)}
    return ClaudeAgentOptions(
        tools=tools, allowed_tools=tools + [mcp_tool(item.name, tool) for item in servers for tool in item.tools],
        permission_mode="dontAsk", setting_sources=[], strict_mcp_config=True,
        mcp_servers={item.name: {"type": "stdio", "command": item.command, "args": list(item.args)} for item in servers},
        system_prompt=system_prompt, model=model, cwd=str(workspace),
        env=runtime_environment(profile, route, scratch),
        thinking={"type": "adaptive", "display": "summarized"} if thinking else None, **extra)


async def server_inventory(client: Any, server: str) -> list[str]:
    """The MCP tools a session exposes once its required server has connected."""
    for _ in range(100):
        status = next(entry for entry in (await client.get_mcp_status())["mcpServers"] if entry["name"] == server)
        if status["status"] != "pending":
            break
        await asyncio.sleep(0.1)
    if status["status"] != "connected":
        raise RuntimeError(f"Tool server {server} did not connect: {status['status']} {status.get('error') or ''}".strip())
    return sorted(f"{server}.{tool['name']}" for tool in status.get("tools") or [])


class ClaudeSession:
    def __init__(self, request: WorkerRequest) -> None:
        self.request = request
        self.events: asyncio.Queue[HarnessEvent | BaseException] = asyncio.Queue()
        self.thread_id = ""
        self.turn_id = ""
        self.client: Any = None
        self.pump: asyncio.Task | None = None
        self.translator: Translator | None = None
        self.builtin = builtin_tools(request.resolved, local=request.local_trusted)
        browser = getattr(request, "browser", None)
        self.allowed = frozenset(self.builtin + [mcp_tool(request.server.name, tool) for tool in request.server.tools]
                                 + ([mcp_tool(browser.name, tool) for tool in browser.tools] if browser else [])
                                 + (["Task"] if "Agent" in self.builtin else []))

    async def verify_boundary(self) -> None:
        return None

    async def summarize(self, prompt: str, *, model: str) -> str:
        from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query
        request = self.request
        options = ClaudeAgentOptions(tools=[], setting_sources=[], strict_mcp_config=True, permission_mode="dontAsk",
            system_prompt=COMPACTION_INSTRUCTIONS, model=model, effort="low", cwd=str(request.workspace),
            env=runtime_environment(request.profile, request.route), extra_args={"no-session-persistence": None})
        text = ""
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, ResultMessage):
                text = message.result or ""
        return text

    async def _before_tool(self, data: Any, tool_use_id: str | None, _context: Any) -> Any:
        # The hook awaits here, so an allowlist miss never runs and a started
        # action is durable before the CLI executes it.
        name = str(data.get("tool_name"))
        if name not in self.allowed:
            return deny("Tool is not allowlisted")
        if name in PATH_ARGUMENTS and (reason := self._path_denied(name, data.get("tool_input") or {})):
            return deny(reason)
        if name in {"Agent", "Task"}:
            await self.request.on_action_started({"id": tool_use_id, "type": "collabAgentToolCall",
                "prompt": str((data.get("tool_input") or {}).get("prompt"))}, self.thread_id, self.turn_id)
        return {}

    def _path_denied(self, name: str, arguments: dict[str, Any]) -> str | None:
        from app.services.tasks.worker_access import denied
        raw = arguments.get(PATH_ARGUMENTS[name])
        if not raw:
            return None
        path = Path(str(raw))
        return denied(path if path.is_absolute() else self.request.workspace / path, write=name in WRITE_TOOLS)

    async def open_thread(self, *, resume: str | None, instructions: str, model: str, effort: str) -> str:
        from claude_agent_sdk import ClaudeSDKClient, HookMatcher
        request = self.request
        plugins: list[Any] = []
        skills: list[str] = []
        if "Skill" in self.builtin:
            plugin, skills = skill_plugin(request.scratch, list(request.resolved["approved_skills"]))
            plugins = [{"type": "local", "path": str(plugin)}]
        self.thread_id = resume or str(uuid4())
        self.client = ClaudeSDKClient(options=base_options(request.profile, request.workspace, route=request.route,
            instructions=instructions, model=model, server=request.server, tools=self.builtin, effort=effort,
            claude_code=True,
            scratch=request.scratch if request.local_trusted else None, browser=request.browser,
            plugins=plugins, skills=skills, forward_subagent_text=True,
            # Echoes each user message as the CLI takes it in: proof a steering message arrived.
            extra_args={"replay-user-messages": None},
            hooks={"PreToolUse": [HookMatcher(hooks=[self._before_tool])]},
            resume=resume, session_id=None if resume else self.thread_id))
        await self.client.connect()
        return self.thread_id

    async def tool_inventory(self) -> list[str]:
        return await server_inventory(self.client, self.request.server.name)

    async def start_turn(self, prompt: str, *, effort: str) -> str:
        self.turn_id = str(uuid4())
        self.translator = Translator(thread_id=self.thread_id, allowed=self.allowed)
        await self.client.query(prompt)
        self.pump = asyncio.create_task(self._pump())
        return self.turn_id

    async def steer(self, key: str, text: str) -> None:
        # The CLI queues a message sent during a turn into it, at the next step.
        if self.translator is None:
            raise RuntimeError("No turn is running")
        self.translator.steering[text] = key
        await self.client.query(text)

    async def _pump(self) -> None:
        translator = self.translator
        assert translator is not None
        try:
            ended = False
            async for message in self.client.receive_response():
                for event in translator.translate(message):
                    self.events.put_nowait(event)
                    ended = ended or isinstance(event, TurnEnded)
            if not ended:
                self.events.put_nowait(TurnEnded("", "The harness stream ended without a result"))
        except Exception as exc:  # noqa: BLE001 - the shared runtime classifies it
            self.events.put_nowait(exc)

    async def interrupt(self) -> None:
        await self.client.interrupt()

    async def close(self) -> None:
        if self.pump is not None:
            self.pump.cancel()
            await asyncio.gather(self.pump, return_exceptions=True)
        if self.client is not None:
            await self.client.disconnect()


class ClaudeHarness:
    id = "claude"
    runtime_version = CLAUDE_RUNTIME_PIN
    native_sandbox = False  # Claude Code runs commands unsandboxed on native Windows.
    credential_file = ".credentials.json"
    inspection_uses_credentials = False

    def require_runtime(self) -> None:
        import importlib.metadata
        if importlib.metadata.version("claude-agent-sdk") != CLAUDE_RUNTIME_PIN:
            raise RuntimeError(f"Claude Agent SDK must be pinned to {CLAUDE_RUNTIME_PIN}")

    def subscription_enabled(self) -> bool:
        return settings.claude_subscription_enabled

    def subscription_profile(self) -> Path:
        return settings.claude_subscription_profile_path

    def subscription_ready(self) -> bool:
        return bool(settings.claude_oauth_token) or self.credential_path().is_file()

    def subscription_exclusive(self) -> bool:
        return not settings.claude_oauth_token  # A static token has nothing to refresh.

    def credential_path(self) -> Path:
        if settings.claude_oauth_token:
            return Path(str(type(settings).model_config["env_file"]))
        return self.subscription_profile() / self.credential_file

    def desktop_profile(self) -> Path:
        return (Path.home() / ".claude").resolve()

    def api_key(self) -> str:
        return settings.anthropic_api_key

    def worker_api_profile(self, task_id: str) -> Path:
        return (settings.claude_profiles_path / task_id).resolve()

    def background_api_profile(self) -> Path:
        return settings.claude_orchestration_profile_path

    def default_model(self) -> str:
        return settings.claude_task_model

    def background_model(self) -> str:
        return settings.claude_orchestration_model

    def owns_model(self, model: str) -> bool:
        return model.startswith("claude-")

    def compatibility(self) -> dict[str, Any]:
        return {}

    async def open_worker(self, request: WorkerRequest) -> ClaudeSession:
        if request.local_enabled:
            raise RuntimeError("Claude has no native command sandbox on this host")
        await asyncio.to_thread(require_account, request.route, request.profile)
        return ClaudeSession(request)

    def inspect_background(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Reads the stored transcript only; a turn is terminal when it ended in text."""
        from claude_agent_sdk import get_session_messages
        os.environ["CLAUDE_CONFIG_DIR"] = str(Path(payload["profile"]).resolve())
        messages = get_session_messages(payload["thread_id"])
        if not messages:
            raise ValueError("Stored thread history is unavailable")
        content = (messages[-1].message or {}).get("content")
        blocks = [block.get("type") for block in content if isinstance(block, dict)] if isinstance(content, list) else ["text"]
        terminal = messages[-1].type == "assistant" and "tool_use" not in blocks
        return {"type": "inspection", "thread_id": payload["thread_id"], "turn_id": payload.get("turn_id"),
                "status": "terminal" if terminal else "uncertain", "turn_statuses": []}

    def run_background(self, payload: dict[str, Any], instructions: str, prompt: str,
                       server: ToolServer, emit: Emit) -> None:
        asyncio.run(self._background(payload, instructions, prompt, server, emit))

    async def _background(self, payload: dict[str, Any], instructions: str, prompt: str,
                          server: ToolServer, emit: Emit) -> None:
        from claude_agent_sdk import ClaudeSDKClient
        profile = Path(payload["profile"]).resolve()
        workspace = Path(payload["workspace"]).resolve()
        route = payload.get("auth_route")
        try:
            await asyncio.to_thread(require_account, str(route), profile)
        except AuthUnavailable as unavailable:
            emit({"type": "auth_unavailable", "reason": unavailable.reason, "before_turn": True})
            return
        thread_id, turn_id = str(uuid4()), str(uuid4())
        client = ClaudeSDKClient(options=base_options(profile, workspace, route=route, instructions=instructions,
            model=payload["model"], server=server, tools=[], thinking=False, effort=payload["effort"], session_id=thread_id))
        await client.connect()
        try:
            actual = await server_inventory(client, server.name)
            if actual != sorted(f"{server.name}.{name}" for name in server.tools):
                raise RuntimeError("Orchestration MCP inventory differs from the exact allowlist")
            emit({"type": "connected", "thread_id": thread_id, "tools": actual})
            await client.query(prompt)
            emit({"type": "binding", "thread_id": thread_id, "turn_id": turn_id})
            translator = Translator(thread_id=thread_id, allowed=frozenset(mcp_tool(server.name, name) for name in server.tools))
            ended, texts = None, []
            async for message in client.receive_response():
                emit({"type": "event", "event_type": type(message).__name__, "payload": plain(message)})
                for event in translator.translate(message):
                    if isinstance(event, AssistantText):
                        texts.append(event.text)
                    elif isinstance(event, UsageReport):
                        emit({"type": "usage", "usage": event.usage})
                    elif isinstance(event, TurnEnded):
                        ended = event
            if ended is None or ended.status != "completed":
                if route == "subscription" and ended and ended.denial:
                    emit({"type": "auth_unavailable", "reason": ended.denial, "before_turn": False, "turn_id": turn_id})
                raise RuntimeError((ended.error if ended else None) or "Uncertain native turn outcome")
            emit({"type": "result", "status": "completed", "reason": "\n".join(texts)[-2000:]})
        finally:
            await client.disconnect()


claude_harness = ClaudeHarness()
