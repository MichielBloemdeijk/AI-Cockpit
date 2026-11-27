"""The one task runtime; every harness runs under the same Jarvis rules."""
from __future__ import annotations

import asyncio
import logging
import json
from pathlib import Path
import sys
from typing import Any

from app.config import settings
from app.services.agent_execution import (
    AgentExecutionContext,
    AgentExecutionResult,
    AgentExecutionSink,
    CancellationProbe,
)
from app.services.harness import harness as harness_by_id
from app.services.harness.types import (
    ActionStarted,
    AssistantText,
    AuthUnavailable,
    ItemCompleted,
    ItemStarted,
    QuotaReport,
    Steered,
    Signal,
    SubagentItem,
    ToolServer,
    TurnEnded,
    UsageReport,
    WorkerRequest,
    WorkerSession,
)
from app.services.pages.generator import VISUAL_BLOCK
from app.services.results.types import PAGE_OUTPUT
from app.services.tasks.service import task_service, workflow_attempt_outcome
from app.services.tasks.workflows import validate_pinned_workflow
from app.services.tasks.capabilities import workflow_tools

logger = logging.getLogger(__name__)


async def suspend_for_policy_revocation(context: AgentExecutionContext, revision: int) -> None:
    """Stop the active turn and pause the task when its frozen tools are revoked."""
    await task_service.control(context.task_id, action="suspend", requester="worker_policy",
        reason="Worker tool policy revoked a tool this run uses.", parameters={"immediate": True},
        idempotency_key=f"tool-policy-revoked:{context.execution_run_id}:{revision}")


def _completion_text(messages: list[str], *, require_document: bool = False) -> str:
    if messages:
        return messages[-1]
    if require_document:
        raise RuntimeError("Publishing run ended without Document content")
    return "The agent completed the requested work."


SUMMARY_CHARACTERS = 500
# After a usage limit resets, a little later than its stated time.
QUOTA_GRACE = __import__("datetime").timedelta(minutes=2)


def result_summary(text: str) -> str:
    """The opening of a result as plain text: Jarvis speaks from this, so a heading alone is not enough."""
    lines = [line.strip().lstrip(">").strip().replace("**", "") for line in text.splitlines()]
    prose = [line for line in lines if line and not line.startswith(("#", "```", "|"))]
    return (" ".join(prose)[:SUMMARY_CHARACTERS].strip()
            or next((line.lstrip("#").strip() for line in lines if line), "")[:SUMMARY_CHARACTERS])


async def rendered_page(context: AgentExecutionContext, final_text: str, result_intent: dict | None,
                        *, answer_only: bool) -> dict | None:
    """The page content for a run that publishes one, made outside the publishing transaction."""
    if answer_only or not result_intent or result_intent.get("kind") != PAGE_OUTPUT:
        return None
    from app.db.session import session_scope
    from app.db.tables import TaskResult
    from app.services.pages.service import render_task_result
    record_key = None
    if result_intent.get("result_id"):
        async with session_scope() as session:
            record_key = (await session.get(TaskResult, result_intent["result_id"])).record_key
    title = final_text.strip().split("\n", 1)[0].lstrip("#").strip()[:200] or "Result"
    return await render_task_result(context.goal, final_text, title=title, summary=result_summary(final_text),
                                    record_key=record_key, exact=result_intent.get("format") == "document")


def task_mcp_arguments(context: AgentExecutionContext, *, workflow: dict | None = None,
                       answer_only: bool = False) -> list[str]:
    """Production bridge arguments, also exercised by unpaid process acceptance.

    A value that may be empty stays attached to its flag: spawning through the
    Claude CLI drops empty arguments on Windows.
    """
    bridge = Path(__file__).resolve().parents[1] / "jarvis_tasks" / "task_mcp.py"
    arguments = [str(bridge), "--database-url", settings.resolved_database_url,
        "--task-id", context.task_id, "--run-id", context.execution_run_id,
        "--attempt-id", context.attempt_id, "--claim-token", context.claim_token,
        "--workspace", str(Path(context.workspace_path).resolve()),
        f"--project-roots={settings.task_project_roots}", f"--home={settings.home_root}",
        "--apps-database-url", settings.resolved_apps_database_url, "--apps-dir", str(settings.apps_path)]
    if workflow:
        arguments.extend(("--workflow-schema", workflow["output_schema"],
            "--workflow-capabilities", json.dumps(workflow["capabilities"]),
            f"--workflow-allowlist={settings.task_workflow_allowlist}",
            "--context-blobs-dir", str(settings.task_context_blobs_path)))
        if answer_only:
            arguments.append("--answer-only")
    return arguments


def steering_text(turn: Any) -> str:
    """How a message reaches the running turn; an answer already says what it answers."""
    if turn.origin == "question_answer":
        return turn.content
    return f"Message from the owner while you work: {turn.content}"


def browser_mcp_arguments(context: AgentExecutionContext) -> list[str]:
    """The worker's browser: Playwright behind Jarvis's rules, on Jarvis's own Chrome profile (plan 18)."""
    bridge = Path(__file__).resolve().parents[1] / "jarvis_tasks" / "browser_mcp.py"
    return [str(bridge), "--database-url", settings.resolved_database_url,
            "--task-id", context.task_id, "--run-id", context.execution_run_id,
            "--attempt-id", context.attempt_id, "--claim-token", context.claim_token,
            "--workspace", str(Path(context.workspace_path).resolve()), f"--home={settings.home_root}",
            "--profile", str(settings.home_root / ".cockpit" / "jarvis" / "browser-profile")]


def worker_instructions(workflow: dict | None, *, local_trusted: bool, roots: tuple[Path, ...] = (),
                        browser: bool = False) -> str:
    from app.services.tasks.worker_access import instructions as access_rules
    from app.services.tasks.worker_context import METHOD, identity
    places = ", ".join(str(root) for root in roots[1:])
    return (
        identity() + METHOD
        + "Use the configured native capabilities for substantive work. "
        "Skills and subagents never expand permission. "
        "Subagents belong to this same task and inherit the sandbox and narrower tool policy. "
        "Jarvis lifecycle tools retain task history, frozen images and typed publication. "
        + ("You have your own file, search and shell tools; commands run as the owner's Windows user, with "
           "network. You may read anything on the computer. Write where the work belongs: "
           + (f"this task's folders ({places}), " if places else "")
           + f"or else your task workspace ({roots[0] if roots else 'the current folder'}) for new files that "
           "belong nowhere in particular. Writing somewhere the request didn't name is fine when it fits the "
           "request; say where in your result. Ask with task_question only when a write would be a significant "
           "decision for the owner, such as deleting or reorganizing much of their data or changing another "
           "project. " + access_rules() + " " if local_trusted else "")
        + ("You have a web browser (the browser_* tools): Jarvis's own Chrome profile, where the owner signs in "
           "to the sites they want you to use. Use an installed app (app_list) when it has the data, web search to "
           "find a page, and the browser when you need the page itself: to read what it says, to compare sources "
           "that disagree, or for a site without an API. Never type a password, code or payment details, "
           "never buy or pay, never solve a CAPTCHA and never accept terms for a new account: ask the owner "
           "with task_question to do that step. A submit that changes something outside (send, book, post, "
           "delete) asks the owner first; when the result says waiting_for_input, stop tools. " if browser else "")
        +
        "After an interruption inspect native history, current files and test state before continuing. "
        "A command or edit without a confirmed completion has an uncertain outcome; never blindly repeat it. "
        "Use normal HTTP(S) citations for research. Use task_history after native research to obtain "
        "completed webSearch event sequences. Provider research is not a local download proof. "
        + ("Use publication, clarification or finish with a stable operation_key; a final message alone "
           "does not complete this workflow. Stop tools after terminal success.\n\n" + workflow["instructions"]
           if workflow else "Finish with a concise result grounded in observed work. If, after trying the "
           "other routes, you still could not do part of what was asked, say so at the very start of the result.")
    )


class AgentTaskRuntime:

    async def _open_session(self, context: AgentExecutionContext, sink: AgentExecutionSink, *,
                            build: Any, exclude: frozenset[str]) -> tuple[Any, Any, WorkerSession]:
        """The first route that opens; a subscription that cannot opens the next before any turn."""
        from app.services.runtime_auth_routes import worker_route
        auth = await worker_route(context, exclude=exclude)
        await sink.event("task.auth.selected", {"route": auth.route, "reason": auth.reason, "harness": auth.harness})
        unavailable: dict[str, str] = {}
        while True:
            selected = harness_by_id(auth.harness)
            selected.require_runtime()
            auth.profile.mkdir(parents=True, exist_ok=True)
            try:
                return auth, selected, await selected.open_worker(build(auth))
            except AuthUnavailable as denied:
                unavailable[auth.harness] = denied.reason
                auth = await worker_route(context, exclude=exclude, unavailable=unavailable)
                await sink.event("task.auth.fallback", {"route": auth.route, "harness": auth.harness,
                                                        "reason": auth.reason, "before_turn": True})

    async def execute(
        self,
        context: AgentExecutionContext,
        sink: AgentExecutionSink,
        *,
        cancellation_requested: CancellationProbe,
    ) -> AgentExecutionResult:
        if context.execution_kind not in {"agent", "workflow"}:
            raise RuntimeError("Unsupported task execution kind")
        workflow = (validate_pinned_workflow(context.execution_config)
                    if context.execution_kind == "workflow" else None)
        result_intent = context.execution_config.get("result")
        answer_only = bool(result_intent and result_intent["mode"] == "answer")
        from app.services.tasks.worker_tool_policy import freeze_tools, policy_digest
        resolved = await freeze_tools(context)
        selected_tools = set(resolved["tools"])
        local_requested = "native.local" in selected_tools
        local_enabled = local_requested and resolved["local_execution_mode"] == "native"
        local_trusted = local_requested and resolved["local_execution_mode"] == "trusted"
        if workflow and "research.native@1" in workflow["capabilities"] and "native.research" not in selected_tools:
            raise RuntimeError("This workflow requires native research, which the worker policy disables")
        profile_mode = "native-worker.v1:" + policy_digest(resolved)
        if workflow:
            profile_mode += f":{workflow['id']}@{workflow['version']}:{workflow['digest']}"
        if result_intent:
            profile_mode += f":result:{result_intent['mode']}"
        enabled_tools = workflow_tools(workflow) if workflow else ["task_history", "app_list", "app_call", "app_change", "task_question", "task_finish"]
        if answer_only:
            enabled_tools = [name for name in enabled_tools if name != "result_publish"]
        if await cancellation_requested():
            return AgentExecutionResult(status="control_requested", summary="Task control requested.")
        from app.services.tasks import model_tiers
        tier = await model_tiers.admit(context)
        if tier is None:
            return AgentExecutionResult(status="control_requested", summary="Waiting for the model's quota.")

        from app.services.tasks.context import current_run_delta, portable_context
        from app.services.tasks.semantic_compaction import ensure_semantic_compaction
        from app.services.tasks.project_tools import authorized_roots
        from types import SimpleNamespace

        workspace = Path(context.workspace_path).resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        scratch = workspace / ".jarvis-scratch"
        scratch.mkdir(exist_ok=True)
        roots = tuple((await authorized_roots(SimpleNamespace(task_id=context.task_id,
            run_id=context.execution_run_id, attempt_id=context.attempt_id,
            claim_token=context.claim_token, workspace=workspace))).values())
        thread_id, turn_id = "", ""
        workflow_terminal = False

        async def record(**kwargs: Any) -> None:
            nonlocal workflow_terminal
            try:
                await task_service.record_native_observation(context.task_id, attempt_id=context.attempt_id,
                    execution_run_id=context.execution_run_id, claim_token=context.claim_token, **kwargs)
            except ValueError:
                # An immediate control revokes the attempt before the harness
                # drains. Only that stop may drop a trailing observation.
                if not await cancellation_requested():
                    raise
                return
            if (workflow is not None and not workflow_terminal and kwargs["event_type"] == "agent.native.item"
                    and (kwargs.get("payload", {}).get("item") or {}).get("type") == "mcpToolCall"):
                detail = await task_service.get_task(context.task_id)
                workflow_terminal = workflow_attempt_outcome(detail, context.execution_run_id, context.attempt_id) is not None

        async def record_usage(usage: dict[str, Any]) -> None:
            await task_service.record_attempt_usage(context.task_id, attempt_id=context.attempt_id,
                execution_run_id=context.execution_run_id, claim_token=context.claim_token,
                usage=usage | {"tier": choice.tier, "model": choice.model, "reasoning_effort": choice.effort})

        async def action_started(item: dict[str, Any], thread: str, turn: str) -> None:
            await record(event_type="agent.native.action.started",
                payload={"thread_id": thread, "turn_id": turn, "item": item,
                    "recovery": "Inspect history and affected resources; do not blindly replay."},
                idempotency_key=f"native-start:{context.task_id}:{thread}:{item['id']}")

        browser = None
        if "native.browser" in selected_tools:
            from app.jarvis_tasks.browser_mcp import EXPOSED
            browser = ToolServer("jarvis_browser", sys.executable, tuple(browser_mcp_arguments(context)), EXPOSED)

        def build(auth: Any) -> WorkerRequest:
            return WorkerRequest(route=auth.route, profile=auth.profile, workspace=workspace, scratch=scratch,
                server=ToolServer("jarvis_task", sys.executable, tuple(task_mcp_arguments(context, workflow=workflow,
                    answer_only=answer_only)), tuple(enabled_tools)),
                resolved=resolved, local_enabled=local_enabled, local_trusted=local_trusted, roots=roots,
                browser=browser,
                on_action_started=action_started)

        from app.services.harness import all_harnesses
        needs_sandbox = frozenset(item.id for item in all_harnesses().values() if local_enabled and not item.native_sandbox)
        auth, harness, session = await self._open_session(context, sink, build=build, exclude=needs_sandbox)
        audit: dict = {}
        try:
            await session.verify_boundary()
            choice = await model_tiers.choose(tier, context.execution_config, harness.id)
            configured_model, effort = choice.model, choice.effort
            await record_usage({})

            async def summarize_older_turns(prompt: str) -> str:
                return await session.summarize(prompt, model=configured_model)

            await ensure_semantic_compaction(
                context.task_id, run_id=context.execution_run_id,
                attempt_id=context.attempt_id, claim_token=context.claim_token,
                summarize=summarize_older_turns,
            )
            handoff = await portable_context(
                context.task_id, run_id=context.execution_run_id,
                attempt_id=context.attempt_id, claim_token=context.claim_token,
            )
            prior = await task_service.latest_native_binding(context.task_id)
            compatibility = (prior.compatibility_json or {}) if prior else {}
            resumed = bool(
                prior and prior.native_thread_id and prior.runtime_version == harness.runtime_version
                and compatibility.get("harness") == harness.id
                and compatibility.get("profile_mode") == profile_mode
                and prior.storage_reference == str(auth.profile)
            )
            thread_id = await session.open_thread(resume=prior.native_thread_id if resumed and prior else None,
                instructions=worker_instructions(workflow, local_trusted=local_trusted, roots=roots,
                                                 browser=browser is not None),
                model=configured_model, effort=effort)
            enabled = await session.tool_inventory()
            if enabled != sorted(f"jarvis_task.{name}" for name in enabled_tools):
                raise RuntimeError(f"Harness lifecycle inventory failed closed: {enabled}")
            await task_service.bind_native_thread(
                context.task_id,
                execution_run_id=context.execution_run_id,
                native_thread_id=thread_id,
                profile_id=context.task_id,
                runtime_version=harness.runtime_version,
                storage_reference=str(auth.profile),
                compatibility={
                    "harness": harness.id,
                    "model": configured_model, "tier": tier,
                    "reasoning_effort": effort,
                    "sandbox": "fullAccess" if local_trusted else "workspaceWrite" if local_enabled else "readOnly",
                    "resolved_tools": resolved, "writable_roots": [str(root) for root in roots],
                    "profile_mode": profile_mode,
                    "auth_route": auth.route,
                    "command_execution_mode": "native" if local_enabled else "trusted" if local_trusted else "none",
                    **harness.compatibility(),
                },
                attempt_id=context.attempt_id,
                claim_token=context.claim_token,
                replacement_reason=None if resumed else "new_or_incompatible_native_session",
            )
            await sink.progress("Agent execution started")
            resource_changes = context.checkpoint.get("resource_changes_to_inspect") or []
            prompt = context.goal
            if result_intent:
                prompt += "\n\nBackend-admitted result intent: " + json.dumps(result_intent, ensure_ascii=False)
                if result_intent["mode"] == "update":
                    prompt += ("\nThis request revises the user's existing result, a record in one of their apps. "
                        "Start from maintained_result.current_content (or task_history), apply the requested changes "
                        "and additions, and keep everything the user did not ask to change. The revision replaces the "
                        "record, which keeps its link.")
                if answer_only:
                    prompt += "\nAnswer this question without publishing or editing a maintained result."
                elif workflow is None and result_intent.get("format") != "document":
                    prompt += (
                        "\nYour final assistant message is turned into a visual web page for the user. Return the "
                        "complete verified content and facts in Markdown, not an execution summary. Do not write HTML, "
                        "files or text diagrams; list the facts and the backend designs the page. For an update, return what the page "
                        "should now say, including what stays the same."
                    )
                elif workflow is None:
                    prompt += (
                        "\nYour final assistant message is shown to the user exactly as written, as a Markdown document. "
                        "Return the complete requested content, not an execution summary, file path, or 'updated' confirmation. "
                        "For an update, return the complete replacement body. The backend publishes it automatically. "
                        "Do not create or edit a surrogate document file unless the user explicitly requests a file. "
                        + VISUAL_BLOCK.replace("\n", " ")
                    )
            from app.services.tasks.worker_context import task_context
            if known := task_context(context.goal):
                prompt += "\n\n" + known
            if context.execution_config.get("images"):
                from app.services.jarvis.worker_images import images_prompt, save_images
                if saved := await save_images(context.execution_config["images"], workspace):
                    prompt += "\n\n" + images_prompt(saved)
            # Native history cannot contain user turns committed by Jarvis while
            # the host was stopped. Supply the run input on resume as well.
            prompt += (
                "\n\nPortable task context from durable records (bounded index, not complete evidence). "
                + "Verify uncertain or truncated details with jarvis_task.task_history before relying on them. "
                + "Do not repeat an operation marked uncertain.\n" + handoff
            )
            if prior is not None and prior.execution_run_id == context.execution_run_id:
                delta = await current_run_delta(
                    context.task_id, run_id=context.execution_run_id,
                    attempt_id=context.attempt_id, claim_token=context.claim_token,
                    after_sequence=int(json.loads(handoff)["latest_event_sequence"]),
                )
                prompt += (
                    "\n\nDurable updates within this execution run, including user clarification answers. "
                    "Reconcile the durable action journal before any new side effect. "
                    "Completed actions remain completed; uncertain actions cannot be retried or "
                    "bypassed with a new operation key. Inspect omitted details with task history.\n"
                    + delta
                )
            if resource_changes:
                prompt += (
                    "\n\nThe following shared targets changed while this task did not own their leases. "
                    "Inspect their current state before relying on prior observations or making edits: "
                    + json.dumps(resource_changes, ensure_ascii=False)
                )
            if local_trusted:
                from app.services.tasks import write_audit
                audit = await asyncio.to_thread(write_audit.snapshot, write_audit.other_roots(roots))
            turn_id = await session.start_turn(prompt, effort=effort)
            await task_service.attach_runtime_reference(
                context.task_id,
                f"{harness.id}:{thread_id}:{turn_id}",
                attempt_id=context.attempt_id,
                execution_run_id=context.execution_run_id,
                claim_token=context.claim_token,
            )

            final_messages: list[str] = []
            ended: TurnEnded | None = None
            event_counter = 0
            interrupted = False
            policy_checked_at = 0.0
            loop = asyncio.get_running_loop()
            fence = dict(attempt_id=context.attempt_id, execution_run_id=context.execution_run_id,
                         claim_token=context.claim_token)
            steering = True
            steered: set[str] = set()

            while ended is None:
                if loop.time() - policy_checked_at >= 0.5 and not interrupted and not workflow_terminal:
                    policy_checked_at = loop.time()
                    if steering:
                        # Messages sent while it works go into this turn; the rest wait for the next run.
                        try:
                            waiting = await task_service.steerable_turns(context.task_id, **fence)
                        except ValueError:
                            steering = False  # this attempt no longer owns the task
                            waiting = []
                        for turn in waiting:
                            if turn.id not in steered:
                                steered.add(turn.id)
                                from app.services.jarvis.worker_images import images_prompt, save_images
                                saved = await save_images(await task_service.turn_images(turn), workspace)
                                await session.steer(turn.id, steering_text(turn)
                                                    + ("\n\n" + images_prompt(saved) if saved else ""))
                    from app.services.tasks.worker_tool_policy import read_policy
                    revision, current_policy = await read_policy()
                    revoked = selected_tools & set(current_policy["disabled"])
                    revoked_network = resolved["command_network"] and not current_policy["command_network"]
                    revoked_skills = set(resolved["approved_skills"]) - set(current_policy["approved_skills"])
                    if revoked or revoked_network or revoked_skills:
                        await suspend_for_policy_revocation(context, revision)
                if await cancellation_requested() and not interrupted:
                    interrupted = True
                    await session.interrupt()
                try:
                    event = await asyncio.wait_for(session.events.get(), timeout=0.2)
                except TimeoutError:
                    continue
                if isinstance(event, BaseException):
                    raise event
                if isinstance(event, TurnEnded):
                    ended = event
                elif isinstance(event, Steered):
                    try:
                        await task_service.record_steered(context.task_id, event.key, harness=harness.id, **fence)
                    except ValueError:
                        if not await cancellation_requested():
                            raise
                elif isinstance(event, UsageReport):
                    try:
                        await record_usage(event.usage | {"thread_id": thread_id, "turn_id": turn_id})
                    except ValueError:
                        if not interrupted:
                            raise
                elif isinstance(event, QuotaReport):
                    if not interrupted:
                        await sink.event("task.auth.quota", {"harness": harness.id, "status": event.status, "windows": event.windows})
                elif isinstance(event, AssistantText):
                    final_messages.append(event.text)
                elif isinstance(event, ActionStarted):
                    await action_started(event.item, thread_id, turn_id)
                elif isinstance(event, ItemStarted):
                    await record(event_type="agent.native.item.started",
                        payload={"thread_id": thread_id, "turn_id": turn_id, "item": event.item},
                        idempotency_key=f"native-item-started:{context.task_id}:{thread_id}:{event.item['id']}")
                elif isinstance(event, ItemCompleted):
                    native_item_id = str(event.item["id"])
                    await record(native_item_id=native_item_id, event_type="agent.native.item",
                        payload={"method": event.method, "thread_id": thread_id, "turn_id": turn_id, "item": event.item},
                        idempotency_key=f"native-item:{context.task_id}:{thread_id}:{native_item_id}")
                elif isinstance(event, SubagentItem):
                    await record(event_type="agent.native.subagent.item",
                        payload={"parent_thread_id": thread_id, "thread_id": event.thread_id,
                                 "turn_id": event.turn_id, "item": event.item},
                        idempotency_key=f"native-item:{context.task_id}:{event.thread_id}:{event.item['id']}")
                elif isinstance(event, Signal):
                    event_counter += 1
                    await record(event_type="agent.native.event", payload={"method": event.method},
                        idempotency_key=f"native-event:{context.attempt_id}:{turn_id}:{event_counter}:{event.method}")
            if auth.route == "subscription" and ended.status == "failed" and ended.denial:
                from app.services.runtime_auth_routes import profile_revision
                await sink.event("task.auth.unavailable", {"reason": ended.denial, "harness": harness.id,
                    "profile_revision": profile_revision(harness), "native_turn_id": turn_id,
                    "resets_at": ended.resets_at, "next_boundary_only": True, "automatic_replay": False})
            if (ended.status == "failed" and ended.denial == "subscription_quota_exhausted" and ended.resets_at
                    and not interrupted):
                # The limit ran out mid-turn: the task picks up where it was once it resets, nobody has to ask.
                from datetime import datetime, timedelta, timezone
                resets = datetime.fromtimestamp(ended.resets_at, timezone.utc) + QUOTA_GRACE
                if resets > datetime.now(timezone.utc):
                    await task_service.wait_until(context.task_id, resume_at=resets,
                        reason=f"The {harness.id.capitalize()} usage limit ran out; continues at {resets.astimezone():%a %H:%M}",
                        idempotency_key=f"quota-ran-out:{context.attempt_id}", attempt_id=context.attempt_id,
                        execution_run_id=context.execution_run_id, claim_token=context.claim_token)
                    return AgentExecutionResult(status="control_requested", summary="Waiting for the usage limit to reset.")
            if workflow is not None:
                detail = await task_service.get_task(context.task_id)
                run = next((item for item in detail.runs
                            if item.id == context.execution_run_id), None) if detail else None
                outcome = workflow_attempt_outcome(detail, context.execution_run_id, context.attempt_id)
                if outcome is not None:
                    return AgentExecutionResult(status=outcome, summary=run.terminal_summary if run else None)
                if ended.status == "completed":
                    raise RuntimeError("Workflow turn ended without a typed result publication")
            if workflow is None:
                from app.services.tasks.service import execution_attempt_outcome
                detail = await task_service.get_task(context.task_id)
                outcome = execution_attempt_outcome(detail, context.execution_run_id, context.attempt_id)
                if outcome is not None:
                    return AgentExecutionResult(status=outcome, summary=detail.task.terminal_summary if detail else None)
            if interrupted or ended.status == "interrupted":
                return AgentExecutionResult(status="control_requested", summary="Task control requested.")
            if ended.status != "completed":
                raise RuntimeError(f"Agent turn ended with status {ended.status or 'unknown'}"
                    + (f": {ended.error}" if ended.error else ""))
            final_text = _completion_text(final_messages,
                require_document=bool(result_intent and not answer_only))
            await sink.complete(result_summary(final_text), final_text,
                await rendered_page(context, final_text, result_intent, answer_only=answer_only))
            return AgentExecutionResult(status="completed", summary=final_text)
        finally:
            await session.close()
            if audit:
                await self._report_outside_writes(context, sink, audit)

    async def _report_outside_writes(self, context: AgentExecutionContext, sink: AgentExecutionSink,
                                     audit: dict) -> None:
        """A run that changed another task's or the owner's checkout says so; nothing is undone."""
        from app.services import incidents
        from app.services.tasks import write_audit
        try:
            found = await asyncio.to_thread(write_audit.changed, audit)
            if not found:
                return
            summary = "A worker changed files in a project it didn't hold: " + ", ".join(
                f"{root} ({len(paths)})" for root, paths in found.items())
            await incidents.record("worker_wrote_outside", "tasks", summary, key=f"{context.execution_run_id}",
                                   severity="low", evidence={"task_id": context.task_id, "changes": found})
            await sink.event("task.writes.outside", {"changes": found})
        except Exception:  # noqa: BLE001 - the audit never fails the run it audits
            logger.warning("Write audit failed for task %s", context.task_id, exc_info=True)


agent_task_runtime = AgentTaskRuntime()
