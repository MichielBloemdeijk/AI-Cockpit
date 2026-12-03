"""Authorization-reviewed tools shared by Jarvis voice providers."""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from app.services.jarvis.brain import ALLOWED_SHELL_TOOLS
from app.services.tasks.workflows import INTERNAL_WORKFLOWS, enabled_workflows
from app.services.tasks.vocabulary import CONTROL_ACTIONS, TASK_IMPORTANCE


def get_jarvis_tool_definitions(provider: str = "openai") -> list[dict[str, Any]]:
    """Return an isolated copy of the canonical restricted tool catalog."""
    if provider not in {"openai", "openai_live"}:
        raise ValueError(f"Unsupported Jarvis voice provider: {provider}")
    return deepcopy(_canonical_tools())


def _canonical_tools() -> list[dict[str, Any]]:
    from app.services.tasks.execution_preferences import TIER_SCHEMA, preferences_schema
    from app.services.tasks.model_tiers import EFFORTS, TIERS, permitted_models
    from app.services.results.contract import ResultRequest
    result_request_schema = ResultRequest.model_json_schema()
    # General agents publish pages; a workflow's result kind comes from its
    # pinned definition, never from here.
    result_request_schema["description"] = (
        "Use new for a result the user wants to see or keep: a visual page by default, or format document for "
        "text shown exactly as written. Use answer for a quick answer, or update to revise the task's existing result; "
        "result_id and expected_revision are optional."
    )
    execution_preferences = {"execution_preferences": preferences_schema(),
        "intent_id": {"type": "string", "minLength": 1, "maxLength": 128,
                      "description": "Stable per-outcome ID within this user turn; share across admission routes."}}
    screen_definitions: list[str] = []
    available = [loaded for loaded in enabled_workflows() if loaded.id not in INTERNAL_WORKFLOWS]
    for loaded in available:
        screen_definitions.append(f"{loaded.id}@{loaded.version}")
    object_schema = {"type": "object", "properties": {}, "additionalProperties": False}
    task_reference = {
        "type": "string",
        "description": "Natural reference such as this task, last completed task, or wake-word task. Never ask for an ID.",
    }
    reminder_timing = {
        "oneOf": [
            {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["after"]},
                    "seconds": {"type": "integer", "minimum": 1, "maximum": 31_536_000},
                },
                "required": ["kind", "seconds"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["local"]},
                    "date": {"type": "string", "description": "Optional YYYY-MM-DD local date."},
                    "time": {"type": "string", "description": "Local wall-clock time, for example 14:30."},
                    "time_zone": {"type": "string", "description": "Optional IANA timezone when different from the active device."},
                },
                "required": ["kind", "time"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["instant"]},
                    "due_at": {"type": "string", "description": "ISO-8601 instant with an explicit UTC offset."},
                },
                "required": ["kind", "due_at"],
                "additionalProperties": False,
            },
        ]
    }
    session_images_schema = {
        "type": "array", "items": {"type": "integer", "minimum": 1}, "maxItems": 20,
        "description": ("Numbers of session images the worker needs (screens the owner looked at or images they "
                        "pasted, from the session image list), for example every screen they said they liked. "
                        "The worker gets them as files. Omit when none are needed."),
    }
    tools = [
        {
            "type": "function",
            "name": "dispatch_task",
            "description": "After listening to the complete request, delegate substantial work to a durable background task and briefly confirm admission. Give goal, a short title and intent_id; omit other optional fields unless the request needs them. When the user wants to see or keep the result, request result mode new: it becomes a page that opens when it is ready (visual by default, format document when they ask for a document or exact text). A quick answer needs no result; it stays in the task history. Never use it to change an existing result; continue that result's task instead.",
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string"},
                    "title": {"type": "string", "description": "A 2-6 word name for the task list, naming what it is about (for example: iPhone 18 vs Pixel 11)."},
                    "result": result_request_schema,
                    **execution_preferences,
                    "images": session_images_schema,
                    "importance": {"type": "string", "enum": ["low", "normal", "high"]},
                    "presentation_policy": {"type": "string", "enum": ["critical_only", "follow_progress", "silent"]},
                    "targets": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "resource_type": {"type": "string"},
                                "resource_key": {"type": "string"},
                                "mutable": {"type": "boolean"},
                            },
                            "required": ["resource_type", "resource_key"],
                        },
                    },
                },
                "required": ["goal", "intent_id"],
            },
        },
        {"type": "function", "name": "list_tasks", "description": "List recent active or historical tasks.", "parameters": object_schema},
        {
            "type": "function",
            "name": "get_task",
            "description": "Read a task using a natural reference.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_reference": task_reference,
                    "include_diagnostics": {
                        "type": "boolean",
                        "description": "True only when the user explicitly asks for technical failure details or the raw error.",
                    },
                },
                "required": ["task_reference"],
            },
        },
        {
            "type": "function",
            "name": "set_task_update_policy",
            "description": "Change whether a task proactively reports ordinary progress. Critical outcomes remain enabled unless silent is selected.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_reference": task_reference,
                    "presentation_policy": {"type": "string", "enum": ["critical_only", "follow_progress", "silent"]},
                },
                "required": ["task_reference", "presentation_policy"],
            },
        },
        {
            "type": "function",
            "name": "answer_task_question",
            "description": "Answer a pending question using a natural task reference, with only what the user decided. When it offers options, read them briefly and pass the chosen option's exact label, or the user's own words; answer every question of a group in one text. Permission questions require the user's explicit approve or deny decision about the displayed exact action; never approve them yourself.",
            "parameters": {
                "type": "object",
                "properties": {"task_reference": task_reference,
                    "question": {"type": ["string", "null"], "default": None,
                        "description": "Omit/null when this task has one pending question."}, "answer": {"type": "string"}},
                "required": ["task_reference", "answer"],
            },
        },
        {
            "type": "function",
            "name": "cancel_task",
            "description": "Cancel an unambiguous task using a natural reference.",
            "parameters": {"type": "object", "properties": {"task_reference": task_reference}, "required": ["task_reference"]},
        },
        {
            "type": "function",
            "name": "continue_task",
            "description": "Add a follow-up to the same task. While it is still working, the content reaches the agent at once, as a remark it takes into its current work; give only content then. On a build that is still being briefed it adds the content to the brief and starts nothing. When the task has a result (a recipe, document or other record in one of the user's apps), omitting result revises that record in place (the way to edit, extend or correct an existing result). Select result mode answer for a question that changes nothing, or new for a separate additional result.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_reference": task_reference,
                    "content": {"type": "string"},
                    "result": result_request_schema,
                    "images": session_images_schema,
                    **execution_preferences,
                    "screen_context_mode": {"anyOf": [{"type": "string", "enum": ["activation", "fresh"]}, {"type": "null"}],
                        "default": None, "description": "Omit/null to reuse retained context for ordinary follow-ups. Select activation/fresh only when the user explicitly requests newly captured screen context."},
                    "capture_id": {"type": ["string", "null"], "minLength": 1, "default": None},
                },
                "required": ["task_reference", "content", "intent_id"],
            },
        },
        {
            "type": "function",
            "name": "control_task",
            "description": "Change a task's importance, yield, suspend, resume, retry, restart or cancel it. Retry and restart rerun the same request; the reason is only for the audit trail and changes nothing in it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_reference": task_reference,
                    "action": {
                        "type": "string",
                        "enum": list(CONTROL_ACTIONS),
                    },
                    "importance": {"type": "string", "enum": list(TASK_IMPORTANCE)},
                    "immediate": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["task_reference", "action", "reason"],
            },
        },
        {
            "type": "function",
            "name": "create_reminder",
            "description": "Create a one-shot durable reminder.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "The reminder subject. Omit when the user gave only a time."},
                    "timing": reminder_timing,
                    "allow_duplicate": {"type": "boolean", "description": "True only when the user explicitly asks for another separate identical reminder."},
                },
                "required": ["timing"],
            },
        },
        {"type": "function", "name": "list_reminders", "description": "List durable reminders.", "parameters": object_schema},
        {
            "type": "function",
            "name": "get_attention_checklist",
            "description": (
                "Read pending Jarvis updates. Do not read internal identifiers aloud. "
                "Quiet context does not require an immediate announcement."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "cursor": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                },
            },
        },
        {
            "type": "function",
            "name": "history_grep",
            "description": "Search local conversation, task, and approved-memory history with restricted rg syntax.",
            "parameters": {"type": "object", "properties": {"argv": {"type": "string"}}, "required": ["argv"]},
        },
        {
            "type": "function",
            "name": "set_jarvis_voice",
            "description": "Select Jarvis voice; Marin is feminine and Cedar masculine.",
            "parameters": {"type": "object", "properties": {"voice": {"type": "string", "enum": ["marin", "cedar"]}}, "required": ["voice"]},
        },
        {"type": "function", "name": "model_tiers", "description": (
            "Which model and effort the small, normal and large tiers use. Without arguments it tells; with a tier it "
            "changes that tier for everything from now on, only when the user asks for that. For one task, give "
            "that task a tier instead."),
            "parameters": {"type": "object", "properties": {
                "tier": {"type": "string", "enum": list(TIERS)},
                "model": {"type": "string", "enum": list(permitted_models())},
                "effort": {"type": "string", "enum": list(EFFORTS)},
                "reset": {"type": "boolean", "description": "Put the tier back to its default."},
            }, "additionalProperties": False}},
        {"type": "function", "name": "start_new_jarvis_log", "description": "Close the current Jarvis daily log and start a fresh one.", "parameters": object_schema},
        {
            "type": "function",
            "name": "look_at_screen",
            "description": (
                "See the phone screen the user is looking at now (captured when they started speaking), or earlier "
                "session images by number, attached to this conversation so you can answer from them: who or what "
                "is shown, what an app says, what to tap, or what they mean by 'this one'. Call it whenever seeing "
                "the screen would help with what they said and you have not seen it yet; follow-ups about a screen "
                "you have seen are answered from it. Use start_workflow instead only when the user wants a saved "
                "result such as a recipe, document or research."
            ),
            "parameters": {
                "type": "object",
                "properties": {"question": {"type": "string", "minLength": 1, "maxLength": 1000,
                    "description": "What the user said or asked about the screen, faithful and self-contained."},
                    "images": {"type": "array", "items": {"type": "integer", "minimum": 1}, "maxItems": 6,
                        "description": "Earlier session images to look at again, by number. Omit for the current screen."}},
                "required": ["question"],
            },
        },
        {
            "type": "function",
            "name": "show_on_phone",
            "description": (
                "Switch the phone from whatever app it is in to Jarvis, opened on a task's result in its app (or "
                "the task itself when it has no result yet). Call it when the user asks to show, open or see a result "
                "or task, for example 'show me' or 'open the recipe'. Never open anything unasked. With delivery "
                "link it only sends a notification with the link, for when the user asks for a link."
            ),
            "parameters": {
                "type": "object",
                "properties": {"task_reference": task_reference,
                    "delivery": {"type": "string", "enum": ["open", "link"], "default": "open"}},
                "required": ["task_reference"],
            },
        },
        {
            "type": "function",
            "name": "create_page",
            "description": (
                "Make a visual web page and open it on the phone, in seconds, without a task. Use it when the user "
                "wants something to look at or keep (an overview, diagram, comparison, chart, schedule, plan or small "
                "game) and everything it needs is in the conversation or is lasting general knowledge. Current facts "
                "need dispatch_task with result mode new instead, and so does a request that explicitly asks for a task."
            ),
            "parameters": {
                "type": "object",
                "properties": {"brief": {"type": "string", "minLength": 1, "maxLength": 12000,
                    "description": "What to show, with every fact the page needs. The page's maker sees nothing else."}},
                "required": ["brief"],
            },
        },
        {
            "type": "function",
            "name": "change_page",
            "description": (
                "Change a page while the user looks at it, in seconds, including adding a chart or diagram to a long "
                "text page or redesigning it. Omit page_reference for the page they have open. Use it for any change "
                "that needs no new research; new facts need continue_task on its task."
            ),
            "parameters": {
                "type": "object",
                "properties": {"instruction": {"type": "string", "minLength": 1, "maxLength": 4000,
                        "description": "The change, faithful and self-contained, with any facts it needs."},
                    "page_reference": {"type": "string", "description": "The page's key or title, if not the open one."}},
                "required": ["instruction"],
            },
        },
        {
            "type": "function",
            "name": "show_page",
            "description": (
                "Open a page again, or send its link, without changing it. Omit page_reference for the last one. "
                "With delivery link it only sends a notification with the link, for when the user asks for a link."
            ),
            "parameters": {
                "type": "object",
                "properties": {"page_reference": {"type": "string", "description": "The page's key or title."},
                    "delivery": {"type": "string", "enum": ["open", "link"], "default": "open"}},
            },
        },
        {
            "type": "function",
            "name": "undo_page_change",
            "description": "Put a page back as it was before its last change, for 'undo that' or 'put it back'.",
            "parameters": {"type": "object", "properties": {"page_reference": {"type": "string"}}},
        },
        {"type": "function", "name": "end_voice_session", "description": (
            "End this voice conversation so Jarvis goes back to waiting for its wake word. Call it whenever the "
            "user asks to stop, end, close or hang up the session or conversation, says that's all or goodbye, "
            "or asks Jarvis to sleep or disconnect. Only this call ends it; never claim it ended without it."),
            "parameters": object_schema},
        {"type": "function", "name": "list_apps", "description": (
            "List the apps installed in Cockpit, with what each one holds. Use it when the user asks which apps "
            "exist, or before opening or reading one whose name you are unsure of."),
            "parameters": object_schema},
        {"type": "function", "name": "open_app", "description": (
            "Open an installed app on the phone, for example 'open my notes'. Never open anything unasked."),
            "parameters": {"type": "object", "properties": {
                "app": {"type": "string", "description": "The app's name or slug as the user said it."},
            }, "required": ["app"], "additionalProperties": False}},
        {"type": "function", "name": "query_app_data", "description": (
            "Read records from an installed app's data to answer a question about it, for example 'what's on my "
            "notes' or 'which notes are pinned'. Filters compare top-level fields with a value or a range. A cursor in the "
            "result means there are more records: pass it to get the next page before counting or adding up."),
            "parameters": {"type": "object", "properties": {
                "app": {"type": "string", "description": "The app's name or slug."},
                "collection": {"type": "string", "description": "Collection name; may be omitted when the app has one."},
                "where": {"type": "object", "description": (
                    "Optional field filters: a value, for example {\"pinned\": true}, or a range with gte, gt, lt "
                    "and lte, for example {\"date\": {\"gte\": \"2026-01-01\", \"lt\": \"2026-02-01\"}}.")},
                "order": {"type": "string", "description": "Optional field to sort by; prefix '-' for descending."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "cursor": {"type": "string", "description": "The previous page's cursor; keep the same order."},
            }, "required": ["app"], "additionalProperties": False}},
        {"type": "function", "name": "build_app", "description": (
            "Have an app built in the background, or an installed app changed, when the user asks for one, for "
            "example 'make me an app to track my plants' or 'add due dates to my notes'. The builder designs, "
            "tests and installs it. Apps can show a UI, store data and files, and run code on request, on a "
            "schedule or when their data changes, with internet access to the sites they declare. Only for "
            "something that must save data or run on its own: a small game, calculator or other one-off that "
            "needs neither is a create_page. A request that says what the app should do or what should change starts "
            "at once ('track when I water each plant', 'remove the date picker from the food screen'): no "
            "confirmation, no summary back; small gaps get sensible defaults. When it names only a subject and you "
            "would be inventing what the app does ('an app for my plants', 'make my notes better'), set ask_first "
            "with a short draft brief and ask only what is missing, as briefly as a person would ('What should it "
            "do?'): one question, no list of options, nothing that depends on the answer; start it with update_brief as soon as their answers settle "
            "it. When the user asks to build from a document (a path they gave), pass it as specification. When they say to build a plan page ('build it'), pass plan. A "
            "complicated app (several sources or imports, much data, many screens) without a document is planned first: "
            "start_workflow plan_app@1 with everything they said, and say so in one line; a small one needs only its "
            "brief. The user may ask for either. The result's state is all there is: briefed means only a "
            "brief exists, started means the builder has it; nothing is made or installed yet."),
            "parameters": {"type": "object", "properties": {
                "request": {"type": "string", "description": "What the app should do or what should change, in the user's words with any details they gave."},
                "brief": {"type": "string", "description": (
                    "The draft brief in a few short lines: what it will do, the choices that matter and what you "
                    "assume. Markdown lines, no headings.")},
                "specification": {"type": "string", "description": (
                    "The full path of the document to build from, as the user gave it. The builder reads all of it; "
                    "you don't have to.")},
                "plan": {"type": "string", "description": (
                    "The plan page to build from as it is now, by title or key. The build starts at once.")},
                "ask_first": {"type": "boolean", "description": (
                    "Open a brief and ask first, only because the request (or its document) is too vague: an answer "
                    "would change what gets built.")},
                "tier": TIER_SCHEMA,
                "app": {"type": "string", "description": "The installed app to change; omit for a new app."},
                "core": {"type": "boolean", "description": (
                    "The change is to Jarvis or Cockpit itself (voice, tasks, pages, settings, this assistant's own "
                    "behavior), not to an app. It is built on a branch, deployed after the user approves and merged "
                    "when they agree.")},
            }, "required": ["request"], "additionalProperties": False}},
        {"type": "function", "name": "update_brief", "description": (
            "Revise the brief of a build that is still being briefed with what the user just told you, or start "
            "it (start, with the final brief) as soon as their answers settle what to build; no separate go. Give the whole brief each time. "
            "The brief describes only what to build; whether and when to start is the start flag, never a line in it."),
            "parameters": {"type": "object", "properties": {
                "task_reference": task_reference,
                "brief": {"type": "string", "description": "The whole revised brief, in the same short lines."},
                "start": {"type": "boolean", "description": "Hand it to the builder now."},
                "tier": TIER_SCHEMA,
            }, "required": ["task_reference"], "additionalProperties": False}},
        {"type": "function", "name": "fix_app", "description": (
            "Have an installed app repaired in the background, only when something in it is broken (an error, a "
            "crash, wrong results) or app_status shows errors the user wants fixed. Its reported errors are passed "
            "to the builder. A wanted change or new feature, however specific, is build_app with app. When the "
            "user names a document the app should follow, pass it as specification: it becomes a build from that "
            "document, checked against all of it."),
            "parameters": {"type": "object", "properties": {
                "app": {"type": "string", "description": "The app's name or slug."},
                "problem": {"type": "string", "description": "What the user said is wrong, if anything."},
                "specification": {"type": "string", "description": "The full path of a document the app should follow."},
                "tier": TIER_SCHEMA,
            }, "required": ["app"], "additionalProperties": False}},
        {"type": "function", "name": "app_status", "description": (
            "An installed app's versions, records, files, functions (with when scheduled ones run next), "
            "recent function runs and errors it reported. Use it when the user asks whether an app works, "
            "what it did or what changed."),
            "parameters": {"type": "object", "properties": {
                "app": {"type": "string", "description": "The app's name or slug."},
            }, "required": ["app"], "additionalProperties": False}},
        {"type": "function", "name": "read_file", "description": (
            "Read a text file on the user's PC, or list a folder, from the path they gave or pasted: the start and "
            "the headings. Never ask them to upload or paste a file whose path you have."),
            "parameters": {"type": "object", "properties": {
                "path": {"type": "string", "minLength": 1, "maxLength": 1000, "description": "The full path."},
            }, "required": ["path"], "additionalProperties": False}},
        {"type": "function", "name": "check_health", "description": (
            "Jarvis's own health: problems it noticed in itself or the apps (a reply that didn't arrive, a failed "
            "deploy, an app needing setup) and the fixes running for them. Use it when the user asks whether "
            "everything is all right, why something didn't work, or what Jarvis is fixing. Most problems are "
            "fixed in the background without the user; mention only what the result says needs them."),
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}},
        {"type": "function", "name": "manage_app", "description": (
            "Roll an app back to its previous version, reset (delete) its data, or uninstall it. Only when the "
            "user asks for exactly that. Reset and uninstall delete data permanently: confirm with the user "
            "first in a short question, then call this."),
            "parameters": {"type": "object", "properties": {
                "app": {"type": "string", "description": "The app's name or slug."},
                "action": {"type": "string", "enum": ["rollback", "reset", "uninstall"]},
                "collection": {"type": "string", "description": "For reset: only this collection's records."},
                "files": {"type": "boolean", "description": "For reset: also delete the app's stored files."},
            }, "required": ["app", "action"], "additionalProperties": False}},
        {"type": "function", "name": "write_app_data", "description": (
            "Add, change or delete one record in an installed app, as its own screen would, when the user asks for "
            "exactly that, for example 'add milk to my shopping list' or 'mark the fern as watered'. Read the "
            "records first with query_app_data to find the key and fields. Records must fit the app's data shape; "
            "an error says what is wrong. Confirm with the user before deleting."),
            "parameters": {"type": "object", "properties": {
                "app": {"type": "string", "description": "The app's name or slug."},
                "collection": {"type": "string", "description": "Collection name; may be omitted when the app has one."},
                "action": {"type": "string", "enum": ["add", "update", "delete"],
                           "description": "add a new record, update fields of an existing one, or delete one."},
                "key": {"type": "string", "description": "The record's key; required for update and delete."},
                "value": {"type": "object", "description": "add: the whole record. update: only the fields to change."},
            }, "required": ["app", "action"], "additionalProperties": False}},
        {"type": "function", "name": "call_app_function", "description": (
            "Run one of an installed app's functions now and get its output, when the user asks the app to do "
            "something its functions do, for example 'import this recipe URL' or 'run the plant reminder now'. "
            "list_apps and app_status show each app's functions."),
            "parameters": {"type": "object", "properties": {
                "app": {"type": "string", "description": "The app's name or slug."},
                "function": {"type": "string", "description": "The function's name."},
                "input": {"description": "The function's input, as the app expects it; omit when it takes none."},
                "confirmation": {"type": "string", "description": (
                    "Only after the user said yes to a function that changes something outside Cockpit: the "
                    "confirmation the first call returned, with the same input.")},
            }, "required": ["app", "function"], "additionalProperties": False}},
    ]
    if screen_definitions:
        tools.append({
            "type": "function", "name": "start_workflow",
            "description": "Start an enabled workflow, including those installed apps provide (their results are saved in that app). Workflows requiring a screen use this invocation's captured screen and require capture readiness. " + " ".join(
                f"{item.id}@{item.version}{f' (app {item.app})' if item.app else ''}: {item.purpose}. Required context: {', '.join(item.required_initial_context) or 'none'}. Examples: {'; '.join(item.routing_examples)}."
                for item in available
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string"},
                    "definition": {"type": "string", "enum": sorted(set(screen_definitions))},
                    "screen_context_mode": {"type": "string", "enum": ["activation", "fresh"]},
                    **execution_preferences,
                    "capture_id": {"type": ["string", "null"], "minLength": 1, "default": None, "description": "Exact capture ID if known; otherwise omit/null."},
                },
                "required": ["goal", "definition", "intent_id"], "additionalProperties": False,
            },
        })
    expected = set(ALLOWED_SHELL_TOOLS) if screen_definitions else set(ALLOWED_SHELL_TOOLS) - {"start_workflow"}
    if {str(item["name"]) for item in tools} != expected:
        raise RuntimeError("Jarvis voice tools do not match the restricted gateway allowlist")
    for tool in tools:
        if tool["name"] in {"dispatch_task","start_workflow","set_task_update_policy"}:
            if tool["name"] == "start_workflow":
                tool["parameters"]["properties"]["presentation_policy"] = {"type":"string","enum":["critical_only","follow_progress","silent"]}
            tool["parameters"]["properties"].update({
                "notification_intent":{"type":"string","enum":["requested","discretionary","suppressed"],
                    "description":"Completion subscription, separate from progress policy: requested = user asked to be told or assistant promised; suppressed = user asked for silence; discretionary = neither request nor promise. 'Tell me when it finishes' MUST select requested."},
                "notification_reason":{"type":"string","minLength":1,"maxLength":160,
                    "description":"Brief user request or assistant promise establishing the preference. Required when intent is supplied."}})
            tool["description"] += " Record notification preferences and later corrections through these fields."
            tool["parameters"]["required"] = list(dict.fromkeys([
                *tool["parameters"].get("required", []), "notification_intent", "notification_reason"]))
        # Responses otherwise normalizes optional fields into required ones.
        # Jarvis still validates every completed call against these parameters.
        tool["strict"] = False
        tool["parameters"].setdefault("additionalProperties", False)
    return tools


__all__ = ["get_jarvis_tool_definitions"]
