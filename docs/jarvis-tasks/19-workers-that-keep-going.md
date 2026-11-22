# Workers that keep going

Status: **built and accepted** 2026-11-22 (see "Built" and "Acceptance"; owner decisions at the end). Follows
the second acceptance round of [18 Worker access](18-worker-access.md)
(findings 1-3) and the [vision](../VISION.md): "quietly handles what it can",
"asks only when necessary", and "modular add-ons that Jarvis builds and
maintains".

## Goal

A task worker behaves like a Claude Code agent: it keeps looking for another
way before it stops, checks its own conclusions, treats a broken or missing
app function as Jarvis's job rather than the owner's, and gets that fixed
without the owner. The owner hears about a failure only when it really needs
them.

## What happened (2026-11-22)

| Run | What the worker did | What a Claude Code agent would have done |
|---|---|---|
| Mail 33e8de6e | `search_mail` returned snippets only; it tried the unsigned browser, then failed and asked the owner | Noticed the app lacks a "read mail" function and had it added, or looked at the app's code |
| Mail c73a27cd | Two English searches; told the owner there was no Nintendo receipt | Searched by sender (`from:nintendo`), in Dutch, without keywords, before saying "absent" |
| Library 0823f8bf | `create_event` returned 403 "insufficient scopes"; told the owner to reconnect Google | Checked the granted scopes (calendar.events was granted), saw the app itself calls an endpoint outside that scope, had it fixed |

Each fix took Jarvis a few minutes once someone started it: `read_mail`
(41f5f16c), `create_event` (74a073c4), `delete_event` (79f6290d). The
capability is there; the worker doesn't use it, and the platform doesn't
notice.

## Causes

### Gap 3: why workers stop early (prompt and setup)

1. **Claude Code's own system prompt is replaced.** `harness/claude.py`,
   `base_options`, passes `system_prompt=instructions`, a plain string. In the
   Agent SDK that *replaces* Claude Code's whole system prompt (its guidance
   on working through a task, verifying, trying alternatives, using a todo
   list), so a Jarvis worker is the bare model plus about 25 lines of rules.
   Codex keeps its own base instructions and only gets ours added, so the two
   harnesses are not as equal as plan 14 assumed.
2. **Low effort on Sonnet.** Every worker ran `claude-sonnet-5-5` at
   `reasoning_effort=low` (`settings.task_reasoning_effort`, the default for
   all tasks). The runs took 5-8 tool calls and under 600 reasoning tokens.
   Plan 17 already found that Sonnet at low effort gave up after two calls as
   a debugger, and moved healer fixes to high effort; ordinary tasks stayed
   at low.
3. **The instructions are all rules, no working method.**
   `agent_task_runtime.worker_instructions` covers permissions, paths, the
   browser and recovery after interruption. Nothing says to keep going, try
   another route, check a negative result, or verify before blaming the
   owner. The only line about the outcome makes giving up easy: "If you could
   not do part of what was asked, say so at the very start", and `task_finish`
   offers `status: failed` as an equal choice.
4. **The worker doesn't know who the owner is.** Its context has no owner
   facts: Dutch, lives in Stein, mail mostly in Dutch. The knowledge layer
   (`knowledge_memory.py`, preferences) feeds Jarvis's conversations
   (`brain_retrieval.py`) but not task workers, so each library run asked
   where the owner lives.
5. **App errors read like the owner's problem.** `api/worker_apps.py` returns
   a code error as a bare `error` string next to `needs_you` for setup errors;
   nothing tells the worker that a code error is a bug in Jarvis's own app,
   or how to check that (granted scopes, the function's source).
6. **The browser is discouraged.** "Prefer an installed app or web search
   when they do the job": both library runs never opened the page they quoted
   and gave different Saturday hours.

### Gap 1: a failing `app_call` starts no repair

`function_host.run_function` records an app error for every trigger except
`"worker"`. That exception was made in plan 17 for `debug_app_call`
(`api/debug.py`), so a repairing worker's experiments don't start a repair of
the app it is fixing. Plan 18's `app_call` (`api/worker_apps.py`) reused
`trigger="worker"`, so a failure in any ordinary task is now invisible: no
`app_errors` row, no healer repair, no incident. On top of that,
`runtime.start_repairs` starts at most one repair per app per 24 hours
(`REPAIR_INTERVAL`), so a second bug found the same day waits a day.

### Gap 2: a worker can't get an app changed

`build_app` and `fix_app` are tools of the orchestrator (`jarvis/brain.py`)
and the healer only. A worker that finds a missing or broken function can only
fail and tell the owner, and even when the healer repairs the app, nothing
resumes the task that hit the bug.

## Workstreams

### A. Make workers work like Claude Code (gap 3)

1. **Keep Claude Code's system prompt.** Pass
   `system_prompt={"type": "preset", "preset": "claude_code", "append": instructions}`
   in `base_options`. Check what the preset assumes that a worker doesn't
   have (CLAUDE.md, git status, interactive questions) and correct it in our
   appended part rather than dropping the preset. The orchestrator and the
   compaction summary keep their own plain prompts.
2. **Effort follows the work.** Agent tasks and `build_app` default to
   `medium` (owner decision 1); `change_core` and healer fixes stay `high`.
   The setting becomes per execution kind instead of one
   `task_reasoning_effort` for everything.
3. **A working method in the instructions**, short and in the spirit of the
   vision (persist quietly, ask rarely):
   - Before failing or asking, try the other routes you have: another
     search (by sender, without keywords, in Dutch and English), the browser,
     reading the app's source, web search.
   - A negative result ("there is no X") needs at least two independent
     searches before you report it.
   - Before telling the owner to fix their setup, check it: `app_status`
     (granted scopes, recent errors). A code error in an installed app is
     Jarvis's own bug: get it fixed (workstream C), don't send it to the owner.
   - Check facts you report against their source page when sources disagree
     or the page is a listing.
   - `task_finish` with `failed` only after that; say what you tried.
4. **Owner facts and Jarvis context:** see workstream D.
5. **Browser wording.** Replace "prefer web search" with: use the browser
   when you need the page itself (opening hours, a form, a site without an
   API); use web search to find it.
6. **Error results say whose problem it is.** `worker_call` labels a code
   error `"kind": "app_bug"` with the next step (workstream C), next to the
   existing `needs_you` for setup errors. The 403 "insufficient scopes" case
   gets checked against the granted scopes: when the scope is granted, it is
   an app bug, not setup.

### B. Every real failure is recorded (gap 1)

1. `app_call` runs with a new trigger `"task"`, which records app errors like
   `"call"`. Only `debug_app_call` keeps the no-error trigger, renamed
   `"debug"` so the two can't be mixed up again.
2. A `build_app` task's own `app_call` on the app it is changing also uses
   `"debug"` (`WorkerCall.task_id` tells the backend which task calls).
3. The error carries the task id, so the repair's brief can name the failing
   task and its input.
4. `REPAIR_INTERVAL`: a new error fingerprint starts a repair even within 24
   hours; the same fingerprint still waits, so a repair that didn't help
   doesn't loop. Plan 17's two-attempt limit still applies.

### C. A worker gets an app fixed or extended and carries on (gap 2)

1. **New task tool `app_change`** `{app, request, operation_key}`: starts a
   `build_app` change (or a fix, with the failing call's error attached) for
   that app, as the orchestrator's `build_app`/`fix_app` would. If a repair
   of that app is already running (the healer's, from B), it joins it
   instead of starting a second.
2. **The worker waits for it**, like a deploy: the task goes to
   `waiting_until` with a reason naming the child task, and a wake-up like
   `core_changes.wake_deployed_tasks` resumes it when the child finishes.
   The resumed turn gets the child's outcome (new version, new functions, or
   why it failed) and continues the original request.
3. **Limits:** one app change per app per task, nesting depth one (a
   `build_app` task can't start another app change), and the child's result
   is announced only through the parent, so the owner isn't told twice.
4. **Building a new app** from inside a task stays an orchestrator decision:
   `app_change` only changes installed apps. A task that needs a new app
   asks the owner (that is a subjective decision under the vision).
5. **What the owner sees:** the parent task's activity shows "Getting
   Mail and calendar fixed" with a link to the child; the final result says
   in one line that Jarvis extended the app.

### D. Context: the worker knows it is Jarvis, and where to look

The owner's direction (2026-11-22): information about Jarvis and relevant
facts about the owner should be findable by Jarvis; workers may read all of
Jarvis's code and app content; context management is key: what the task needs
is in the task itself, with an efficient way to find anything else.

Today the knowledge layer is dormant: `knowledge/notes/` is empty, there is no
`knowledge/preferences.yaml`, `memory_items` has 0 rows in both databases, and
`brain_retrieval.search_wiki` has no caller. The only stored owner fact is the
time zone in `jarvis_preferences`.

1. **Facts store: the existing `knowledge/` folder**, as plain Markdown that
   people and agents read and edit:
   - `knowledge/owner.md`: the short profile every worker gets in full
     (name, language, home town, time zone, accounts in use). Seeded by hand
     once, then kept by Jarvis.
   - `knowledge/notes/*.md`: one fact or topic per note with a one-line
     summary at the top, found with search, never loaded wholesale.
   The unused preferences file (`knowledge/preferences.example.yaml` is its template) and memory-review path stay as they are until
   a later plan decides about them.
2. **Jarvis writes facts without asking.** The worker adds a line to
   the owner profile or writes one note with its own file tools (no separate tool:
   simple first); a fact learned from a task question ("Stein, Limburg") is
   saved that way, so it isn't asked again. The owner
   sees and edits the notes in the folder. (Owner decision 2 approved the
   profile; saving without review follows "needs no maintenance".)
3. **The worker knows what it is.** The instructions open with who it works
   for and a map of Jarvis: the core checkout (`docs/ARCHITECTURE.md`,
   `docs/VISION.md`, `docs/jarvis-tasks/`), installed apps and their source
   (`backend/data/apps/<slug>/<version>/`), the knowledge folder, task history
   (`task_history`), and app runs and errors (`app_status`). All readable with
   the native tools; writes stay with the task's own scope.
4. **Context in the task, more on demand.** The portable context gets the
   profile and the note summaries that match the request (a cheap keyword
   match, no model call); everything else is a Grep away. No vector store:
   simple first.

## Stages

| Stage | What | Size |
|---|---|---|
| 1 | B: triggers, error recording, repair interval | small |
| 2 | A1-A2: Claude Code preset, effort per kind | small |
| 3 | A3, A5, A6: instructions and labelled error results | small |
| 4 | C: `app_change`, waiting and waking, limits, activity view | medium |
| 5 | D: facts store, `remember`, Jarvis map, profile in the task context | medium |
| 6 | Acceptance | below |

Stages 1-3 are independent and small; stage 4 builds on 1 (the joined repair).

## Built (2026-11-22, stages 1-5, offline)

- **B.** `api/worker_apps.py` runs `app_call` with trigger `"task"`, which
  records app errors; `api/debug.py` uses `"debug"`, the only trigger that
  records none. Builders never had `app_call` (only `debug_app_call`), so B2
  needed nothing. `runtime.start_repairs`: within 24 hours an error first seen
  after the last repair starts another one; the same error waits.
- **A1-A2.** `harness/claude.py` `base_options(claude_code=True)` for workers:
  Claude Code's preset with Jarvis's instructions appended; the orchestrator's
  background decisions keep a plain prompt. `task_reasoning_effort` defaults to
  medium; `workflows.WORKFLOW_EFFORT` runs `change_core` at high.
- **A3, A5, A6.** `worker_instructions` opens with `worker_context.identity()`
  and `METHOD`; new browser wording; the result line about failing now comes
  after "trying the other routes". `worker_apps.failure_kind` labels a failed
  run `setup` (with `needs_you`) or `app_bug` (with "use app_change"); an
  insufficient-scope 403 is setup only when a scope the app asks for wasn't
  granted.
- **C.** `tasks/app_changes.py` and the `app_change` task tool (agent tasks and
  `apps.use@1`): dispatches a silent `build_app@1` task keyed
  `app-change:<task>:<slug>`, or joins the healer's running repair of that app
  (`app_repairs`); the task waits with reason "Waiting for an app change
  (<id>)"; `reminder_scheduler.run_due` calls `wake_app_change_waiters`; the
  same call after resuming returns the outcome with the app's functions. The
  activity shows "Getting <app> changed (<id>)" as progress; a link to the
  child is not built.
- **D.** `knowledge/owner.md` (seeded with the approved facts) and
  `knowledge/notes/*.md`, both ignored by git so they stay personal and the
  write audit doesn't flag them. `worker_context.task_context` adds the profile
  and up to five notes whose title, summary or name share words with the
  request to the worker's first prompt. Workers save facts by editing those
  files with their own tools (no separate `remember` tool: simple first).

Tests: `test_app_changes.py`, `test_worker_context.py`, and additions to
`test_worker_apps.py`, `test_harness_contract.py`, `test_app_functions.py`,
`test_live_checks.py`.

## Acceptance (2026-11-22, releases c8de484 to 181c211, all on Claude)

Run on the live Jarvis; the owner allowed answering ask-first questions for
the test, with the results deleted afterwards.

- *App bug, fixed through `app_change` (task 4eca2d3a): passed.* A test app
  `countdown` (version 2) crashed with `.dayz`; the worker got `kind: app_bug`,
  called `app_change`, waited, the builder fixed it in 43 s (version 3), the
  waker resumed the worker and it answered from the app (84 days). Gap 1 on its
  own (task fa4bc1bd, version 1 with a date-format bug): the error was recorded
  and the healer started a repair within a minute; the worker worked around
  that bug instead of calling `app_change`, which is fine when a workaround
  exists.
- *Mail (task f6f04c8d): passed.* One broad search, both receipts read, note in
  Documents, summary sent in Dutch after approval; it noticed the earlier test
  mail in the inbox.
- *Library (task 756fdf32): passed.* No location question (owner profile); it
  searched, then opened the listing in the browser to check the hours, and
  created the event after approval; result in Dutch.
- *Negative case, Steam (task b16d744b): passed.* Searched by sender, read the
  2018 receipt mail (no price in it), opened its receipt link in the browser
  (Steam error page) and said plainly what it tried and why no price.
- Cleanup: the event was deleted by a Jarvis task with `delete_event`, the note
  and the test app removed; the two summary mails stay for the owner.

Found and fixed during the run:

1. **Orchestrator retry crashed** (`can't compare offset-naive and
   offset-aware datetimes`): `TaskService._queue_position` sorted a retried
   task's aware `queue_entered_at` with naive ones from SQLite whenever another
   task was queued. The failed repair then waited for the owner instead of
   being retried. Fixed in 24a438a with a regression test.
2. **App builds couldn't start on Claude** ("Claude Code not found"): with the
   Claude Code preset the instructions went in `--append-system-prompt`, and
   `build_app`'s 27,000 characters plus the tool servers passed Windows'
   32,767-character command-line limit; the SDK reports any spawn
   `FileNotFoundError` as a missing CLI. Fixed in 181c211: the instructions go
   in a .jarvis-instructions.md file in the task workspace via
   `--append-system-prompt-file`.

Not seen yet: a worker saving a fact to `knowledge/` (no task learned one from
the owner this round).

## Testing

- **Offline:** `run_function` records errors for `"task"` and not for
  `"debug"`; `worker_call` labels setup vs app-bug results (including the
  granted-scope 403); `base_options` sends the preset with our text appended;
  effort per execution kind; `app_change` starts or joins a repair, the
  parent waits and wakes on the child's end, depth and per-app limits; owner
  profile in the portable context.
- **Harness contract:** `test_harness_contract.py` keeps the Codex and Claude
  durable timelines identical with the preset.
- **Small live pilots** (provider discipline in `AGENTS.md`), one each, after
  the offline tests: the preset on one ordinary task, and one `app_change`
  round trip on a test app (`google-check`).
- **Not autonomously testable:** none beyond plan 18's (sign-ins in the
  worker browser).

## Acceptance

The three plan 18 tasks run again on a fresh copy of the bugs they found, so
the worker meets them itself:

1. **Mail, with `read_mail` removed** (roll `mail-calendar` back to version
   3): the worker gets the app extended through `app_change`, resumes, finds
   the Dutch receipt and asks first before sending. No owner step except the
   send approval.
2. **Library, with the time-zone bug back** (a test app that reproduces it,
   since the real one is fixed): the worker sees an app bug, not a setup
   problem, gets it fixed, and creates the event after approval. It doesn't
   ask where the owner lives.
3. **A negative case:** "find the invoice from my last Steam purchase" when
   there is none: the worker searches at least two ways and reports "none"
   with what it tried.

Judged by: no owner step except ask-first approvals, an `app_errors` row for
each app failure, the repair started by the worker or the healer (not by
hand), and the results cleaned up afterwards.

## Owner decisions (2026-11-22)

1. **Effort:** Sonnet 5.5 at medium for agent tasks and `build_app`, high for
   core changes and fixes. (Before: low for everything.)
2. **Owner profile:** language, home town, time zone and the Google account in
   use go to every worker; more facts are findable in the knowledge folder.
3. **`app_change` without asking:** a worker may extend or fix an installed
   app on its own; a new app still asks.
4. **Context:** workers know they are Jarvis workers, may read all of Jarvis's
   code and app content, get what the task needs in the task, and search for
   the rest (workstream D).

5. **Writes stay as plan 18 decided:** anywhere except the deny list and
   system folders, with a hint where to write. The owner and agents watch the
   write audit (`task.writes.outside`, `worker_wrote_outside`) instead of
   narrowing it now.
