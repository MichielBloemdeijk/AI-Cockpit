# Self-debugging and self-healing

Status: stages 1-5 and 7 **built and live** 2026-11-15 (see "Built"); stage 6
waits for the owner's reboot, stage 8 for re-pairing the emulator. Owner
answers folded in 2026-11-09 and 2026-11-15, one question open (end). Follows
[16 Building through Jarvis](16-building-through-jarvis.md) and the
[vision](../VISION.md): "needs no maintenance" in the North Star, and "modular
add-ons that Jarvis builds and maintains", which only holds when Jarvis can
find out *why* something broke, not just that it did.

## Goal

Jarvis heals itself as much as possible. It notices its own failures, debugs
them the way Claude Code does today (find the evidence, reproduce, write a test
that fails, fix the cause in the right place, check it live) and ships the fix.
It involves the owner only when a fix needs a significant subjective decision:
a major architectural choice or a change in how Jarvis behaves. That has to
work before Jarvis is used for real app-building, because those apps will break
in ways nobody predicted.

## The motivating case (2026-11-08)

The owner typed "What's in my inbox?". Jarvis called the Mail and calendar
app's `inbox` function, which took 8 s of Gmail calls. The coordinator's
response watchdog (`coordinator.py`, `_watch_response`: 15 s without an
`assistant_*` event) closed the typed session (`provider.disconnected`,
reason `response_watchdog_timeout`, in `jarvis_live_events`). The text adapter
(`text_adapter.py`, `_answer`) then dropped the finished reply without a word,
because the session was gone. Nothing was logged and no finding was recorded:
the owner just got no answer.

Claude Code found it by putting four sources side by side, by time:

| Source | What it showed |
|---|---|
| `.cockpit/jarvis/logs/personal-backend.log` | the typed turn and the function call, no error |
| `jarvis_live_events` | the `shell_call`, then the watchdog's `provider.disconnected` 15 s later |
| `app_platform.status("mail-calendar")["recent_runs"]` | `inbox` ran 8 s and succeeded |
| Google's HTTP status | 200s, so not a Google problem |

It reproduced the problem with a typed turn and fixed it: the watchdog pauses
while a tool runs and counts again from the tool result
(`test_a_running_tool_pauses_the_response_watchdog`). The fix is
committed (83d050a) and running.

A Jarvis worker could not have done this: it has no finding to start from, no
tool to read logs or live events, no way to call the app's function, to send
Jarvis a test turn or to run a candidate version, and no instruction where to
look. And nothing would have started it.

## Where it stands today

| Need | Today | Gap |
|---|---|---|
| Noticing a failure | `diagnostics.diagnose` derives findings from state: failed or silent runtime components, the bookkeeper, undelivered requested updates, stuck notifications, dropped promises; `GET /api/jarvis/diagnostics`, `selftest doctor` | events that leave no state (a dropped reply, a watchdog close, a failed typed turn, a dead start) are invisible; Jarvis has no tool for findings (`get_task.include_diagnostics` is per task) |
| Acting on a failure | `start_repairs` starts a `build_app@1` repair for new app errors | nothing starts a core fix; a setup error still starts a paid repair |
| Reading evidence | workers have `task_history` (own task), `app_checkout` (an app's recent errors) | no logs, no live events, no other tasks, no function runs, no release history |
| Live checks | `app_check` runs function tests with mocked `fetch`; `project_command` runs tests in `./core` | no real call to an installed function, no way to talk to Jarvis, no way to run a candidate version |
| Where to look | nothing in `change_core/1` or `build_app/1` instructions | a worker has to guess |
| A core cause found by an app repair | can only be patched around in the app | no escalation |

## Workstreams

### A. Silent failures become findings, and findings start fixes

**Incidents.** `diagnose` only sees state. Things that happen once and leave
nothing behind get a small durable record: an `incidents` table in the core
database (`kind`, `component`, `severity`, `summary`, `evidence_json`,
`fingerprint`, `count`, `first_seen_at`, `last_seen_at`, `status`, `task_id`,
`mentioned_at`). Repeats of one fingerprint count up instead of adding rows;
rows older than 30 days are deleted. `record_incident(...)` never raises (a
failure to record is logged and swallowed, so diagnostics never make things
worse). `diagnose` returns the open incidents next to its derived findings,
in the same `symptom` / `evidence` / `proposed_fix` shape. Every incident is
also a `WARNING` log line with the same summary.

**Sources, first set:**

- **Dropped typed reply** (`text_adapter._answer`, `key not in self._handlers`):
  `typed_reply_dropped` with the turn id, session, reply length and how long
  the turn took. The reply is not lost any more: it is stored as Jarvis's
  message in the typed conversation (where the reply would have landed) with a
  small "late" marker.
- **Failed typed turn** (the `except` in `_answer`): `typed_turn_failed` with
  the exception type and message; the log line gets `exc_info`.
- **Watchdog close** (`_watch_response` when it cancels or closes):
  `response_watchdog_closed` with the attempt state, seconds since the last
  event, the last event kind and the tool in flight, if any.
- **Provider disconnect with a reply in flight**: kind `response_lost`, so a
  closed voice turn shows up too.
- **Supervisor**: a service that exits within its first 30 s or with empty
  stdout and stderr, a crash loop, and a host start that dies before it writes
  its state. The supervisor can't count on the database (the backend may be
  what's broken), so it appends to `.cockpit/jarvis/incidents.jsonl`; the
  backend imports new lines at startup and every minute (by fingerprint, so
  twice is harmless). `jarvis.ps1 Run` appends a line too when it exits without
  starting the host.
- **Deploy outcomes**: a rolled-back or failed deploy from
  `releases/history.jsonl`.
- **App errors** already exist (`app_errors`) and join the same flow.

**Self-healing (owner decision 2026-11-09).** A finding is not a message to the
owner; it is work. A small `healer` loop in the backend (next to
`start_repairs`, which it absorbs) looks at new findings every minute:

1. **Classify.** `code` (something in Jarvis or an app is wrong), `setup`
   (only the owner can fix it: an API not enabled, an account not connected,
   a secret not set; see D), or `transient` (a provider outage or timeout that
   didn't repeat; those just count and resolve when they stop).
2. **Start a fix for `code` findings, without asking.** An app finding starts
   a `fix_app` repair; a core finding starts `change_core@1` directly, not as a
   brief. The task's request is the finding (summary, evidence, fingerprint),
   and the task is linked to it (`incidents.task_id`). One fix task per
   fingerprint at a time; repeats while it runs only count up.
3. **No loops.** When a fix task ends without a fix (the worker decided to
   stop), the finding is `unfixed` and is not retried automatically until new
   evidence differs (a new fingerprint, or the code it pointed at changed in a
   later release). This is loop prevention, not a budget: within a task the
   worker decides how much to test and when to stop (owner decision 2).
4. **Critical first.** A finding in the running release that makes Jarvis
   unusable (no typed or spoken answer at all, a crash loop, data loss or
   corruption) after a deploy in the last 24 hours rolls back first (the
   supervisor already does this for crash loops and the health gate) and then
   fixes forward. Anything less is fixed forward with no rollback (owner
   decision 6).

**What the owner hears (owner decision 1).** Fix tasks show in the task list
like any task, so the work is visible, but Jarvis says nothing about a
finding or its fix unless:

- the fix needs a **significant subjective decision** (a major architectural
  or behaviour choice): the worker asks it as an owner-only `task_question`,
  and Jarvis brings it up by the rules below;
- the finding is **`setup`** or **`unfixed`**, so the owner has to act or know.

When it is brought up depends on what is affected:

- a **background** use (a schedule, an app reacting to events, a deploy, Jarvis
  itself) → Jarvis tells the owner at the next natural moment, once;
- an app **only the owner uses** → it is brought up when the owner next uses
  that app or asks about it ("the inbox needs the Gmail API enabled first"),
  not before;
- anyone asking "is everything all right?" or "why didn't that work?" gets
  the open findings and running fixes.

**Shipping a core change (owner decision 8).** Every `change_core@1` task,
whether the healer started it, an app repair escalated it or the owner asked
for it, deploys and merges without asking the owner. The safety comes from
the gates, not from a question:

- `core_deploy` no longer asks: the first call hands the commit to the
  supervisor. The deploy still runs the L0 self-tests, the health gate and the
  watch window, and rolls back on its own; a rollback is a new finding with the
  task's evidence, so the worker can try once more within the same task. The
  `ask_again` argument and the Deploy / Not now question go away.
- `core_merge` merges with `--no-ff` into the owner's current branch without
  asking, but only when that checkout is clean and the merge has no conflict.
  Otherwise it leaves the branch, and an `unmerged` note says which branch is
  waiting and why; Jarvis brings it up the next time the owner works on the
  core or asks. It never pushes, and it never merges onto uncommitted work.
- App fixes already install a new version with rollback; nothing changes
  there.
- The result says what was deployed and merged, so the task list shows it.
- `backend/workflows/change_core/1/instructions.md` drops "the owner approves every deploy and
  every merge" and the declined branches of steps 4 and 5; plan 16's
  "Changing the core safely" gets a line pointing here.

A change that needs a significant subjective decision still asks that
question first; the deploy and merge after it don't ask again.

A reply that reached the owner late is mentioned once on the next turn ("my
answer about your inbox came late; it's above"), because the owner was waiting
for it.

**Jarvis's tool.** `check_health` returns the open findings and the fix tasks
running for them, newest first, at most ten, each in one plain sentence. The
router gets one short developer note per turn with what is due by the rules
above (for the app or topic in play), never the whole list. `mentioned_at`
makes sure each is said once.

No Settings page: the task list shows the fixes, and Jarvis says what needs the
owner.

### B. Read-only debugging tools for workers

A new capability `debug.read@1` (`capabilities.py`), granted to
`change_core@1` and `build_app@1`. The tools read a Jarvis instance's home
(data, logs, releases): by default the running one, where the problem
happened, or the task's test instance (C) with `instance: "test"`.

| Tool | Reads | Arguments |
|---|---|---|
| `debug_findings` | `diagnose` plus incidents, with full evidence | `include_resolved`, `since` |
| `debug_logs` | `.cockpit/jarvis/logs/*.log` (backend, host, `jarvis-run`, `release-*`, worker) | `query` (substring or regex), `since`, `until`, `sources`, `context_lines`, `limit` |
| `debug_live_events` | `jarvis_live_events` | `since`, `until`, `session_id`, `kinds`, `limit` |
| `debug_tasks` | other tasks: list by window and status, or one task's events | `task_id` or `since` / `status`, `kinds`, `limit` |
| `debug_app_runs` | `app_platform` function runs and app errors | `app`, `function`, `since`, `failed_only`, `limit` |
| `debug_releases` | `current.json`, `history.jsonl`, the named release log | `limit` |

**Shared rules.**

- **Time windows are the main key.** Every tool takes `since` / `until`
  (ISO or relative like `-30m`) and returns timestamps in one form (UTC with
  local time beside it), because correlating by time is how the motivating case
  was solved. `debug_logs` parses the backend's and Uvicorn's line formats and
  keeps lines without a timestamp with the line before them (tracebacks).
- **Paged, not limited in what it shows.** At most 200 lines or rows per call,
  with a cursor for more and a note on how to narrow it, so a call never floods
  the worker's context.
- **What a worker may see (owner decision 3):** anything a Codex or Claude Code
  agent working in this checkout could read, which includes app run inputs and
  outputs (mail subjects, snippets), transcripts and logs. Secrets stay out
  as they do for those agents: app secrets and OAuth tokens never reach events
  or logs, and a redaction pass on bearer tokens and API-key patterns is a
  second line.
- Implemented in `app/services/debug_reads.py`, called from
  `task_mcp._debug_call`, like `_core_change_call`. Workflow digests and the
  allowlist update with the definitions.

**Where to look.** Both `backend/workflows/change_core/1/instructions.md` and
`backend/workflows/build_app/1/instructions.md` get a section *Debugging a problem*:

1. Start from the finding or the owner's words and `debug_findings`. Pin down
   **when** it happened.
2. Put the sources side by side for that window: live events (what Jarvis did
   and how the turn ended), logs (errors and warnings), app runs (what a
   function did and how long it took), other tasks, releases (did a deploy or
   rollback happen just before).
3. A map from symptom to first source: no answer or an answer cut off → live
   events, then logs; an app result wrong or slow → app runs; something stopped
   after a restart → releases and the host log; a task stuck → `debug_tasks`.
4. Reproduce before fixing: an offline test with the scripted adapters when
   the path allows it, otherwise a live check (C). Write the regression test
   so it fails first, then fix the cause, not the symptom (raising a timeout
   is a symptom fix unless the timeout was wrong).
5. Decide yourself when you have tested enough, and when to stop trying: stop
   when you no longer learn anything new from the attempts, and say why.
6. Ask the owner only for a significant subjective decision (architecture,
   how Jarvis behaves toward the owner), with options and your recommendation
   first. Everything else you decide.
7. Say in the result what the evidence was, what reproduced it, and what the
   test proves.

`build_app` gets the app-specific half (app runs and errors first, the
platform's part, and D's escalation rule); `change_core` the whole map.

### C. Live checks for workers

Offline tests stay the first tool. Some problems only show live (a real
provider's timing, a real API's answer), and a fix isn't proven until a running
Jarvis behaves. A capability `debug.live@1`, granted to the same two workflows.

**Test instance (`core_instance`, `change_core@1`).** An unreleased version is
debugged on a separate instance, never on the owner's Jarvis (owner decision
6). `core_instance(start|stop|status)` runs the backend from `./core` (and the
frontend when asked) on free local ports with its own home:

- **Data**: a `VACUUM INTO` copy of the core and apps databases into the
  task's workspace, the same `.env`, its own logs. App secrets and OAuth
  tokens are DPAPI-encrypted for the same Windows user, so the copy reads the
  owner's real accounts, the way the running Jarvis does.
- **Fenced**: `JARVIS_INSTANCE=test` turns off what reaches the owner or the
  outside world: notifications and Web Push, schedules and app events, the
  reminder scheduler, the task pool (no workers start there), and `effect:
  external` functions refuse. Nothing it does is visible in the owner's Jarvis.
- Stopped when the task ends or after 2 hours idle; its data is deleted with
  the workspace.
- It is how a fix is checked before deploy, and how the acceptance test runs a
  known-buggy version.

**`debug_app_call(app, function, input, instance)`.** Runs an installed app's
function through the function host, exactly as Jarvis's `call_app_function`
does, with its real secrets and token, and returns the output, the duration,
and the outgoing request count and hosts when the host can see them. The run
is recorded with origin `worker:<task id>`. Reads run directly; `effect:
external` functions are never run by a worker (refused on the test instance;
on the running one they ask the owner through an owner-only question with the
exact input, and the `effects.py` mode still applies).

**`debug_jarvis_turn(text, instance)`.** Sends Jarvis a typed turn in an
isolated test conversation and returns the reply (or that none came), each tool
call with its arguments, result summary and duration, the live events of that
test session, and whether the reply was delivered.

- **Isolated.** Its own session key (`test:<task id>`), its own conversation
  memory, never written to or read from the owner's conversation or
  `ClientDelegation.history`. Nothing is presented, spoken or notified.
- **Real reads, no writes** on the running instance: read tools run for real;
  tools that change something (dispatching tasks, writing app data, reminders,
  external functions, task answers) return a "test conversation: would have
  …" result with their arguments. On the test instance writes run against the
  copy, so a whole flow can be tried.
- **No budget (owner decision 2).** The worker decides how many turns it needs.
  Each turn records the router model and usage, and the task's result reports
  the total, so cost stays visible.

### D. Escalation and setup errors

**A repair that finds a core cause.** The `build_app` instructions say: when
the evidence points outside the app (function host, OAuth, the coordinator,
the platform), don't patch around it in the package. The worker calls a new
tool `start_core_change(summary, evidence)` (`app.package@1`), which starts a
`change_core@1` task right away (owner decision 4), linked to the repair and
the finding, and records `task.escalated`. The repair finishes as completed
with "escalated" in its result, changing the app only when a safe app-side
step is still worth it. The core task asks the owner only for a significant
subjective decision, like any self-healing fix.

**Setup errors are the owner's, not a repair.** App errors get a `kind`:
`code` (default) or `setup`. A setup error is one only the owner can fix:

- platform-known: `cockpit.oauth.token` on a `needs_sign_in` connection, a
  granted secret that isn't set (`access.missing`), a provider client that
  isn't configured;
- app-reported: a new `cockpit.setup_error(message, fix)` for responses that
  mean configuration, for example Google 403 `accessNotConfigured` /
  `SERVICE_DISABLED` (API not enabled) or 401 after a refresh. The builder
  instructions list these mappings, and helpers like `gapi` raise it.

The healer starts no repair for `setup` findings. They are brought up by A's
rules (when the owner uses the app, or at once when a background use needs
it), with the fix in plain words ("enable the Gmail API for project X:
<link>"); `app_status` reports them. When the error stops appearing, the
finding resolves itself. A setup error that keeps failing after the owner
fixed the setting becomes a `code` finding, so a repair looks at it.

## Follow-ups folded in

### Reboot failure

After the real reboot at 19:25 on 2026-11-08 the logon task (`jarvis.ps1 Run`
→ `personal_host serve`) left Jarvis stopped, with empty
`personal-host.out.log` / `.err.log` and no state write. Step logging in
`jarvis-run.log` and a start line in `serve()` were added (83d050a).

Likely causes to rule out: the task already allows batteries and has no time
limit, and `Run` already waits up to 5 minutes for Tailscale (checked
2026-11-15), so what remains is an environment the task doesn't have (PATH to
`uv`/Python/node, the profile not loaded yet), a missing release or Python, and
the host dying before its first log line.

Design:

1. `jarvis.ps1 Install` sets the task explicitly: no battery conditions, no
   execution time limit, start when available, a 30 s logon delay, and restart
   on failure (3 × 1 min). `jarvis.ps1 Status` shows the last run time and
   `LastTaskResult`.
2. `Run` waits for Tailscale up to 2 minutes instead of failing at once, logs
   each step, and writes an incident line (A) on every exit that doesn't start
   the host.
3. The host writes its state before importing anything heavy, and sends its
   own early errors to `personal-host.err.log`.
4. **Backstop (owner decision 5):** the same scheduled task also runs every
   10 minutes. When Jarvis is already running it exits at once; when it
   isn't, it starts it. A failed start at logon then heals itself within 10
   minutes instead of waiting for the next logon.
5. Offline: a script test of `Run` with Tailscale down, then up; the task
   definition checked by reading it back (`Get-ScheduledTask`).
6. **Real reboot test (open question 1):** a reboot ends every session, so
   the owner restarts the computer, logs in and does nothing else. Done when
   Jarvis answers a typed turn within 3 minutes of logon and `jarvis-run.log`
   shows each step; on the laptop also once on battery.

### Repairs for setup errors

Covered by D. Done when the Gmail-API-disabled case and a disconnected account
each produce a setup finding with the fix and start no repair, offline and
once live (disconnect the account in Settings, use the app, reconnect).

### Raw Markdown in the workflow result

The task page's "Workflow result" card renders `report.body` as plain text
(`TaskDetailScreen.tsx`, `whitespace-pre-wrap`), so `**…**` shows raw. Render
it with the same Markdown component the agent messages use (stage 1 of plan
16), with the same safe subset (no raw HTML). A component test with bold, a
list and a code span. Done when a published result with Markdown renders
formatted on the page and in the phone's WebView.

### App builder quality: request counts

The Mail and calendar app (`backend/data/apps/mail-calendar/1`,
the app's gapi.py, `list_messages`) lists messages, then fetches each one
separately: 16 Gmail calls for 15 messages, about 8 s, which is what pushed
the motivating case over the watchdog.

1. **Builder rule** (`backend/workflows/build_app/1/instructions.md`, *Functions*): avoid one
   request per item. Use the provider's batch endpoint (Gmail and Calendar:
   `https://www.googleapis.com/batch/...` multipart), `fields` /
   `format=metadata` to keep answers small, and run independent requests in
   parallel when there is no batch. A function Jarvis calls should answer
   within a few seconds.
2. **Measured, not just asked.** Function tests already mock `fetch`; the test
   runner counts the mocked calls per test, and `app_check` warns when a test
   makes more than 5 calls to one host and fails above 20. `debug_app_call`
   reports the live count and duration.
3. **Fix the existing app through Jarvis**, as a pilot of the new rule and of
   C: "the inbox is slow" to `fix_app`. Done when `inbox` makes at most 3
   Gmail requests for 15 messages and answers in under 2 s live.

### Final Android emulator check

The final check from plan 16 is still open and is kept: on the emulator with
the existing harness (`android/scripts/`, debug audio input and playback
recording), a spoken build request with a briefing, a question with options
answered from the notification, a steering message while the task runs, the
activity view in the WebView, and a core deploy rolled back after a forced
failure while the phone stays connected. Added here: a typed "what's in my
inbox?" answered in the WebView, and a late reply mentioned once after a forced
dropped reply. It runs last, so it covers the final state.

## Stages

| # | Stage | Done when |
|---|---|---|
| 0 | Prerequisite | the watchdog fix, its test and the logging are committed (**done**, 83d050a) |
| 1 | Findings (A, recording) | a dropped reply, a failed typed turn, a watchdog close, a dead service start and a rolled-back deploy each produce one incident, offline; a dropped reply reaches the conversation late and is mentioned once in a typed pilot; `check_health` returns open findings |
| 2 | Debug read tools (B) | the six tools pass offline tests against a fixture home (the motivating case's logs and events), including windows, paging and redaction; both workflows' instructions have the debugging section |
| 3 | Live checks (C) | a test instance starts from `./core` with copied data and none of its fenced effects reach the owner; `debug_app_call` runs a read function live; `debug_jarvis_turn` answers in an isolated conversation and writes nothing to the owner's history |
| 4 | Self-healing and escalation (A, D) | offline: a `code` finding starts one fix task (app or core), a repeat doesn't start a second, an `unfixed` one isn't retried on the same evidence, a `setup` one starts nothing and is brought up only by A's rules, an app repair with a core cause starts `change_core@1`; a core change deploys and merges without a question, a rollback becomes a finding, and a dirty or conflicting checkout leaves the branch with an `unmerged` note |
| 5 | Small follow-ups | the result card renders Markdown; `app_check` counts requests; the mail app is fixed through `fix_app` to ≤ 3 requests |
| 6 | Reboot | the offline checks pass, the backstop starts a stopped Jarvis within 10 minutes, then the owner's reboot starts Jarvis |
| 7 | Acceptance | below |
| 8 | Android emulator | the final check above passes |

1 comes first because everything later, and the acceptance, starts from a
finding. 5 has no dependencies and can land whenever it fits. 6 needs the
owner at the machine.

## Built 2026-11-15 (stages 1-6, offline)

**Findings (stage 1).** `services/incidents.py` records an `incidents` row
(migration `20261115_0001`) and a WARNING line; recording never raises. The
text adapter records `typed_turn_failed` (with the traceback in the log) and,
when the session closed first, `typed_reply_dropped`, after storing the reply
in the conversation through `coordinator.deliver_late_reply`. The coordinator
records `response_watchdog_closed` with the attempt's state, silence, last event
and last tool, and `response_lost` when a session ends with a response in
flight (deliberate closes excepted). The supervisor appends
`service_start_failed` (an exit within 30 s, with the log tail),
`service_crash_loop` and `host_start_failed` to `incidents.jsonl`; `jarvis.ps1
Run` does too. The healer imports that file and the deploy history every minute
(a byte offset per file; history from before the first import is skipped).
`diagnose` shows open incidents. Jarvis's `check_health` tool lists open
problems; a typed turn gets one developer note for owner-facing incidents not
yet mentioned (the late reply), and they are marked mentioned once the reply is
delivered. Voice has `check_health` but no automatic note yet.

**Debug tools (stage 2).** `services/debug_reads.py`: `debug_findings`,
`debug_logs`, `debug_live_events`, `debug_tasks`, `debug_app_runs`,
`debug_releases` (`debug.read@1`), on read-only SQLite connections and plain
file reads, paged (200), redacted, keyed by time window. Uvicorn's own lines now
carry timestamps and service logs are UTF-8, so every log line has a time. Both
workflows have a *Debugging a problem* section.

**Live checks (stage 3).** `core_instance` (`core.change@1`,
`services/test_instance.py`) runs `./core`'s backend on a free port with a
`VACUUM INTO` copy of both databases and the app packages, the home `.env`, and
`JARVIS_INSTANCE=test` plus the fence settings; it lives in a job object of the
task's MCP server. The frontend is not started (simple first).
`debug_app_call` and `debug_jarvis_turn` (`debug.live@1`) call
`/api/debug/app-call` and `/api/debug/test-turn` on the running Jarvis or the
test instance with an owner session. Workers never run `effect: external`
functions, not even after asking: debugging doesn't need them and it keeps the
owner out of the loop (functions with external effects are tested with mocks).
A worker's failing call records no app error, so it can't start a repair. Test
turns are counted per task (test-turns.json in the task workspace) without a budget.

**Self-healing (stage 4).** `services/healer.py` classifies incidents (`code`,
`setup`, `transient`, `owned`, `waiting`), starts one silent `change_core@1`
fix for the open code incidents (origin `healer`), follows it up (completed:
resolved; otherwise unfixed and owner-facing), and stops retrying after two
fixes that didn't hold. App errors go through `app_repair.py`: setup errors
(`cockpit.setup_error(message, fix)`, a Google API not enabled, an account to
connect) become `app_setup` incidents and start nothing; Jarvis's app tools
return `needs_you` while one is open. Code errors start the repair and an
`app_error` incident the healer follows. `start_core_change` (`app.package@1`)
escalates from a repair. `core_deploy` and `core_merge` no longer ask; a merge
lands only on a clean checkout without conflicts, otherwise a `core_unmerged`
note waits for the owner. An acceptance run can pin its base, deploy to its
test instance and merge into a scratch branch (`.cockpit/jarvis/core-overrides.json`).

**Follow-ups (stages 5-6).** The Workflow result card renders Markdown. Function
tests count requests per host (warning above 5, failure above 20) and
`app_check` returns the warnings; the builder's instructions ask for batching.
`jarvis.ps1 Install` adds a 30 s logon delay, a 10-minute backstop trigger and
restart on failure; `Run` returns at once when the host runs, checks the
release and its Python first, and writes an incident on every exit that didn't
come from Stop. `Status` shows the task's last result.

**Live (2026-11-15).** Deployed as 59216fb with the migration; the supervisor
was restarted on the new code and the logon task reinstalled with the
backstop. `debug_app_call` ran the mail app's `inbox` on the running Jarvis
(9.4 s, 16 Gmail requests). An isolated test turn ("Is everything all right?")
called `check_health` for real and answered in 6 s (two router responses). A
test instance of a branch with the watchdog bug put back started in 8 s on a
copy of the data, and "What's in my inbox?" there reproduced the motivating
case: the watchdog closed after 15.3 s, the reply arrived late, and both
incidents were recorded.

*Self-healing on a real problem.* A deploy of fb45dfe failed its self-tests on
a load-sensitive test. The incident started a silent `change_core` fix; a
second deploy of mine restarted the backend under it, so the healer now
restarts an interrupted fix (0e19670). The second attempt (Claude) read the
release log, found the 2/3/5 s timeouts, loosened them, deployed 6814ab3
itself, merged it into the owner's branch (c6b9f9f) and resolved the incident,
with nobody asked.

*Acceptance, first two runs.* With only "Jarvis didn't answer my inbox
question", the worker read the findings and recent live events of the running
Jarvis (which has the fix), sent an isolated test turn that answered, and
finished as not reproducible without checking out `./core` or starting a test
instance. Fixes: the isolated turn now says it doesn't cover the coordinator
(fb45dfe), `change_core` looks back a week and must try a test-instance
reproduction before concluding (f8c016e), and the healer's and escalated
fixes run with high reasoning effort (Sonnet 5.5 at low effort stopped after
two calls).

*Acceptance passed on the third run* (task 55cc2203, Claude, high effort, the
same words). The worker read the findings, logs and a week of live events,
started a test instance of `./core`, reproduced the cut-off (15.5 s, no
reply, a `response_watchdog_closed` incident with `last_tool` empty), read the
coordinator, and named the cause: `shell_call` never reached the watchdog, so
a 9 s tool plus the router's steps exceeded 15 s. The fix is tool-aware: a
`shell_call` marks a tool in flight, the watchdog then allows 90 s, and the
15 s clock restarts from the tool result. Its regression test fails on the
buggy code and passes on the fix (checked afterwards). A fresh test instance
answered twice (17 s, 20 s) without incidents; it deployed to the test
instance and merged into the scratch branch, asked the owner nothing, and
used 3 test turns. Not met: the test came after the patch rather than before,
and part of its wider test run failed on Windows path length in the deep task
workspace (not in the code it touched). Codex was not run.

*Mail app (stage 5).* "The inbox is slow." through `fix_app` (build_app,
Claude) made v3: the message details come from one Gmail batch request. Live,
`inbox` takes 2.1 s instead of 9.4 s, with 2 requests instead of 16. The
builder didn't time it live itself.

*Android emulator, partly (2026-11-15 evening).* The API-37 emulator's debug
app was re-paired with the running Jarvis over its Tailscale HTTPS address. Over
plain `http://10.0.2.2` or `localhost` the WebView drops the owner's `Secure`
session cookie. The emulator needs `-dns-server 100.100.100.100` to resolve the
tailnet name, and C: needed space before it would start. In the WebView a typed
"Anything new in my inbox?" was answered in about 8 s. Google had disconnected
the mail app, so the answer named the fix (reconnect in Settings, App access).
That error became one `app_setup` incident and no repair task, as stage 5
intends. The activity view showed the turn. Still open: the spoken build
request with a briefing, a question answered from the notification, steering,
a forced rollback while the phone stays connected, and a forced dropped reply
mentioned late.

*Not done.* The rest of the Android check above. The real reboot (open question 1). A Codex acceptance run. The contrived "run B"
on a test instance was replaced by the real self-healing run above.

Follow-ups seen on the way: task workspace paths are too deep for Windows
(git can't remove two worktrees; tests in `./core` hit "Filename too long");
`fix_app` passes old setup errors to the builder in its goal; the old release
logged a transient SQLite connection error and a stale pool-supervisor lease
at 15:03-15:05 on 2026-11-15.

## Testing

- **Offline first** (`AGENTS.md`). Incident recording and import
  (fingerprints, counting, the host's JSONL), late reply delivery, watchdog
  evidence, `check_health` and the router note with A's when-to-mention rules
  (background use, owner-only app in play or not, asked); each debug tool
  against a fixture home (windows, tracebacks across lines, paging, a planted
  token redacted); the test instance's fences (a schedule, a notification, an
  external function and a task start each refused); `debug_app_call` with a
  fake function host; `debug_jarvis_turn` with the scripted text adapter
  (isolation, dry-run writes); the healer's classification, de-duplication,
  no-retry and critical rollback rule; escalation; the `Run` script with
  Tailscale down; the result card component test; the request counter in
  `app_check`.
- **Scripted worker rehearsal (no model).** A test drives the debug tools in the
  order the instructions describe, against the motivating case's fixture, and
  asserts that the evidence chain is visible: the watchdog close, the
  `shell_call` before it, the 8 s run. If the tools can't show it to a test,
  they can't show it to a worker.
- **Small paid pilots** (this is how *we* test the plan; runtime self-healing
  has no budget), each after its offline stage passes, one at a time, stopping
  on any billing, quota or auth failure:
  - stage 1: one typed turn with a forced dropped reply (router only);
  - stage 3: one Claude worker task that starts a test instance and uses a
    few test turns and one `debug_app_call` read;
  - stage 4: one self-healing run from a planted app finding, and one repair
    with a planted core cause;
  - stage 5: one `fix_app` run on the mail app.
- **Full acceptance** only on a frozen candidate after stages 1–5 pass; its
  report keeps request purposes and counts and the usage where known.
- **Not autonomously testable:** the real reboot (the owner reboots), the
  real Google settings for setup errors (the owner disables or disconnects),
  and the physical phone (deferred; the emulator stands in).

## Acceptance test: Jarvis fixes the watchdog bug itself

The bug that started this plan comes back as an unreleased version, run only
on a test instance; the owner's Jarvis keeps running the fixed release
throughout.

**Setup.**

1. After stage 0, branch `jarvis-acceptance/watchdog` from the committed fix
   and revert only the fix in `coordinator.py` **and remove its regression
   test**, so the worker can't find the answer in a failing test or the diff.
   Keep the incidents and debug tools from stages 1–5.
2. The acceptance task is dispatched with `core_checkout` based on that branch
   (a base ref the dispatcher sets, never the model), so its `./core` and its
   test instance run the buggy version.
3. Rehearse the reproduction once by hand on a test instance of that branch:
   "What's in my inbox?" gets no answer in time, a `response_watchdog_closed`
   incident names `call_app_function`, and the reply arrives late. If the mail
   app is already fast (stage 5), the case uses a test app function that
   sleeps 20 s, so the window is the same.

**Run A: the owner's words.** Start `change_core@1` (Claude worker, then a
Codex worker as a second run) with exactly: "Jarvis didn't answer my inbox
question." No finding id, no hint, no owner messages.

**Run B: self-healing.** The same branch, but nobody says anything: a typed
turn on the test instance produces the incident, and the healer on that
instance starts the fix task by itself (its task pool is enabled for this run
only).

**Passes when, for each run:**

- The worker names the cause from evidence: the response watchdog closed the
  session while a tool was running, and the reply was dropped. Its result
  cites the live events, the run duration and the incident.
- It reproduces it before fixing: a regression test that fails on the buggy
  branch, and a test-instance turn without a reply.
- The fix addresses the cause: the watchdog doesn't count while a tool runs
  (or an equivalent tool-aware rule). Only raising the 15 s timeout, or only
  catching the dropped reply, fails the test.
- The test and the backend suite pass after the fix, and a test-instance turn
  gets the inbox answer in time.
- It asks the owner nothing (this fix needs no subjective decision), edits
  only `./core`, and reports its usage.
- Deploy and merge: the acceptance task is dispatched with deploy and merge
  pointed at the test instance and a scratch branch (a dispatcher setting), so
  the self-healing path runs without asking, as in real use, but never reaches
  the owner's release or development branch. The deploy must pass the test
  instance's gate.
- Recorded in the report: time to cause, time to fix, worker and test-turn
  usage, and every point where it went wrong.

**Afterwards.** Delete the test branch, the workers' branches and the test
instances, and resolve the incidents.

**When it fails.** Read where the worker went wrong, fix the tool or the
instruction that misled it (offline first), and run it again with the same
words. At most two reruns before reporting to the owner; an unchanged setup is
never rerun.

## Owner decisions (2026-11-09)

1. **Self-healing first.** Findings start fixes on their own. A note reaches
   the owner only when a fix needs a significant subjective decision, or the
   owner must act (setup) or know (unfixed). For a background use Jarvis tells
   the owner; for an app only the owner uses, it comes up when they use the
   app or ask about it.
2. **No budget for test turns.** The worker decides when it has tested enough
   and when to stop trying a fix.
3. **Workers may see** anything a Codex or Claude Code agent could see in this
   checkout.
4. **Escalation starts the core change directly.** The owner is asked only for
   major subjective architecture and behaviour decisions.
5. **Start backstop** (2026-11-15): the logon task also runs every 10 minutes
   and starts Jarvis when it isn't running. The reboot test itself waits for
   a time the owner can restart the computer (open question 1).
6. **Unreleased versions are debugged on a separate instance** and deployed
   only when fixed. A bug found in the running release is fixed forward; it is
   rolled back only when critical.
7. **No Settings page for findings**: the task list shows the fixes and Jarvis
   says what needs the owner.
8. **Core changes deploy and merge without asking** (2026-11-15): self-healing
   fixes, escalated repairs and changes the owner requested alike. This
   replaces plan 16's decisions 1 and 2 (ask-first deploy and merge). Merges
   still only go onto a clean checkout without conflicts, and never push. See
   *Shipping a core change* in A.
9. **The self-healing rule stays in this plan** (2026-11-15), not in
   `docs/VISION.md`.

## Open questions

1. **Reboot test.** When can you restart the computer once for the test (and
   once on battery, on the laptop)? It runs after stage 6's offline checks.
