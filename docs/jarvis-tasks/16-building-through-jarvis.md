# Building through Jarvis

Status: **approved** 2026-11-08; stage 1 built the same day. Follows the [vision](../VISION.md)
principles "modular add-ons that Jarvis builds and maintains" and "show, don't
just tell", and the North Star's "needs no maintenance".

## Goal

The owner builds features (apps first, the core when needed) by talking or
typing to Jarvis, about as well as in Codex or Claude Code today:

- Jarvis works the request out with the owner first, or starts and takes
  corrections while it works.
- The agent can ask questions, with options, and keeps working where it can.
  A pending question reaches the owner as a notification.
- The owner can watch what the agent is doing without being flooded.
- Jarvis can change its own core, rebuild, restart itself or parts of itself,
  and roll back on its own when a change breaks it.

The first real test after this plan is an email/calendar app built through
Jarvis (the Pilot section).

## Where it stands today

| Need | Today | Gap |
|---|---|---|
| Build an app | `build_app@1`, `fix_app`, install, rollback | none for the build itself |
| Questions | `task_question`: one free-text question; the run checkpoints and stops | no options, no multiple questions, always blocking |
| Pending-question notification | Web Push with a deep link (`updates/notifications`) | answering from the notification itself |
| Steering a running task | `continue_task` queues a *pending* run after the current one | a message never reaches the running agent |
| Working it out first | the Live prompt asks one clarification when the outcome is undefined | no briefing step for build work |
| Seeing the work | `TaskDetailScreen` polls every 3 s and lists every event as a chat message | crowded; no grouping, no change counts |
| Secrets for apps | `grants.secrets` is in the manifest but not implemented; the function host passes on no secrets | an app can't hold a token |
| OAuth | none | an app can't connect an account |
| Core self-changes | trusted mode and `TASK_PROJECT_ROOTS` let a worker edit and commit this checkout | edits the live checkout; no restart path (workers die with the API); no rollback |
| Host durability | `personal_host serve` stops everything when one service exits | no restart, no auto start after a reboot |

## Workstreams

Each stage lands separately, with its own tests, in the order in Stages.

### A. Questions the owner can answer quickly

**Question shape.** `task_question` takes 1–4 questions per call, each with:

- `question`, a short `header`
- `options`: 2–4 of `{label, description}`, optional (free text when absent);
  the agent puts its recommendation first
- `multi_select`; free text ("Other") is always allowed
- `blocking`: `true` stops the run as today; `false` (default when options are
  given) lets the agent continue on its recommended option and adjust when the
  answer arrives (through steering, B)

`TaskQuestion` gets `options_json` and `answer_json`; `answer` stays the text
form the agent and the voice use. One call is one durable question group, so
it's notified once.

**Answering.**

- Task page and phone: buttons per option, a text box for Other.
- Voice: `answer_task_question` accepts the option label or free text. Jarvis
  reads a question with its options briefly and only when the owner asks or
  the question blocks.
- Web Push: the notification carries the first question and up to two option
  actions (the browser limit); tapping an option answers it without opening the
  app. Other choices open the task page on the question.

**Who answers.** Background orchestration may answer a worker question from
known preferences today. Questions in build work (`build_app`, `fix_app`,
`change_core`) are marked `owner_only`; orchestration may add context to them
but never answers them.

**Built 2026-11-08 (stage 2, blocking questions).** `task_question` takes
`questions` (1-4, each with an optional `header`, 2-4 `options` and
`multi_select`); `services/tasks/questions.py` checks them, renders the plain
text the voice reads, and turns answers into text for the agent plus
`answer_json` choices. `TaskQuestion` gained `questions_json`, `answer_json` and
`owner_only` (set when options are offered or the workflow is `build_app`;
orchestration skips such questions and may not answer them). The task page
shows the open question as a card in the conversation: one tap for a single
one-choice question, otherwise pick and Answer, always with room for the
owner's own words. Notifications carry up to three `options` for a single
one-choice question: Web Push shows two buttons and answers from the service
worker; Android shows three, requires unlocking, and answers through
`NotificationActionReceiver` (one answer per delivery). A live pilot (Claude
worker, three options, answered on the page) resumed and finished correctly.
Not yet tried live: answering by voice and from a real phone notification
(the Android change needs a published app update). Non-blocking questions
follow with steering (stage 3).

### B. Working it out together, and steering

**Changed 2026-12-01 (owner):** a build request specific enough to build
starts at once, with no confirmation or summary back. Only a request too
vague to build opens the brief below (`build_app` `ask_first`), with the one
or two questions that matter; Jarvis starts it as soon as the answers settle
it, without a separate "go". `fix_app` is only for something broken: Jarvis
had been routing specific changes through it to skip the brief.

**Briefing (before dispatch).** Build requests (new app, app change, core
change) get a short briefing instead of an immediate start:

1. Jarvis creates the task in a new `briefing` state with a draft brief: goal,
   what it will build, the choices that matter, what it assumes.
2. It asks only the 1–3 details that change the outcome, by voice or in text,
   and updates the brief as the owner answers. The brief is visible on the task
   page while they talk.
3. "Go" (or an equivalent) starts it. When the owner says to start right away,
   Jarvis starts with stated assumptions and treats later remarks as steering.

The brief is the task's first turn, so the worker reads it like any request.
Typed requests use the same tools through Jarvis text turns
(`jarvis/daily.accept_text_turn`), so typing and voice behave the same.

**Built 2026-11-08 (stage 4, voice and task page).** Tasks have a `briefing`
status (active, never claimed: workers take only `queued` tasks).
`task_service.dispatch(briefing=True)` admits the task there, keeping the
brief's lines, and records `task.briefing`; `update_brief(brief=, start=)`
rewrites the goal and the request turn and records `task.brief.updated`, or
queues it and records `task.brief.started`. A follow-up to a briefing task is
refused: the brief is where changes go. Jarvis's `build_app` opens a brief by
default (a draft from Jarvis, or the request as one line); `start_now` skips
it, and `fix_app` repairs start at once. The new `update_brief` tool revises
the brief (the request line stays first) or starts it. The task page shows
the brief instead of the activity, with Edit and Start building
(`POST /api/tasks/{id}/brief`); the task list puts briefs with open questions
at the top.

Typed requests (built the same day): GPT-Live takes only audio, so a typed
turn without a voice session goes to the `jarvis_text` adapter
(`services/jarvis/text_adapter.py`). It runs the router voice delegates to:
the same model, instructions, Jarvis tools and operation history
(`ClientDelegation`), plus a note that the reply is read, not spoken. Tool
calls cross the coordinator as `shell_call` events like voice, and the
router's final reply becomes Jarvis's message. A recorded session that no
process holds any more (after a restart) is replaced on the next typed turn.
Tests keep the scripted adapter (`settings.jarvis_typed_adapter`). A live
typed build request opened a brief and asked two questions; typed answers
revised it without starting. Typing while a voice session is open still goes
to GPT-Live, which cannot read text.

**Steering (while it runs).** `continue_task` on a running agent task delivers
the message into the running turn instead of queueing a new run:

- `WorkerSession` gains `steer(text)`. Claude: `client.query()` during a
  response (the SDK queues it into the conversation). Codex: the App Server's
  turn steering (verify against the pinned version in `codex_native`; when
  absent, interrupt and resume the same thread with the message).
- The message is a durable task turn first, then delivered; the worker records
  `task.turn.steered` when the harness accepted it. A message not delivered
  before the run ends becomes the next run's input (today's pending path), so
  nothing is lost.
- Answers to non-blocking questions use the same delivery.
- `test_harness_contract.py` covers steering for both harnesses.

**Built 2026-11-08 (stage 3).** A message sent while a task runs is a durable
turn on a pending run first. The runtime polls for waiting turns (every 0.5 s)
and steers each one the running run can take in: same execution request, no
other result, no required screen context; anything after one that needs its
own run waits too. `WorkerSession.steer(key, text)` delivers and the harness
reports `Steered(key)` only once the turn took it in: Codex when `turn/steer`
succeeds (it refuses an ended turn), Claude when the CLI echoes the message
(`--replay-user-messages`), which a live probe showed happens at the next step
and folds into the same turn. `task_service.record_steered` then moves the
turn onto the running run (so recovery context includes it), deletes its
pending run and records `task.turn.steered`. A message the turn never took in
stays pending and becomes the next run. `task_question` takes `blocking`
(default true; the agent sets false when it can continue on its
recommendation); a non-blocking answer is admitted as a `question_answer`
turn through `continue_task`, so it steers or starts the next run. Permission
requests always block. The task page shows a steered message where the agent
took it in, a waiting one as "Not read yet", and while the task is active the
composer reads "Message the agent…" without result or tool options.

### C. Seeing the work (live activity view)

No diff viewer. A compact, live view of what the agent is doing, grouped the
way Claude Code and Codex group it.

**Grouping (`frontend/lib/task-activity.ts`).** The page groups the stored
native items itself, because it already holds the task's events and only adds
new ones; a backend projection can come later if voice or another client
needs the same groups. The segments:

- An agent message (a progress update, an explanation) is a visible line and
  splits the tool calls into groups.
- Consecutive tool items between two messages form one collapsed line, for
  example "Ran 6 commands · edited 3 files · searched the web twice
  · +142 −37". Expanding shows each item with a one-line summary; command output
  and file contents only on a second expand.
- While a group is active, only its current item is shown under the group line
  (spinner, item summary, elapsed time). It folds into the group when done.
- Subagents are one nested group each. Questions, answers and steering messages
  appear inline where they happened.

**Change counts.** Per group and per task: files changed and lines added and
removed.

- Core changes: `git diff --numstat` of the task's worktree against its base
  commit, taken after each group (authoritative).
- Apps: a numstat of the package source against the previous version.
- Elsewhere: from `fileChange` items (Codex diffs; Claude Edit/Write inputs).

**Header.** Status, current step, elapsed time, total +/− and files, tests
passed or failed when the agent ran them, usage where known.

**Live updates.** The task page fetches only new events
(`GET /api/tasks/{id}?events_after=<sequence>`) every second while the task is
active and every 5 s otherwise, instead of the full task every 3 s. A push
stream can replace it later if polling isn't fast enough. The phone shows the
same screen in its WebView. By voice, "what is it doing?" answering from the
current group is left for stage 4.

**Current step.** Both adapters record `agent.native.item.started` when a tool
call begins (Claude: the tool-use block; Codex: `item/started` for MCP calls
and web searches), in addition to the existing `agent.native.action.started`
for commands, file changes and subagents. These are display records only.
`project_write` returns `lines_added` and `lines_removed`.

**Built 2026-11-08 (stage 1).** The task page reads as one conversation:
agent messages (markdown; long ones fold), group lines without a frame that
open to a left rule with a bullet per step, the owner's follow-ups and answers
as message bubbles, and a one-word outcome ("Completed"; a failure adds its
reason). Small grey lines explain a pause or a different agent: a switch to
another agent, a subscription limit, a worker that stopped and was picked up
again, and pause, resume or retry (with "by Jarvis" when Jarvis did it). Other
lifecycle events, runtime progress and a plain result that the agent's messages
already said are not shown; the raw event list was removed from the page (the
task API still returns every event for debugging). A chat-style reply box ends
the page. The side card shows only status, agent, importance and what needs
attention.

**Results and details (2026-11-29).** A published result (a report, an app
build or a file) closes the turn that made it, before the next follow-up. Only
the latest one is open as a card; earlier ones (often older versions of it)
fold to one "Result: title" line that opens to the card, so the bottom of the
page is the latest result or the running work. The side card is gone: the
header shows the title and status, with the primary control (Cancel, Resume or
Retry); a "Details" toggle under the title opens agent, model and tokens,
importance, yield and suspend, restart, the related conversation and the
targets. Only what needs attention (a requested cancellation, an absent worker,
a status reason) stays in view above the activity. Long words such as paths
wrap, so the page never scrolls sideways on a phone.

**Task names and the task list (2026-11-08).** Every task has a short stable
`title`; `goal` keeps following the latest request. Jarvis's `dispatch_task`
gives one (it knows the conversation); otherwise a small model names the task
right after dispatch (`services/tasks/titles.py`, the chat title generator with
a task prompt), the way Claude Code and Codex name sessions. The task page shows
the title with status and age, and the first request opens its conversation.
The list shows per task a status icon, the title, one plain-text line on where
it stands (waiting for your answer, working, queued, or the start of its
summary) and a short relative time, with a microphone for voice requests:
tasks that need you first, then running work, then the rest by recency. Worker
pool details sit behind "Workers ready".

### D. Secrets and account connections for apps

**Secret store.** `app_platform/secrets`: values encrypted with Windows DPAPI
(current user), stored in `apps.db`. No key management.

- A manifest's `grants.secrets` names the secrets an app may read.
- The function host hands a granted secret to a function on request
  (`secrets.get(name)` over the host bridge), never through the environment,
  the app UI, task context or a model prompt.
- When an app needs a secret, the worker asks a `secret` question. Its answer
  form is a password field on the task page; the value goes straight to the
  store, and the question records only "provided".
- The owner can view the names, replace and delete them in Settings.

**OAuth.** A platform service, so each app doesn't write its own:

- The manifest declares `oauth: {provider, scopes}`. Google comes first.
- The owner creates the Google Cloud OAuth client and enters its ID and secret
  once (a `secret` question). Jarvis never creates accounts or clients.
- Consent: Jarvis sends a link; the owner approves in the browser; the
  callback on the Tailscale host stores the refresh token as a secret of that
  app.
- Functions call `oauth.token(provider)` and get a fresh access token; refresh
  and revocation are handled by the platform. App status shows a connection
  that needs signing in again.

**External effects.** An app's Jarvis tool that sends or changes something
outside Jarvis (send mail, create an event) declares `effect: external` in the
manifest. Those tools go through the existing connector permissions
(`connector_permissions`: allow, ask first, disabled; default ask first) and
its uncertain-operation journal. Reads need no approval.

### E. Changing the core safely: releases, restart and rollback

**Principle.** Jarvis never edits or runs from the checkout the owner develops
in. The running Jarvis runs from a release; every change, from Jarvis or from
the owner, reaches it through the same deploy path, and every deploy can be
undone in seconds.

**Supervisor.** `personal_host` becomes a small, rarely changed supervisor:

- It runs the backend (API and task pool) and the frontend as separate
  services, restarts a crashed service with backoff, and reports a crash loop.
- It owns deploys and rollbacks, so a restart never kills the process that
  carries it out.
- A Windows scheduled task starts it at logon. This also replaces the WMI
  workaround for starting it outside a session.
- The supervisor itself updates only on an explicit owner request (stop,
  replace, start); everything else is updated by it.

**Releases.** `releases/<commit>/` holds a built copy: a git worktree at that
commit, the backend environment (`uv sync`, fast through the uv cache) and the
built frontend. `releases/current` points to the active one; the last three are
kept. Data stays in one shared `data/` folder outside the releases.

**A core change (`change_core@1`).**

1. The worker works in its own worktree on a branch `jarvis/<task-slug>` cut
   from the deployed commit, and commits there. The owner's checkout is
   untouched.
2. It runs the checks that matter for the change (backend tests, frontend
   types and tests, build) and reports them in the activity view.
3. It requests a deploy through an MCP tool (`request_deploy`, with the commit
   and which parts changed). The task waits in a `deploying` state.
4. The owner approves the deploy (ask first, decided 2026-11-08).
5. The supervisor builds the release, snapshots the SQLite databases
   (`VACUUM INTO`) when the release migrates, and restarts only the changed
   parts: the frontend alone for a frontend change, the backend (after letting
   running tasks reach a checkpoint, up to a time limit) for a backend change.
6. Health gate: the API's health, the task pool up, the frontend serving, the
   Live session setup reachable (no paid call), and a few self-tests from L0.
7. Failure within the gate or a crash loop in the first minutes: the supervisor
   switches back to the previous release, restores the snapshot if the schema
   changed, and records why. The owner gets a notification; the task resumes
   (durable task recovery already handles restarts), reads the deploy outcome
   and can fix and try again.
8. Success: the task reports and asks whether to merge its branch into the
   development branch; it merges when the owner agrees. It never pushes.

Restoring a snapshot loses data written since the deploy; that's reported. The
owner can also say "roll back" (`rollback_release` tool) or use Settings.

**The owner's own changes** deploy the same way: `scripts/jarvis.ps1 Deploy`
builds a release from a commit and goes through the same gate and rollback.
Tested data migrations stay the normal way to change the schema.

**Android.** A core change that touches the app can publish an update
(`publish-update.py`), ask first. Android can't install a lower versionCode,
so an Android rollback publishes the previous build with a new versionCode.

**Apps** already have versions and rollback; the Settings page lists app and
core releases together.

**Built 2026-11-08 (stage 5).** `releases.py` builds `.cockpit/releases/<commit>/`
(detached worktree, `uv sync --frozen`, `npm ci`, `next build` with the home
`.env`'s `NEXT_PUBLIC_*`; 93 s cold). `current.json` names the active release
and the one before it. A release finds its data and `.env` through
`AI_COCKPIT_HOME` (the checkout): `Settings` resolves data paths against the
home `backend/` and code paths (`alembic.ini`, Playwright) against its own.
`personal_host` is the supervisor. It runs backend and frontend from the
release, each in its own job object, and restarts a crashed service with
backoff (1, 2, 4… s up to 60). Three crashes within two minutes count as a
crash loop: the host reports Needs attention, and after a switch it rolls back.
Deploy and rollback requests are files in `.cockpit/jarvis/requests/`; outcomes
go to `.cockpit/releases/history.jsonl`. A deploy goes through these steps:
build in a thread while the old release keeps serving, stop only the parts
whose paths changed (the backend gets 25 s to stop gracefully), take a `VACUUM
INTO` copy of the core and apps databases when the backend restarts, switch,
then a health gate (150 s: API, worker online, frontend) and 180 s of watching.
Failure restarts the previous release, and restores the copy when the release
touched `backend/alembic/`. A manual rollback over a migration uses the copy
taken before that release, or is refused without one. The newest three releases
are kept, plus any that a service or the supervisor still runs from.
`jarvis.ps1` gains Deploy, Rollback, Releases, Restart, Install/Uninstall (a
logon scheduled task running `Run`), and Start uses the task when installed.
Live on the personal host: a killed backend was back in 6 s. A release whose
backend failed at import (and was marked as migrating) was rolled back about
20 s after the switch, with both databases restored. A frontend-only release
restarted only the frontend. `Rollback` returned to the previous release. The
logon task started the host. Not covered: the health gate does not yet check
the Live session setup or run L0 tests (`change_core@1` runs the checks
before it asks to deploy). The owner gets no notification after an automatic
rollback yet (stage 6). A real reboot at logon was not tried.

**Built 2026-11-08 (stage 6).** `build_app` takes `core: true` for a change to
Jarvis itself and starts `change_core@1` (with the same brief). Its tools
(`core.change@1`, core workflows only) live in `app/services/core_changes.py`:
`core_checkout` makes `./core` in the task workspace, a worktree of the home
checkout on `jarvis/<title>-<task>`, cut from the running release, with `uv sync`
and `npm ci`, and returns the check commands for `project_command` (which now
runs without `AI_COCKPIT_HOME`, so tests in `./core` use that tree).
`core_deploy` commits the worktree and asks the owner (Deploy / Not now, with
what restarts and why the last deploy failed). After Deploy it puts the task in
`waiting_until`, then hands the commit to the supervisor with the task's id; the
reminder scheduler wakes the task as soon as that request's outcome is in the
history. The next call returns deployed, rolled back or failed with the
reason, and a failed deploy is also published as progress. `core_merge` asks
again and merges with `--no-ff` into the owner's current branch, aborting on a
conflict; it never pushes, and it removes the worktree afterwards. Answers in
the owner's own words never approve by themselves: the worker asks again.
The deploy now also runs the L0 self-tests (`app.selftest offline` without
drivers, media and Android) in the built release before switching, and the
health gate builds the Live session setup (`/api/jarvis/live/setup-check`,
no OpenAI call). The self-tests retry once, because a timing-sensitive test
can fail under the parallel run's load. Workflow digests ignore line endings, so a
release worktree (CRLF on Windows) matches the allowlist. The task MCP server gets
`--home` because harnesses start it with a reduced environment; Codex and Claude
MCP tool calls may take 30 minutes.
Live pilot (Claude worker, one task): asked to add the active voice to the
setup check, the worker made the change and test in `./core` and asked to
deploy. The first deploy failed the self-tests (a load-sensitive coordinator
test, since loosened); the worker read the log, re-ran the test alone and asked
to deploy the same commit again. That release switched, and three forced backend
crashes rolled it back within 30 s; the task woke with the reason. The worker then stopped,
following its two-failure rule; after a message that the crash was deliberate it
asked again, deployed (the change answered live), asked to merge, and finished
on "Not now" without touching the owner's branch. Not covered live: an approved
merge (offline tests only), Codex as the worker.

**Built 2026-11-08 (stage 7).** Secrets are encrypted with DPAPI
(`app_platform/secrets.py`) and stored in `apps.db` (`app_secrets`, removed
with the app; `platform_secrets` for the Google client). A manifest grants them
in `grants.secrets`; functions read them with `cockpit.secrets.get(name)`. The
owner sets them in Settings, App access, not through a task question: values
never pass through a task, its history or a model. The builder says in its
result what to set. `oauth: {provider: "google", scopes}` connects an account
(`app_platform/oauth.py`): Settings opens Google's consent page in the browser
(Google refuses embedded WebViews), and the callback
(`/api/app-oauth/callback`, authorized by its signed state, since the phone's
browser has no session) stores the refresh token as an app secret.
`cockpit.oauth.token("google")` returns a cached or refreshed access token; a
refused refresh token marks the connection `needs_sign_in`. A function with
`effect: external` (`app_platform/effects.py`) is allow, ask first (default) or
disabled per function, kept in `apps.db` (`app_permissions`) rather than the
task-bound connector permissions. When Jarvis calls an ask-first function, the
first `call_app_function` returns a single-use confirmation for that exact
input, and Jarvis asks the owner before calling again. Schedules and events
run an external function only when it is allowed. The app's own UI runs it,
because the owner presses its button. `app_status` reports `access.missing`.
Package tests see `test-<name>` secrets and a test token. The owner creates the
OAuth client (a Web application with the redirect URI that Settings shows).
Live on the personal host with a "Google check" test app: a secret saved
through Settings, the owner's Google sign-in through the Tailscale callback, and
a function calling Google's userinfo endpoint with the stored token (it read the
account name and the secret). Asked by typed Jarvis to send a note with the
ask-first function, Jarvis asked first and ran nothing; after "yes" it ran
once. Not covered: a token refused by Google live (offline test only), and
answering by voice.

**Pilot 2026-11-08 (stage 8).** At the owner's request the build was started
from a written request through the tasks API, not by voice, and pinned to
`claude-opus-5-5` (`TASK_EXECUTION_MODEL_ALLOWLIST`). It built and installed
`mail-calendar`: inbox, Gmail search, the next 7 days, and send mail and create
event as `effect: external`. It took about 2.5 minutes, asked no questions,
and its 7 function and 7 UI tests passed. On the owner's real account (the
OAuth app published in production, because Google refused the account as a
test user) the reads worked once the Gmail and Calendar APIs were enabled.
The automatic repair started by the disabled-API errors changed nothing and
named the cause. Typed Jarvis answered calendar questions. The inbox question
first got no reply: the coordinator's response watchdog (15 s without an
`assistant_*` event) closed the session while the slow `inbox` function ran,
and the finished reply was dropped silently. The watchdog now pauses while a
tool runs and counts again from its result, and the question was answered in
about 20 s. The owner judged the rest tested through live use: sending and
creating live, the voice-started briefing, and the final Android emulator
check were not run here. Found along the way:
- A reboot left Jarvis stopped with empty host logs; `jarvis.ps1 Run` and
  `serve` now log their steps.
- Setup errors start a paid repair.
- The result card shows raw Markdown.
- The inbox makes one Gmail call per message.

The self-debugging plan (17) covers these, and how Jarvis can find such
problems itself.

## Stages

| # | Stage | Done when |
|---|---|---|
| 1 | Activity view (C) | the task page shows grouped, live activity with +/− counts; existing tasks render correctly |
| 2 | Questions with options and notification answers (A) | an agent asks a 2-question group with options; it's answered from a notification and by voice |
| 3 | Steering and non-blocking questions (B) | a message reaches a running Claude and Codex turn; an undelivered one becomes the next run |
| 4 | Briefing (B) | a voice and a typed build request each go through a brief before starting |
| 5 | Supervisor and releases (E, without core self-change) | crash restart, `Deploy`, gated rollback of a deliberately broken release, logon start |
| 6 | `change_core@1` (E) | Jarvis makes a small core change from a request, deploys it, and recovers from a forced failing deploy by rolling back |
| 7 | Secrets and OAuth (D) | a test app stores a secret, connects a test Google account, and an external effect asks first |
| 8 | Pilot | below |

Stages 1–4 make building through Jarvis comfortable; 5–6 make it durable; 7 is
needed only for apps that reach accounts. 1 comes first because every later
stage is easier to watch and debug with it.

## Testing

- Offline first (AGENTS.md): presenter tests for grouping and counts, schema
  and migration tests for questions and secrets, harness contract tests for
  steering, supervisor tests with fake services (crash, crash loop, gate
  failure, rollback, snapshot restore), browser tests of the task page and
  question buttons, emulator checks for notification answers.
- Paid pilots are small and targeted: one live steering turn per harness, one
  briefing by voice, one `change_core@1` run.
- Not autonomously testable: real Google consent (the owner signs in), the
  scheduled task at logon after a real reboot, answering from a real phone's
  notification. These are listed in each stage's report.

## Pilot: an email and calendar app

Once stages 1–7 pass, the owner builds the app through Jarvis, with Claude Code
watching:

- A briefing by voice, then typed corrections while it runs.
- Read access first (inbox summary, upcoming events, search); sending and
  creating events as ask-first tools.
- Judged by: how many times the owner had to step in outside Jarvis, how
  clear the activity view was, and whether questions and notifications arrived
  when they should.

## Final check on the Android emulator

After the full plan, before the pilot counts as done, the main flows run once
on the Android emulator with the existing harness (`android/scripts/`, debug
audio input and playback recording): a spoken build request with a briefing, a
question with options answered from the notification, a steering message while
the task runs, the activity view in the phone's WebView, and a core deploy that
is rolled back after a forced failure while the phone stays connected.

## Owner decisions (2026-11-08)

1. Core deploys ask first.
2. Jarvis asks before merging its branch into the development branch and may
   merge it when the owner agrees. It never pushes.
3. The supervisor starts at logon through a scheduled task.
4. For the pilot the owner creates the Google OAuth client; Jarvis says when
   and how when stage 7 gets there.
