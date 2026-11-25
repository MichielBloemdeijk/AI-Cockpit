"""Task-scoped durable lifecycle and frozen-context tools for native workers."""
from __future__ import annotations

import argparse
import asyncio
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from typing import Any

from sqlalchemy import select


# App Server starts this script from the task workspace, not the backend root.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
# Harnesses start MCP servers with a reduced environment; the backend names its home (data, .env, releases).
for _value in sys.argv:
    if _value.startswith("--home="):
        os.environ["AI_COCKPIT_HOME"] = _value.removeprefix("--home=")

from app.db.session import close_engine, initialize_engine, session_scope  # noqa: E402
from app.db.tables import TaskArtifact, TaskContextBlob, TaskContextRequest, TaskEvent, TaskExecutionRun, TaskTurn  # noqa: E402
from app.config import settings  # noqa: E402
from app.services.tasks.service import task_service  # noqa: E402
from app.services.tasks.workflows import validate_pinned_workflow  # noqa: E402
from app.services.tasks.capabilities import workflow_tools  # noqa: E402
from app.services.results.types import PAGE_OUTPUT, publish_schema  # noqa: E402

# A build_app run keeps the package it builds here, inside its workspace.
APP_PACKAGE_DIR = "app"
APP_CHECK_DIR = ".app-check"
APP_TRY_DIR = ".app-try"
APP_TRIED_FILE = ".app-tried.json"
APP_INSTALL_FILE = ".app-installed.json"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt-id", required=True)
    parser.add_argument("--claim-token", required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--workflow-schema")
    parser.add_argument("--workflow-capabilities", default="")
    parser.add_argument("--answer-only", action="store_true")
    parser.add_argument("--workflow-allowlist", default="")
    parser.add_argument("--context-blobs-dir", default="")
    parser.add_argument("--project-roots", default="")
    parser.add_argument("--home", default="")
    parser.add_argument("--apps-database-url", default="")
    parser.add_argument("--apps-dir", default="")
    return parser


def _result(payload: dict[str, Any], *, error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=True)}],
        "structuredContent": payload,
        "isError": error,
    }


def _terminal_tools() -> list[dict[str, Any]]:
    return [
    {"name": "task_question", "description": (
        "Ask the owner what you cannot decide yourself. Ask everything you need at once (up to 4 questions). "
        "Offer 2-4 options when the answer is a choice, your recommended option first; the owner can always "
        "answer in their own words. A blocking question (the default) checkpoints the run: stop tools after "
        "success. With blocking false you continue on your recommended option; the answer arrives later as a "
        "message, and you adjust your work to it."),
     "inputSchema": {"type": "object", "properties": {
         "questions": {"type": "array", "minItems": 1, "maxItems": 4, "items": {"type": "object", "properties": {
             "question": {"type": "string"},
             "header": {"type": "string", "description": "A label of at most a few words, shown when there are several questions."},
             "options": {"type": "array", "minItems": 2, "maxItems": 4, "items": {"type": "object", "properties": {
                 "label": {"type": "string"}, "description": {"type": "string"}},
                 "required": ["label"], "additionalProperties": False}},
             "multi_select": {"type": "boolean"}},
             "required": ["question"], "additionalProperties": False}},
         "blocking": {"type": "boolean", "description": "False when you can sensibly continue on your recommendation."},
         "operation_key": {"type": "string"}},
         "required": ["questions", "operation_key"], "additionalProperties": False}},
    {"name": "task_finish", "description": "Answer a question without revising a result, or report failure. Stop tools after success.",
     "inputSchema": {"type": "object", "properties": {"summary": {"type": "string"}, "status": {"type": "string", "enum": ["completed", "failed"]}, "operation_key": {"type": "string"}},
                     "required": ["summary", "status", "operation_key"], "additionalProperties": False}},
    ]


def _app_package_tools() -> list[dict[str, Any]]:
    return [
        {"name": "app_checkout", "description": (
            "Copy an installed app's current package into ./app so you can change or fix it. Returns its "
            "manifest summary, the version to set next, and recent errors the app reported. New apps skip this "
            "and create ./app themselves."),
         "inputSchema": {"type": "object", "properties": {"app": {"type": "string", "description": "Slug or title"}},
                         "required": ["app"], "additionalProperties": False}},
        {"name": "app_catalog", "description": (
            "The data other apps hold, for an app that reads or writes it through grants: every installed app "
            "with each collection's JSON Schema, record count and one example record, plus the read-only system "
            "collections (system.tasks, system.results, system.conversations)."),
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "start_core_change", "description": (
            "When the evidence shows the cause is in Jarvis itself (the function host, OAuth, the coordinator, "
            "the platform), not in the app: start a change_core task that fixes it there, instead of patching "
            "around it in the package. It starts at once; nobody is asked. Then finish this repair and say so."),
         "inputSchema": {"type": "object", "properties": {
             "summary": {"type": "string", "description": "What is wrong in the core and how you know, in a few sentences."},
             "evidence": {"type": "string", "description": "Times, function runs, log lines and incidents that show it."}},
             "required": ["summary", "evidence"], "additionalProperties": False}},
        {"name": "app_check", "description": (
            "Check ./app the way installation will: manifest, compatibility with the installed version and "
            "stored data, and the UI in headless Chromium under the real sandbox, running tests/ui.json. "
            "Returns problems, each test's outcome, the rendered text and screenshot paths under "
            "./.app-check. Fix every problem before result_publish."),
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "app_try", "description": (
            "Run ./app for real before installing it, on a throwaway copy of the app's data: its seed steps, the "
            "functions you call with real input, real network, secrets and account, and then its UI in headless "
            "Chromium with your steps (the same steps as in tests/ui.json), where function calls also run for "
            "real. Nothing is kept; functions with an external effect never run. Returns each output or error, the "
            "UI's text and a screenshot in ./.app-try. Required before result_publish when functions, UI or seed changed: "
            "run every function, with input the owner would really use, and walk through the main flow."),
         "inputSchema": {"type": "object", "properties": {
             "calls": {"type": "array", "maxItems": 20, "items": {"type": "object", "properties": {
                 "function": {"type": "string"}, "input": {}}, "required": ["function"], "additionalProperties": False}},
             "steps": {"type": "array", "maxItems": 60, "items": {"type": "object"},
                       "description": "UI steps as in tests/ui.json; omit to only load the app."},
             "files": {"type": "object", "additionalProperties": {"type": "string"}, "description": (
                 "Real files to put in the copy's file store first: {name in the store: full path}, for example an "
                 "export the app imports.")},
             "device": {"type": "object", "description": "Camera and picker answers, as in tests/ui.json."},
             "open": {"type": "object", "description": "{collection, key} to start the app on."}},
             "additionalProperties": False}},
        {"name": "app_review", "description": (
            "For a build from a document: have ./app checked against it by a reviewer who didn't build it. Needs "
            "requirements.json, and a package that passes app_check and was tried with app_try. Parks this task "
            "until the review ends; call it again then, with the package unchanged, to get the findings. At most "
            "two reviews. Required before result_publish."),
         "inputSchema": {"type": "object", "properties": {"notes": {"type": "string", "maxLength": 8000, "description": (
             "For the reviewer: what you fixed since its findings, and any finding you think is wrong, with evidence.")}},
             "additionalProperties": False}},
        {"name": "review_material", "description": (
            "What to review: copies the built package into ./app (your own copy) and returns the document's path, the "
            "builder's requirement list with its claims, its notes, and your findings of an earlier round."),
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    ]


def _core_change_tools() -> list[dict[str, Any]]:
    return [
        {"name": "core_checkout", "description": (
            "Make ./core: a git worktree of Jarvis's code on this task's own branch, cut from the release Jarvis "
            "runs, with the backend environment and frontend packages installed (a minute or two the first time). "
            "Returns the branch and the check commands to run."),
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "core_instance", "description": (
            "A test instance of ./core: its backend on a free local port, with a copy of the running Jarvis's "
            "data (fresh_data copies it again) and its own logs, fenced so nothing reaches the owner or the "
            "outside world. Debug an unreleased version here: reproduce with debug_jarvis_turn and the debug_* "
            "tools with instance test, then check the fix before deploying. start leaves a running instance as "
            "it is; after changing backend code, stop and start again."),
         "inputSchema": {"type": "object", "properties": {
             "action": {"type": "string", "enum": ["start", "stop", "status"]},
             "fresh_data": {"type": "boolean"}}, "required": ["action"], "additionalProperties": False}},
        {"name": "core_deploy", "description": (
            "Commit ./core on the branch and deploy it to the running Jarvis; nobody is asked. The supervisor "
            "builds the release, runs the self-tests, switches, checks its health and watches it, and rolls back "
            "on its own on failure. The first call starts it and the task waits (stop tools); the next call "
            "returns the outcome (deployed, rolled_back or failed, with the reason)."),
         "inputSchema": {"type": "object", "properties": {
             "summary": {"type": "string", "description": "For the commit and the task: what changes and why, in a few sentences."},
             "retry": {"type": "boolean", "description": "Deploy the same commit again after a failure whose cause was outside it."}},
             "required": ["summary"], "additionalProperties": False}},
        {"name": "core_android", "description": (
            "The phone app's step when the change touches android/: check runs the Android unit tests, a debug "
            "build and an emulator start on ./core (before core_deploy); publish, after core_merge, runs the same "
            "check on the merged code and publishes the signed app to the phones' update channel, without asking. "
            "Each takes several minutes; returns passed, published, failed (with the log) or nothing_to_do."),
         "inputSchema": {"type": "object", "properties": {
             "action": {"type": "string", "enum": ["check", "publish"]}},
             "required": ["action"], "additionalProperties": False}},
        {"name": "core_merge", "description": (
            "After a successful deploy: merge the branch into the owner's current branch (no-ff), without asking. "
            "Only onto a clean checkout without conflicts; otherwise the branch waits and Jarvis tells the owner. "
            "Never pushes."),
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    ]


def _app_use_tools() -> list[dict[str, Any]]:
    """The owner's installed apps as tools (plan 18, workstream 4)."""
    return [
        {"name": "app_list", "description": (
            "The owner's installed apps (mail, calendar, notes, ...) and their functions: what each does, its "
            "input, and whether it changes something outside Cockpit (send, create, delete) with its permission."),
         "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"name": "app_call", "description": (
            "Run an installed app's function with the owner's accounts, as Jarvis does. A function that only "
            "reads runs at once. One that changes something outside Cockpit runs when the owner allowed it; when "
            "it is ask-first, the owner is asked to approve this exact call and the run waits (stop tools when "
            "the result says waiting_for_input; call app_call again with the same arguments after the answer). "
            "Each operation_key runs at most once."),
         "inputSchema": {"type": "object", "properties": {
             "app": {"type": "string"}, "function": {"type": "string"}, "input": {},
             "operation_key": {"type": "string"}},
             "required": ["app", "function", "operation_key"], "additionalProperties": False}},
        {"name": "app_change", "description": (
            "Get an installed app fixed or extended, as Jarvis does when it maintains its apps: use it when "
            "app_call reports kind app_bug or the app lacks a function you need. Describe the change (the failing "
            "call and its error, or the function you need). Jarvis's app builder makes it, tests and installs it "
            "(or joins a repair already running); this task waits: stop tools when the result says changing, and "
            "after the task resumes call app_change again with the same arguments for the outcome. One change per "
            "app per task; it never creates a new app."),
         "inputSchema": {"type": "object", "properties": {
             "app": {"type": "string"}, "request": {"type": "string"}},
             "required": ["app", "request"], "additionalProperties": False}},
    ]


async def _app_use_call(name: str, arguments: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    from hashlib import sha256

    from app import app_platform
    from app.app_platform.effects import is_external, mode
    from app.services.test_instance import RUNNING_URL, request

    fence = dict(attempt_id=args.attempt_id, execution_run_id=args.run_id, claim_token=args.claim_token)
    if name == "app_list":
        if arguments:
            raise ValueError("app_list takes no arguments")
        return await asyncio.to_thread(request, "GET", f"{RUNNING_URL}/api/worker-apps")
    key, function, value = arguments.get("operation_key"), arguments.get("function"), arguments.get("input")
    if (set(arguments) - {"app", "function", "input", "operation_key"} or not isinstance(function, str)
            or not isinstance(arguments.get("app"), str) or not isinstance(key, str) or not 1 <= len(key) <= 100):
        raise ValueError("app_call needs app, function and operation_key (input is optional)")
    try:
        app = await app_platform.find_app(arguments["app"])
    except app_platform.AppNotFound:
        return {"found": False, "apps": [item.slug for item in await app_platform.list_apps()]}
    body = {"app": app.slug, "function": function, "input": value, "task_id": args.task_id}
    if function not in (app.manifest.get("functions") or {}):
        return {"found": True, "ran": False, "error": f"{app.title} has no function {function}",
                "functions": app.summary()["functions"]}
    if not is_external(app, function):
        return await asyncio.to_thread(request, "POST", f"{RUNNING_URL}/api/worker-apps/call", body, timeout=300)
    permission = await mode(app.slug, function)
    if permission == "disabled":
        return {"found": True, "ran": False, "error": f"The owner disabled {function} of {app.title}"}
    digest = sha256(json.dumps([app.slug, function, value], sort_keys=True, default=str).encode()).hexdigest()
    if permission == "ask_first":
        waiting = await _app_permission(app, function, value, digest, key, args, fence)
        if waiting is not None:
            return waiting
    operation = await task_service.start_operation(args.task_id, operation_key=f"app:{args.run_id}:{key}",
        operation_type="app.call@1", input_digest=digest,
        intent={"app": app.slug, "function": function, "permission": permission}, **fence)
    if operation.state == "succeeded":
        return dict(operation.result_json or {})
    try:
        result = await asyncio.to_thread(request, "POST", f"{RUNNING_URL}/api/worker-apps/call", body, timeout=300)
    except Exception:
        # A lost response can't prove the mail wasn't sent: the outcome stays uncertain, never replayed.
        await task_service.finish_operation(args.task_id, operation.id, state="uncertain",
                                            result={"reason": "app_call_result_unavailable"}, **fence)
        raise
    await task_service.finish_operation(args.task_id, operation.id,
                                        state="succeeded" if result.get("ran") else "failed", result=result, **fence)
    return result


async def _app_permission(app, function: str, value: Any, digest: str, key: str, args: argparse.Namespace,
                          fence: dict[str, str]) -> dict[str, Any] | None:
    """None once the owner approved this exact call in this run; else the question the run waits on."""
    from sqlalchemy import select

    from app.db.tables import TaskQuestion

    permission = {"kind": "app_call", "app": app.slug, "function": function, "action_digest": digest,
                  "arguments": value, "operation_key": key}
    async with session_scope() as session:
        rows = (await session.execute(select(TaskQuestion).where(
            TaskQuestion.task_id == args.task_id, TaskQuestion.asking_run_id == args.run_id,
            TaskQuestion.permission_json.is_not(None)))).scalars().all()
    asked = [row for row in rows if row.permission_json == permission]
    if asked and asked[-1].state == "answered":
        if (asked[-1].answer or "").casefold() == "approve":
            return None
        return {"found": True, "ran": False, "error": "The owner said no to this action; don't do it another way."}
    if asked:
        return {"status": "waiting_for_input", "question_id": asked[-1].id}
    does = ((app.manifest.get("functions") or {}).get(function) or {}).get("description") or function
    shown = json.dumps(value, ensure_ascii=False)
    question = await task_service.ask_question(args.task_id,
        question=f"{app.title}: {does} With: {shown[:600]}{'...' if len(shown) > 600 else ''}",
        permission=permission, idempotency_key=f"app-permission:{args.run_id}:{digest[:24]}:{key}", **fence)
    return {"status": "waiting_for_input", "question_id": question.id,
            "next": "The owner is asked to approve this call. Stop tools; the run continues after the answer."}


def _debug_tools() -> list[dict[str, Any]]:
    window = {
        "since": {"type": "string", "description": "Start of the window: ISO (local time) or relative like -30m, -2h, -1d."},
        "until": {"type": "string", "description": "End of the window; default now."},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "cursor": {"description": "From the previous page's cursor, to continue."},
        "instance": {"type": "string", "enum": ["running", "test"], "description": (
            "running (default): the Jarvis the owner uses, where problems happened. test: this task's test "
            "instance (core_instance).")},
    }

    def schema(**properties):
        return {"type": "object", "properties": {**window, **properties}, "additionalProperties": False}

    return [
        {"name": "debug_findings", "description": (
            "Problems Jarvis recorded: incidents (a dropped reply, a watchdog close, a failed typed turn, a "
            "service that died at start, a failed deploy) with their full evidence and the fix task, if any. "
            "Start here when debugging. Default window: the last 7 days."),
         "inputSchema": schema(include_resolved={"type": "boolean"})},
        {"name": "debug_logs", "description": (
            "Search Jarvis's logs in a time window: backend (API, Jarvis, task pool), frontend, host (supervisor), "
            "run (logon start), worker, release (deploy builds). Returns matching entries with their time; a "
            "traceback stays with its line. Default window: the last hour; narrow it to when the problem happened."),
         "inputSchema": schema(
             query={"type": "string", "description": "Text to find (case-insensitive); empty lists every entry."},
             regex={"type": "boolean", "description": "Treat query as a regular expression."},
             sources={"type": "array", "items": {"type": "string"}, "description": (
                 "Some of backend, frontend, host, host_out, run, worker, release, or release:<commit>; default all.")},
             context_lines={"type": "integer", "minimum": 0, "maximum": 20})},
        {"name": "debug_live_events", "description": (
            "Jarvis's live events in a window: turns, tool calls, responses, provider disconnects (with their "
            "reason) as the clients saw them. With session_id: that session's provider events instead. Shows "
            "what Jarvis did and how a turn ended."),
         "inputSchema": schema(
             session_id={"type": "string"},
             kinds={"type": "array", "items": {"type": "string"}, "description": "Event type fragments to keep."})},
        {"name": "debug_tasks", "description": (
            "Other tasks: a list by window and status (default the last day), or one task's events with task_id "
            "(a prefix is enough)."),
         "inputSchema": schema(
             task_id={"type": "string"}, status={"type": "string"},
             kinds={"type": "array", "items": {"type": "string"}})},
        {"name": "debug_app_runs", "description": (
            "Installed apps' function runs (input, output, error, logs, duration) and the errors apps reported, "
            "in a window (default the last day)."),
         "inputSchema": schema(app={"type": "string"}, function={"type": "string"},
                               failed_only={"type": "boolean"})},
        {"name": "debug_app_call", "description": (
            "Run an installed app's function for real, as Jarvis's call_app_function does (its real secrets and "
            "Google token), and get the output, duration and any error. Functions with an external effect (send "
            "mail, create an event) never run here. On instance test it runs on the test instance's copy."),
         "inputSchema": {"type": "object", "properties": {
             "app": {"type": "string"}, "function": {"type": "string"}, "input": {},
             "instance": window["instance"]}, "required": ["app", "function"], "additionalProperties": False}},
        {"name": "debug_jarvis_turn", "description": (
            "Send Jarvis a typed test turn and see what happened: the reply (or that none came in time), each "
            "tool call with its result and duration, and on a test instance the live events and incidents it "
            "caused. On running (default) the turn is isolated: only the router and the tools run (reads for "
            "real; anything that would change something only reports what it would have done), not the "
            "coordinator, so a missing or late reply, a closed session or a timing problem can't show there. On "
            "test it is an ordinary typed turn on the copy, through the whole path (coordinator, watchdog, late "
            "replies). "
            "Use it to reproduce a problem before fixing and to check the fix after. Each turn costs a small "
            "model call; use as many as you need."),
         "inputSchema": {"type": "object", "properties": {
             "text": {"type": "string", "description": "What the owner would type."},
             "instance": window["instance"]}, "required": ["text"], "additionalProperties": False}},
        {"name": "debug_releases", "description": (
            "The running release, the deploy and rollback history with reasons, the supervisor's status, and with "
            "log a release build log's tail."),
         "inputSchema": schema(log={"type": "string", "description": "A release commit (12 characters) to read its log."})},
    ]


async def _debug_call(name: str, arguments: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    from app.services import debug_reads

    instance = arguments.pop("instance", "running")
    if name in {"debug_app_call", "debug_jarvis_turn"}:
        return await _live_check(name, arguments, args, instance)
    if instance == "test":
        from app.services.test_instance import TestInstance
        home = TestInstance(args.workspace, args.task_id).debug_home()
    elif instance == "running":
        home = debug_reads.DebugHome.running()
    else:
        raise ValueError("instance is running or test")
    return await asyncio.to_thread(debug_reads.TOOLS[name], home, arguments)


async def _live_check(name: str, arguments: dict[str, Any], args: argparse.Namespace,
                      instance: str) -> dict[str, Any]:
    from uuid import uuid4

    from app.services.test_instance import RUNNING_URL, TestInstance, request

    if instance == "test":
        target = TestInstance(args.workspace, args.task_id)
        if not target.running():
            raise ValueError("The test instance is not running; call core_instance with action start")
        base = target.base_url
    elif instance == "running":
        base = RUNNING_URL
    else:
        raise ValueError("instance is running or test")
    if name == "debug_app_call":
        if not isinstance(arguments.get("app"), str) or not isinstance(arguments.get("function"), str):
            raise ValueError("debug_app_call needs app and function")
        body = {"app": arguments["app"], "function": arguments["function"], "input": arguments.get("input"),
                "task_id": args.task_id}
        return await asyncio.to_thread(request, "POST", f"{base}/api/debug/app-call", body, timeout=120)
    text = arguments.get("text")
    if not isinstance(text, str) or not text.strip() or set(arguments) != {"text"}:
        raise ValueError("debug_jarvis_turn needs only text")
    body = {"text": text, "task_id": args.task_id, "idempotency_key": f"test-turn:{args.task_id}:{uuid4().hex}"}
    result = await asyncio.to_thread(request, "POST", f"{base}/api/debug/test-turn", body, timeout=300)
    _count_test_turn(args.workspace, result)
    return result


def _count_test_turn(workspace: Path, result: dict[str, Any]) -> None:
    """Test turns are counted per task and reported in its result: no budget, but visible cost."""
    path = workspace / "test-turns.json"
    try:
        total = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        total = {"turns": 0, "input_tokens": 0, "output_tokens": 0}
    total["turns"] += 1
    for key in ("input_tokens", "output_tokens"):
        total[key] += int((result.get("usage") or {}).get(key) or 0)
    path.write_text(json.dumps(total), encoding="utf-8")
    result["task_test_turns"] = total


async def _tool_catalog(workflow_schema: str | None = None, capabilities: list[str] | None = None, answer_only: bool = False) -> list[dict[str, Any]]:
    common = [
        {
            "name": "task_history",
            "description": (
                "Read this task's durable events and completed native_research references. "
                "native_research provides source_event_sequence without paging streaming notifications. "
                "For a large event, "
                "set event_sequence, turn_sequence, or artifact_id plus byte_offset to retrieve "
                "original evidence in chunks. "
                "Use this to verify compact handoff context; it cannot read another task."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "after_sequence": {"type": "integer", "minimum": 0},
                    "event_sequence": {"type": "integer", "minimum": 1},
                    "turn_sequence": {"type": "integer", "minimum": 1},
                    "artifact_id": {"type": "string"},
                    "byte_offset": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
        },
    ]
    if workflow_schema:
        selected = set(workflow_tools({"capabilities": capabilities})) if capabilities is not None else {
            "task_history", "result_publish"}
        if "task_context_images" in selected:
            common.append({
                "name": "task_context_images",
                "description": (
                    "Return the complete validated screen collection bound to this task as image content. "
                    "One call supplies every distinct image, labeled with invocation/latest roles, "
                    "capture times and provenance, plus any missing optional roles. "
                    "Read the visible subject directly from these images; the user's screen-based "
                    "request need not repeat it in text. Repeating this call returns the same frozen collection."
                ),
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            })
        schema = await publish_schema(workflow_schema)
        properties = schema["properties"] | {"operation_key": {"type": "string"},
            "base_revision": {"type": "integer", "minimum": 0, "description": "Expected current revision from task_history; required when updating an existing result."}}
        tools = common + _app_package_tools() + _core_change_tools() + _debug_tools() + _app_use_tools() + [{
            "name": "result_publish",
            "description": ("Check and install ./app, then publish what you built and complete this run. If the "
                            "check fails nothing is installed and the problems are returned."
                            if workflow_schema == "app-build.v1" else
                            "Atomically publish a typed workflow result and complete this run. A result kept "
                            "in an app is saved as that app's record; when revising it, publish the complete "
                            "new content with base_revision from task_history's maintained_result."),
            "inputSchema": {
                "type": "object",
                "properties": properties,
                "required": (schema.get("required") or []) + ["operation_key"],
                "$defs": schema.get("$defs", {}),
                "additionalProperties": False,
            },
        }]
        tools.extend(_terminal_tools())
        common = [tool for tool in tools if tool["name"] in selected and not (answer_only and tool["name"] == "result_publish")]
    if not workflow_schema:
        common += _app_use_tools() + _terminal_tools()
    return common


def _with_screenshot(result: dict[str, Any]) -> dict[str, Any]:
    """app_try's screenshot goes back as an image, so it is looked at and not only saved."""
    ui = result["structuredContent"].get("ui")
    path = ui.get("screenshot") if isinstance(ui, dict) else None
    if path and Path(path).is_file():
        result["content"].append({"type": "image", "mimeType": "image/png",
                                  "data": base64.b64encode(Path(path).read_bytes()).decode("ascii")})
    return result


async def _image_result(arguments: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    if not getattr(args, "workflow_schema", None) or arguments:
        raise ValueError("Image inspection is unavailable for this workflow or arguments")
    await task_service.validate_execution_authority(
        args.task_id, attempt_id=args.attempt_id,
        execution_run_id=args.run_id, claim_token=args.claim_token,
    )
    async with session_scope() as session:
        run = await session.get(TaskExecutionRun, args.run_id)
        if (run is None or run.task_id != args.task_id
                or "task.context.images@2" not in validate_pinned_workflow(dict(run.configuration_json or {}))["capabilities"]):
            raise ValueError("This run is not an image-capable workflow")
        context_run_id = await session.scalar(select(TaskContextRequest.execution_run_id).join(
            TaskExecutionRun, TaskExecutionRun.id == TaskContextRequest.execution_run_id).where(
                TaskContextRequest.task_id == args.task_id, TaskExecutionRun.ordinal <= run.ordinal
            ).order_by(TaskExecutionRun.ordinal.desc()).limit(1))
        requests = list((await session.execute(select(TaskContextRequest).where(
            TaskContextRequest.execution_run_id == context_run_id).order_by(TaskContextRequest.capture_id))).scalars().all())
        if not requests or any(request.state != "ready" or request.blob_id is None for request in requests):
            raise ValueError("This run has no complete validated screen collection")
        context_run = await session.get(TaskExecutionRun, context_run_id)
        manifest = (context_run.configuration_json or {}).get("screen_context", {})
        content, images, seen = [], [], {}
        for request in requests:
            blob = await session.get(TaskContextBlob, request.blob_id)
            if blob is None or blob.mime_type != "image/jpeg" or blob.byte_length > 5 * 1024 * 1024:
                raise ValueError("Validated screen context is unavailable")
            storage_root = settings.task_context_blobs_path
            path = Path(blob.storage_path)
            if path.is_symlink() or not path.resolve().is_relative_to(storage_root):
                raise ValueError("Screen context storage is outside the private root")
            data = path.read_bytes()
            if len(data) != blob.byte_length or sha256(data).hexdigest() != blob.sha256:
                raise ValueError("Screen context checksum is invalid")
            roles = [image for image in manifest.get("images", []) if image["capture_id"] == request.capture_id]
            if blob.sha256 not in seen:
                seen[blob.sha256] = len(seen)
                content.extend([{"type": "text", "text": json.dumps({"image_index": seen[blob.sha256],
                    "roles": roles, "instruction": "Select relevant context using the user request. Do not silently merge conflicting screen contents."})},
                    {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/jpeg"}])
            images.append({"roles": roles, "image_index": seen[blob.sha256],
                "context_reference": f"context://{blob.id}", "sha256": blob.sha256,
                "width": blob.width, "height": blob.height, "capture_id": request.capture_id})
        content.append({"type": "text", "text": json.dumps({"images": images, "missing_roles": manifest.get("missing_roles", [])})})
        return {"content": content, "structuredContent": {"schema": "task-screen-context.v2",
            "images": images, "missing_roles": manifest.get("missing_roles", [])}, "isError": False}



async def _call(name: str, arguments: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    workflow_schema = getattr(args, "workflow_schema", None)
    allowed = set()
    if workflow_schema:
        async with session_scope() as session:
            run = await session.get(TaskExecutionRun, args.run_id)
            if run is None or run.task_id != args.task_id:
                raise ValueError("Workflow run does not belong to this task")
            profile = validate_pinned_workflow(dict(run.configuration_json or {}))
            if profile["output_schema"] != workflow_schema:
                raise ValueError("Workflow schema does not match this run")
            allowed = set(workflow_tools(profile))
            if (run.configuration_json or {}).get("result", {}).get("mode") == "answer":
                allowed.discard("result_publish")
    if workflow_schema and name not in allowed:
        raise ValueError("Tool is not allowlisted for this workflow")
    if name in {"task_question", "task_finish"}:
        blocking = arguments.pop("blocking", True) if name == "task_question" else True
        expected = {"questions", "operation_key"} if name == "task_question" else {"summary", "status", "operation_key"}
        if not isinstance(blocking, bool) or set(arguments) != expected or any(
                not isinstance(value, str) or not value.strip()
                for field, value in arguments.items() if field != "questions"):
            raise ValueError("Question/finish arguments are invalid")
        key = arguments["operation_key"]
        if len(key) > 100:
            raise ValueError("Operation key is too long")
        fence = dict(attempt_id=args.attempt_id, execution_run_id=args.run_id, claim_token=args.claim_token)
        if name == "task_question":
            question = await task_service.ask_question(args.task_id, questions=arguments["questions"],
                blocking=blocking, idempotency_key=f"workflow:{args.run_id}:{key}", **fence)
            if not blocking:
                return {"status": "asked", "question_id": question.id,
                        "next": "Continue on your recommended option; adjust when the answer arrives."}
            return {"status": "waiting_for_input", "question_id": question.id}
        if not workflow_schema and arguments["status"] == "completed":
            async with session_scope() as session:
                run = await session.get(TaskExecutionRun, args.run_id)
                intent = (run.configuration_json or {}).get("result") if run else None
                if intent and intent.get("mode") != "answer":
                    raise ValueError("Return the complete document in the final assistant message for publication")
        await task_service.complete(args.task_id, summary=arguments["summary"], status=arguments["status"],
            final_text=arguments["summary"] if arguments["status"] == "completed" else None,
            workflow_answer=True, idempotency_key=f"workflow:{args.run_id}:{key}", **fence)
        return {"status": arguments["status"]}
    if name == "core_instance":
        await task_service.validate_execution_authority(args.task_id, attempt_id=args.attempt_id,
            execution_run_id=args.run_id, claim_token=args.claim_token)
        from app.services.test_instance import TestInstance
        target = TestInstance(args.workspace, args.task_id)
        action = arguments.get("action")
        if set(arguments) - {"action", "fresh_data"} or action not in {"start", "stop", "status"}:
            raise ValueError("core_instance takes action start, stop or status")
        if action == "start":
            return await asyncio.to_thread(target.start, fresh_data=arguments.get("fresh_data") is True)
        return target.stop() if action == "stop" else target.status()
    if name in {"core_checkout", "core_deploy", "core_merge", "core_android"}:
        await task_service.validate_execution_authority(args.task_id, attempt_id=args.attempt_id,
            execution_run_id=args.run_id, claim_token=args.claim_token)
        return await _core_change_call(name, arguments, args)
    if name in {"app_list", "app_call"}:
        await task_service.validate_execution_authority(args.task_id, attempt_id=args.attempt_id,
            execution_run_id=args.run_id, claim_token=args.claim_token)
        return await _app_use_call(name, dict(arguments), args)
    if name == "app_change":
        app_ref, change = arguments.get("app"), arguments.get("request")
        if (set(arguments) != {"app", "request"} or not isinstance(app_ref, str) or not app_ref.strip()
                or not isinstance(change, str) or not change.strip()):
            raise ValueError("app_change needs app and request")
        from app.services.tasks.app_changes import request_change
        return await request_change(args.task_id, app_ref.strip(), change, fence=dict(
            attempt_id=args.attempt_id, execution_run_id=args.run_id, claim_token=args.claim_token))
    if name.startswith("debug_"):
        await task_service.validate_execution_authority(args.task_id, attempt_id=args.attempt_id,
            execution_run_id=args.run_id, claim_token=args.claim_token)
        return await _debug_call(name, dict(arguments), args)
    if name == "start_core_change":
        await task_service.validate_execution_authority(args.task_id, attempt_id=args.attempt_id,
            execution_run_id=args.run_id, claim_token=args.claim_token)
        return await _start_core_change(arguments, args)
    if name in {"app_checkout", "app_check", "app_catalog", "app_try", "app_review", "review_material"}:
        await task_service.validate_execution_authority(args.task_id, attempt_id=args.attempt_id,
            execution_run_id=args.run_id, claim_token=args.claim_token)
        return await _app_package_call(name, arguments, args)
    if name == "result_publish":
        if workflow_schema is None:
            raise ValueError("Result publication is not allowlisted for this profile")
        if "operation_key" not in arguments:
            raise ValueError("Result publication has missing or unsupported arguments")
        content = {field: value for field, value in arguments.items() if field not in {"operation_key", "base_revision"}}
        key = arguments["operation_key"]
        if workflow_schema == "app-review.v1":
            from app.services import app_reviews
            from app.services.results.types import AppReview
            AppReview.model_validate(content)
            await app_reviews.check_complete(args.task_id, content)
            # The task page shows the body: the findings belong in it.
            if content["findings"]:
                content["body"] += "\n\n" + app_reviews.findings_text(content["findings"])
        if workflow_schema == PAGE_OUTPUT:
            content = await _page_content(content, args)
        if workflow_schema == "app-build.v1":
            try:
                await task_service.validate_execution_authority(args.task_id, attempt_id=args.attempt_id,
                    execution_run_id=args.run_id, claim_token=args.claim_token)
            except ValueError:
                # Without authority nothing is installed; only replaying the
                # completed publication can still succeed below.
                content.update(_package_identity(args))
                content["body"] = str(content.get("body") or "") + _install_notes(args)
            else:
                installed = await _install_built_app(args)
                if "problems" in installed:
                    return installed
                content.update(installed)
                content["body"] = str(content.get("body") or "") + _install_notes(args)
        await task_service.complete(
            args.task_id, summary=content["title"], idempotency_key=f"workflow:{args.run_id}:{key}",
            workflow_result=content, workflow_operation_key=key,
            workflow_base_revision=arguments.get("base_revision"),
            attempt_id=args.attempt_id, execution_run_id=args.run_id,
            claim_token=args.claim_token,
        )
        return {"status": "completed", "schema": workflow_schema, "title": content["title"]}
    if name == "task_context_images":
        raise ValueError("Image content is available only as the typed MCP image response")
    if name == "task_history":
        for field in ("after_sequence", "event_sequence", "turn_sequence", "byte_offset"):
            value = arguments.get(field, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field} must be a nonnegative integer")
        selectors = sum(field in arguments for field in ("event_sequence", "turn_sequence", "artifact_id"))
        if selectors > 1:
            raise ValueError("Select one original evidence item at a time")
        await task_service.validate_execution_authority(
            args.task_id,
            attempt_id=args.attempt_id,
            execution_run_id=args.run_id,
            claim_token=args.claim_token,
        )
        if "turn_sequence" in arguments or "artifact_id" in arguments:
            async with session_scope() as session:
                if "turn_sequence" in arguments:
                    turn = (await session.execute(select(TaskTurn).where(
                        TaskTurn.task_id == args.task_id,
                        TaskTurn.sequence == arguments["turn_sequence"],
                    ))).scalar_one_or_none()
                    if turn is None:
                        raise ValueError("Turn does not belong to this task")
                    evidence = {"kind": "turn", "sequence": turn.sequence,
                                "role": turn.role, "content": turn.content,
                                "artifact_reference": turn.artifact_reference}
                else:
                    artifact_id = arguments["artifact_id"]
                    if not isinstance(artifact_id, str) or not artifact_id:
                        raise ValueError("artifact_id must be a non-empty string")
                    artifact = (await session.execute(select(TaskArtifact).where(
                        TaskArtifact.task_id == args.task_id,
                        TaskArtifact.id == artifact_id,
                    ))).scalar_one_or_none()
                    if artifact is None:
                        raise ValueError("Artifact does not belong to this task")
                    evidence = {"kind": "artifact", "id": artifact.id,
                                "type": artifact.artifact_type,
                                "content_text": artifact.content_text,
                                "content_json": artifact.content_json,
                                "uri": artifact.uri}
            encoded = json.dumps(evidence, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            offset = arguments.get("byte_offset", 0)
            if offset > len(encoded):
                raise ValueError("byte_offset exceeds evidence payload")
            end = min(offset + 48_000, len(encoded))
            return {"evidence_json_chunk": encoded[offset:end].decode("ascii"),
                    "byte_offset": offset, "next_byte_offset": end,
                    "total_bytes": len(encoded), "sha256": sha256(encoded).hexdigest()}
        if "event_sequence" in arguments:
            sequence = arguments["event_sequence"]
            if sequence < 1:
                raise ValueError("event_sequence must be positive")
            async with session_scope() as session:
                event = (await session.execute(select(TaskEvent).where(
                    TaskEvent.task_id == args.task_id, TaskEvent.sequence == sequence
                ))).scalar_one_or_none()
            if event is None:
                raise ValueError("Event does not belong to this task")
            encoded = json.dumps(event.payload_json, ensure_ascii=True, separators=(",", ":")).encode("ascii")
            offset = arguments.get("byte_offset", 0)
            if offset > len(encoded):
                raise ValueError("byte_offset exceeds event payload")
            end = min(offset + 48_000, len(encoded))
            return {
                "sequence": sequence, "payload_json_chunk": encoded[offset:end].decode("ascii"),
                "byte_offset": offset, "next_byte_offset": end,
                "total_bytes": len(encoded), "sha256": sha256(encoded).hexdigest(),
            }
        cursor = arguments.get("after_sequence", 0)
        async with session_scope() as session:
            from sqlalchemy import func
            latest = int((await session.execute(select(func.max(TaskEvent.sequence)).where(
                TaskEvent.task_id == args.task_id))).scalar_one_or_none() or 0)
            events = list((await session.execute(select(TaskEvent).where(TaskEvent.task_id == args.task_id,
                TaskEvent.sequence > cursor, TaskEvent.event_type != "agent.native.event")
                .order_by(TaskEvent.sequence).limit(20))).scalars().all())
            native_research = list((await session.execute(select(TaskEvent).where(TaskEvent.task_id == args.task_id,
                TaskEvent.event_type.in_(["agent.native.item", "agent.native.subagent.item"]),
                TaskEvent.payload_json["item"]["type"].as_string() == "webSearch")
                .order_by(TaskEvent.sequence.desc()).limit(20))).scalars().all())
            from app.services.native_research import is_research_event
            native_research = [{"source_event_sequence": event.sequence, "run_id": event.execution_run_id,
                "item": event.payload_json["item"]} for event in native_research if is_research_event(event)][:20]
        result: list[dict[str, Any]] = []
        used = 0
        for event in events:
            payload = event.payload_json
            encoded = json.dumps(payload, ensure_ascii=False)
            size = len(encoded.encode("utf-8"))
            if result and used + size > 128_000:
                break
            result.append({
                "sequence": event.sequence,
                "run_id": event.execution_run_id,
                "type": event.event_type,
                "payload": payload if size <= 128_000 else None,
                "payload_oversize": size > 128_000,
            })
            used += min(size, 128_000)
        next_cursor = result[-1]["sequence"] if result and (len(events) == 20 or len(result) < len(events)) else latest
        from app.services.results.contract import context_result, maintained_view
        async with session_scope() as session:
            maintained_result = await context_result(session, args.task_id, args.run_id)
        maintained = await maintained_view(maintained_result, content_limit=300_000)
        return {"events": result, "native_research": native_research, "maintained_result": maintained, "next_cursor": next_cursor,
                "latest_sequence": latest, "has_more": next_cursor < latest}
    raise ValueError("Tool is not allowlisted")


async def _app_package_call(name: str, arguments: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    from app import app_platform

    package = args.workspace / APP_PACKAGE_DIR
    if name == "app_check":
        return await app_platform.check_package(package, screenshots=args.workspace / APP_CHECK_DIR)
    if name == "app_try":
        if set(arguments) - {"calls", "steps", "device", "open", "files"}:
            raise ValueError("app_try takes calls, steps, device, open and files")
        return await _try_app(package, arguments, args)
    if name == "review_material":
        from app.services import app_reviews
        if arguments:
            raise ValueError("review_material takes no arguments")
        return await app_reviews.material(args.task_id, args.workspace)
    if name == "app_review":
        notes = arguments.get("notes", "")
        if set(arguments) - {"notes"} or not isinstance(notes, str):
            raise ValueError("app_review takes notes")
        return await _review_app(package, notes, args)
    if name == "app_catalog":
        if arguments:
            raise ValueError("app_catalog takes no arguments")
        return await app_platform.data_catalog()
    reference = arguments.get("app")
    if set(arguments) != {"app"} or not isinstance(reference, str) or not reference.strip():
        raise ValueError("app_checkout needs the app's slug or title")
    try:
        app = await app_platform.find_app(reference)
    except app_platform.AppNotFound:
        return {"found": False, "apps": [item.slug for item in await app_platform.list_apps()]}
    if not (package / "cockpit-app.json").is_file():
        await app_platform.checkout(app.slug, package)
    status = await app_platform.status(app.slug)
    from app.services import app_plans, app_reviews
    plan = {} if await app_reviews.specification(args.run_id) else await app_plans.check_out(app.slug, args.workspace)
    return {"found": True, "path": APP_PACKAGE_DIR, **status, "next_version": app.version + 1, **plan}


async def _core_change_call(name: str, arguments: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    from app.services.core_changes import CoreChange

    change = CoreChange(args.workspace, args.task_id)
    fence = dict(attempt_id=args.attempt_id, execution_run_id=args.run_id, claim_token=args.claim_token)
    if name == "core_checkout":
        if arguments:
            raise ValueError("core_checkout takes no arguments")
        task = (await task_service.get_task(args.task_id)).task
        return await asyncio.to_thread(change.checkout, task.title or task.goal)
    if name == "core_deploy":
        summary, retry = arguments.get("summary"), arguments.get("retry", False)
        if (set(arguments) - {"summary", "retry"} or not isinstance(summary, str) or not summary.strip()
                or not isinstance(retry, bool)):
            raise ValueError("core_deploy needs a summary (and optionally retry)")
        return await change.deploy(summary, fence=fence, retry=retry)
    if name == "core_android":
        if set(arguments) != {"action"} or arguments["action"] not in {"check", "publish"}:
            raise ValueError("core_android takes action check or publish")
        return await change.android(arguments["action"])
    if arguments:
        raise ValueError("core_merge takes no arguments")
    return await change.merge()


async def _start_core_change(arguments: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """An app repair found the cause in the core: a change_core task fixes it there (no question asked)."""
    summary, evidence = arguments.get("summary"), arguments.get("evidence")
    if (set(arguments) != {"summary", "evidence"} or not isinstance(summary, str) or not summary.strip()
            or not isinstance(evidence, str)):
        raise ValueError("start_core_change needs summary and evidence")
    fence = dict(attempt_id=args.attempt_id, execution_run_id=args.run_id, claim_token=args.claim_token)
    key = sha256("|".join((summary.strip(), evidence.strip())).encode("utf-8")).hexdigest()[:16]
    snapshot = await task_service.dispatch(
        goal=(f"Fix Jarvis itself. An app repair (task {args.task_id[:8]}) found that the cause of an app's "
              f"problem is in the core: {summary.strip()} Evidence: {evidence.strip()[:3000]} Fix it in the core, "
              "with a regression test; decide everything yourself and ask the owner only for a significant "
              "subjective decision."),
        origin_surface="healer", execution_kind="workflow",
        execution_config={"definition": "change_core@1"},
        presentation_policy="silent", idempotency_key=f"escalate:{args.task_id}:{key}",
        title="Fix: " + " ".join(summary.split())[:100])
    await task_service.publish_progress(args.task_id, summary=(
        f"The cause is in Jarvis itself; started a core fix ({snapshot.task.id[:8]})."),
        idempotency_key=f"escalate:{args.task_id}:{key}", **fence)
    return {"status": "started", "task_id": snapshot.task.id, "next": (
        "Finish this repair with result_publish (or task_finish when nothing in the app changed): say that the "
        "cause is in the core and a core fix was started. Change the app only when a safe app-side step is "
        "still worth it.")}


def _package_identity(args: argparse.Namespace) -> dict[str, Any]:
    try:
        manifest = json.loads((args.workspace / APP_PACKAGE_DIR / "cockpit-app.json").read_text(encoding="utf-8"))
        return {"slug": manifest["slug"], "version": manifest["version"]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("The app package has no readable manifest") from exc


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


async def _try_app(package: Path, arguments: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """Run ./app for real and remember what was tried on this exact package."""
    from app import app_platform

    from app.services.tasks.worker_access import denied
    files = {str(name): Path(str(path)).resolve() for name, path in (arguments.get("files") or {}).items()}
    for path in files.values():
        if reason := denied(path):
            return {"ok": False, "problems": [reason]}
    report = await app_platform.try_package(
        package, calls=list(arguments.get("calls") or []), steps=list(arguments.get("steps") or []),
        device=arguments.get("device"), target=arguments.get("open"), files=files, screenshots=args.workspace / APP_TRY_DIR)
    if "ui" not in report:
        return report  # nothing ran
    digests = app_platform.tried_digests(package)
    record = _read_json(args.workspace / APP_TRIED_FILE)
    if record.get("functions_digest") != digests["functions"]:
        record["functions"] = {}
    tried = dict(record.get("functions") or {})
    for call in [*report["calls"]]:
        tried[call["function"]] = None if call["ok"] else call["error"]
    for spec, seeded in zip(_read_json(package / "cockpit-app.json").get("seed") or [], report["seed"]):
        if "ok" in seeded:
            tried[spec["function"]] = None if seeded["ok"] else seeded["error"]
    record = {"functions": tried, "functions_digest": digests["functions"], "package": digests["package"]}
    (args.workspace / APP_TRIED_FILE).write_text(json.dumps(record), encoding="utf-8")
    return report


async def _untried(package: Path, args: argparse.Namespace) -> list[str]:
    from app import app_platform
    try:
        current = (await app_platform.get_active(_package_identity(args)["slug"])).package_path
    except app_platform.AppNotFound:
        current = None
    return app_platform.untried(package, _read_json(args.workspace / APP_TRIED_FILE), current)


async def _review_app(package: Path, notes: str, args: argparse.Namespace) -> dict[str, Any]:
    """A review needs a package that is ready; the outcome of one that ended needs nothing more."""
    from app import app_platform
    from app.services import app_reviews

    found = await app_reviews.reviews(args.task_id, args.run_id)
    starts = not found.running and (found.latest is None or found.latest["package"] != app_reviews.digest(package))
    if starts and len(found.done) < app_reviews.MAX_REVIEWS and await app_reviews.specification(args.run_id):
        app_reviews.read_requirements(args.workspace, await app_reviews.specification(args.run_id))
        report = await app_platform.check_package(package, screenshots=args.workspace / APP_CHECK_DIR)
        problems = report["problems"] if not report["ok"] else await _untried(package, args)
        if problems:
            return {"status": "not_ready", "problems": problems}
    return await app_reviews.request_review(args, package, notes=notes)


async def _page_content(content: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    """A plan has numbered requirements, and stays the plan of its app when it is revised."""
    from app import app_platform
    from app.db.tables import TaskExecutionRun, TaskResult
    from app.services import app_plans

    content = {key: value for key, value in content.items() if key != "plan"}
    async with session_scope() as session:
        run = await session.get(TaskExecutionRun, args.run_id)
        if ((run.configuration_json or {}) if run else {}).get("definition") != app_plans.PLAN_WORKFLOW:
            return content
        key = (await session.execute(select(TaskResult.record_key).where(
            TaskResult.task_id == args.task_id).limit(1))).scalar_one_or_none()
    app_plans.check(content)
    record = await app_platform.get_record("pages", "page", key) if key else None
    plan = record["value"].get("plan") if record else None
    return {**content, **({"plan": plan} if plan else {})}


def _install_notes(args: argparse.Namespace) -> str:
    """What the install itself found, added to the report; a replayed publication adds the same."""
    noted = _read_json(args.workspace / APP_INSTALL_FILE)
    lines = noted.get("lines") if noted.get("run") == args.run_id else None
    return "\n\n" + "\n".join(lines) if lines else ""


async def _install_built_app(args: argparse.Namespace) -> dict[str, Any]:
    """Install ./app when it passes the check; returns the installed identity or the problems."""
    from app import app_platform

    package = args.workspace / APP_PACKAGE_DIR
    report = await app_platform.check_package(package, screenshots=args.workspace / APP_CHECK_DIR)
    if not report["ok"]:
        return {"status": "not_installed", "problems": report["problems"],
                "tests": [{key: test[key] for key in ("name", "ok", "error", "problems")} for test in report["tests"]]}
    from app.services import app_plans, app_reviews
    record = _read_json(args.workspace / APP_TRIED_FILE)
    problems = await _untried(package, args) + app_plans.problems(args.workspace)
    review_lines: list[str] = []
    if not problems:
        problems, review_lines = await app_reviews.gate(args, package)
    if problems:
        return {"status": "not_installed", "problems": problems, "tests": []}
    try:
        installed = await app_platform.install_package(package)
    except app_platform.ManifestError as exc:
        return {"status": "not_installed", "problems": [str(exc)], "tests": []}
    seeds = await app_platform.run_seeds(installed)
    noted = _read_json(args.workspace / APP_INSTALL_FILE)
    lines = list(noted.get("lines") or []) if noted.get("run") == args.run_id else []
    lines += [app_platform.report_line(seed) for seed in seeds if seed["status"] != "failed"]
    functions = installed.manifest.get("functions") or {}
    lines += [line for name, error in sorted((record.get("functions") or {}).items())
              if error and (functions.get(name) or {}).get("effect") == "none"
              and (line := f"Failed when tried for real: {name}: {error}"[:500]) not in lines]
    review_lines = [*review_lines, *await app_reviews.plan_lines(args, package, installed.slug)]
    lines += [line for line in review_lines if line not in lines]
    (args.workspace / APP_INSTALL_FILE).write_text(
        json.dumps({"run": args.run_id, "lines": app_reviews.clipped(lines)}), encoding="utf-8")
    failed = [seed for seed in seeds if seed["status"] == "failed"]
    if failed:
        return {"status": "installed_without_its_data", "version": installed.version, "problems": [
            f"Seed {seed['seed']} failed: {seed['error']}. Fix it, raise the version and publish again."
            for seed in failed]}
    return {"slug": installed.slug, "version": installed.version}


async def _handle(request: dict[str, Any], args: argparse.Namespace) -> dict[str, Any] | None:
    request_id = request.get("id")
    if request_id is None:
        return None
    method = request.get("method")
    if method == "initialize":
        version = (request.get("params") or {}).get("protocolVersion") or "2024-11-05"
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "jarvis-task", "version": "1"},
        }
    elif method == "tools/list":
        capabilities = json.loads(args.workflow_capabilities) if getattr(args, "workflow_capabilities", "") else None
        result = {"tools": await _tool_catalog(getattr(args, "workflow_schema", None), capabilities, getattr(args, "answer_only", False))}
    elif method == "tools/call":
        params = request.get("params") or {}
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        try:
            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be an object")
            result = (
                await _image_result(arguments, args)
                if name == "task_context_images" else _with_screenshot(_result(await _call(name, arguments, args)))
            )
        except Exception as exc:
            result = _result({"error": type(exc).__name__, "detail": str(exc)[:250]}, error=True)
    elif method in {"resources/list", "prompts/list"}:
        result = {"resources" if method == "resources/list" else "prompts": []}
    elif method == "ping":
        result = {}
    else:
        return {
            "jsonrpc": "2.0", "id": request_id,
            "error": {"code": -32601, "message": "Method not found"},
        }
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


async def _main() -> None:
    # MCP stdio is UTF-8, regardless of Windows' default console code page.
    # Otherwise native Unicode tool arguments become mojibake before validation.
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    args = _parser().parse_args()
    settings.task_project_roots = args.project_roots
    if args.workflow_schema:
        settings.task_workflow_allowlist = args.workflow_allowlist
    if args.context_blobs_dir:
        settings.task_context_blobs_dir = args.context_blobs_dir
    if args.apps_database_url:
        settings.apps_database_url = args.apps_database_url
    if args.apps_dir:
        settings.apps_dir = args.apps_dir
    initialize_engine(args.database_url)
    try:
        while True:
            line = await asyncio.to_thread(sys.stdin.readline)
            if not line:
                return
            try:
                response = await _handle(json.loads(line), args)
            except Exception as exc:
                response = {
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32603, "message": type(exc).__name__},
                }
            if response is not None:
                sys.stdout.write(json.dumps(response, ensure_ascii=True, separators=(",", ":")) + "\n")
                sys.stdout.flush()
    finally:
        await close_engine()


if __name__ == "__main__":
    asyncio.run(_main())
