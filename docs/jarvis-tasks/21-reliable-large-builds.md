# Reliable large builds

Status: **approved** 2026-11-24 (owner decisions at the end). Follows
plans 19 and 20 and the [vision](../VISION.md): "always available, quick and
needs no maintenance", "asks only when necessary" and "modular add-ons that
Jarvis builds and maintains".

## Goal

The owner asks once, by voice, for an app described in a document. The call
stays up, the build survives whatever else Jarvis is doing, the result is
checked against the whole document, and the owner hears the outcome without
asking.

## What happened (2026-11-23, UTC; local is one hour later)

| Time | Event |
|---|---|
| 22:16-22:18 | Barcode scanner asked for, briefed, built and installed in 42 s of work. Two calls dropped |
| 22:26-22:27 | The owner pastes the guide's path twice. Jarvis asks what to do with it, then says it can't read it and asks for an upload |
| 22:27 | The owner says Jarvis should be able to open a pasted "URL". Jarvis starts a core change for web pages; the local file stays unreadable |
| 22:29 | The food tracker is briefed. "The agent can read it" goes to `continue_task`, which refuses: the task is still being briefed. Call drops |
| 22:32:58 | "Start building the app": the build starts |
| 22:33:57 | Both workers stopped at once; the core change was running the full test suite. Both retried |
| 22:35:30 | Both stopped again in the same way. No further retry, no message to the owner, no incident |
| 22:42 | The owner asks. Jarvis can only say "the worker stopped before a safe point" |
| 22:43-22:48 | Restarted by the owner; built in 5 min 22 s and installed |
| Core change | Still interrupted; its unfinished code is in its task workspace |

## Findings

**Proven** means seen in the logs, database or code. **Likely** fits the
evidence but has another possible cause.

### A. Calls drop

1. **Proven: notes over 500 tokens.** Five `provider_error` events (22:16:52,
   22:18:01, 22:28:01, 22:29:57, 22:33:12): "Context append text must not exceed
   500 tokens". `notes.render` has no total cap and
   `openai_live_adapter.py` sends it whole on any change.
2. **Proven: one rejected update ends the call.** `provider_error` sets the
   session to `disconnected` (`coordinator.py`). The phone then stops listening
   for "Hey Jarvis" until it is rearmed (reported by the diagnosis session).
3. **Proven: self-healing misses it.** The incident key holds the unique
   `client_event_id`, so five drops are five first-time "transient" incidents;
   `healer.classify` needs three of the same.
4. **Unexplained:** closes at 22:15:24 and 22:23:34. Who closed a call is not
   stored.

### B. Workers die together

1. **Proven: losing the supervisor lease kills every worker.** Any exception in
   `TaskPoolSupervisor.run` reaches `finally: _stop_children()`. First time:
   "Supervisor assignment authority is stale". Second: "database is locked" on
   a worker heartbeat update.
2. **Proven: no other supervisor took over.** Generations went 78, 79, 80 in
   one process. The first error therefore fits a lease (15 s) that expired
   between its heartbeat and the assignment.
3. **Found 2026-11-24: the disk** (see "Built"). Both times the full suite ran (8 test processes on a
   16-thread machine, no lower priority) while the phone wrote to the same
   database. What held the lock was not recorded then.
4. **Proven: the phone writes once per event.** `JarvisEventStream.kt` calls
   `updateDevice` for every stream event: 5,325 `PATCH` requests in about
   35 minutes, each a write to the core database.
5. **Proven: no checkpoint, no word.** The build had one recovery decision; the
   second death had none, no presentation, no notification and no incident.
   Why the second got none is not established.

### C. From request to build

1. **Proven: Jarvis can't read a local file.** Workers can (plan 18); the
   conversation has no tool for it and didn't offer a worker.
2. **Proven: the request was misread.** The owner meant the pasted path; the
   core change reads public web pages only.
3. **Proven: the brief adds a round.** The owner had said "build the app from
   this document"; the build still waited 3 min 41 s for "go".
   A correction during briefing is refused instead of changing the brief.
4. **Proven: "I've drafted the app"** was said when only a brief existed.
5. **Proven: overheard video was taken as the owner's words** for minutes and
   stored in the conversation.

### D. The food tracker itself

The import function, run in memory on the real file, took 0.9 s: 608 foods,
all 2,310 entries, 4 meals. The earlier worry about loading large data was
wrong. Nothing is imported in the installed app yet (no records, files or runs).

| Guide | Result |
|---|---|
| Today screen, quick add, recents, meals, undo, barcode cache | Built, checked with fixtures only |
| Offline NEVO search | **Empty until the owner downloads and imports a file.** The report says it "couldn't access NEVO"; the build made no attempt, and RIVM's page answers |
| Backup and export | **Incomplete:** the latest 200 entries of 2,310 |
| Per-100 g or per-100 mL basis | **Lost on import:** every food becomes per 100 g, though 118 entries are in ml |
| Open Food Facts | Never called by the build; the endpoint answers |
| Screenshots, required by the builder's own step 3 | Never opened |
| Seed recents from Virtuagym | A button the owner has to find, and a file to pick |

### E. Missing capabilities

1. **Records can't be paged or filtered by range.** `query_records` has equality
   only and at most 200 rows, although plan 13 promises ranges. This caused the
   incomplete backup and will limit any history, trend or chart.
2. **A builder can't deliver data with an app.** It may read the owner's files
   but has no step to load them after installing.
3. **A builder stops at install.** It never runs the installed app, so no real
   lookup, import or photo is tried.
4. **No requirement check.** Nothing compares the result with the document;
   gaps appear only in the report's small print.
5. **Jarvis can't explain a dead worker.** `get_task` returns "no_checkpoint";
   the supervisor's error is only in the log.

## Workstreams

### 1. Calls that stay up (A)

1. Cap what is appended: at most 400 estimated tokens per append, newest and
   asked-about tasks first, "and N more" for the rest, which Jarvis looks up.
   Applies to notes and to spoken announcements.
2. A rejected client update (`invalid_request_error` with one of our
   `jarvis-live-update` ids) releases its reservation, records one incident and
   leaves the call open. Authentication, session and transport errors still end it.
3. Incident keys use the error code and message without ids. A rejected
   request of our own is classified `code` at once, not `transient`.
4. Store who closed a call and why on every close path.
5. The phone returns to "Hey Jarvis" after a failed call.

### 2. Workers that survive (B)

1. A lost lease or locked database no longer kills workers. The supervisor
   stops assigning, retries with back-off and takes its lease back under the
   same identity; it stops workers only when another live owner holds a newer
   generation, or on shutdown. The fence checks on every worker write stay.
2. Renew the lease in its own small loop, apart from assignment and spawning,
   so slow assignment can't expire it. Record the time between renewals.
3. Run worker commands below normal priority, and `change_core` test runs with
   four test processes; say so in its instructions.
4. The phone sends its cursor at most every five seconds and on lock changes
   (latest wins).
5. Log the statement and duration of any write that waits over five seconds, so
   a lock's holder can be named.
6. A worker death records an incident with the supervisor's error, and two
   deaths of one task within ten minutes count as Jarvis's fault: the healer
   investigates instead of a blind retry.
7. Interrupted runs: one automatic retry after the pool is healthy for 30 s; if
   that fails too, the owner is told in one line, with the cause.

### 3. Request to build in one go (C)

1. A `read_file` tool for Jarvis: text files under the owner's folders, with
   the worker deny list; returns the start and outline, and passes the path to
   the builder. A pasted path is something to read, never a reason to ask for
   an upload.
2. When the request already says to build and names its specification, the
   build starts at once; a brief opens only when an answer would change the
   build. `continue_task` on a briefing task edits the brief.
3. "Started", "briefed" and "installed" come from the tool result's state.
4. Speech that isn't addressed to Jarvis: first measure how often it happens
   with the existing observer records, then decide. No guess here.

### 4. The app platform (E)

1. `data.query` gets ranges (`gte`, `gt`, `lte`, `lt`) and a cursor for paging;
   at most 200 rows per page stays. The SDK adds `data.all(collection, options)`
   that pages. Functions get the same. Builder instructions and plan 13 follow.
2. A package may carry `seed` steps: files the builder copied from the owner's
   folders and a function to run once after install, with its result in the
   build report. Runs once per app, never on an update, and only into empty
   collections.
3. After installing, the builder runs the app for real: each read-only function
   on real input and the main flow on a copy of the app's data, and fixes what
   fails before reporting.

### 5. Builds checked against their document (D, E)

1. For a build from a document, the builder first writes a numbered requirement
   list into the workspace, and the report gives each as done, partly or not
   done with its evidence. "Couldn't" needs the attempt that failed.
2. A fresh reviewer pass (a subagent without the builder's context) compares the
   installed app with the document and the screenshots; the builder fixes its
   findings once. `app_check` requires that the screenshots were opened.
3. Builds from a document use the large tier (workstream 8); small builds stay
   on the normal one.

### 7. Plan first, then build (owner's request, 2026-11-24)

1. **A planning workflow, `plan_app@1`.** For a complicated app Jarvis first makes
   the planning document with the owner: it researches, reads the owner's files,
   asks only what changes the design, and publishes a text page with numbered
   requirements, data sources, screens, open questions and what the platform
   can't do. The owner changes it by voice or on the page, like any page.
2. **The document is the build's input.** "Build it" starts `build_app` from that
   page's current revision; its numbered requirements are the list of 5.1, and
   the page shows each one's status and evidence. A later change updates the
   document first, so it stays the description of the app.
3. A small app skips this. Jarvis decides by size, says so in one line, and the
   owner can ask for a plan either way.

### 8. The model follows the work (owner's request, 2026-11-24)

1. Tiers in one table, used by every dispatch: **large** (planning, builds from a
   document, core changes, reviews): Opus 5.5 at medium, high for core changes
   and repairs; **normal** (other builds and tasks): Sonnet 5.5 at medium;
   **small** (lookups, simple edits): Haiku 5.5. Haiku 5.5 and Codex's
   equivalents join the execution allowlist. The small tier doesn't get
   workflows until it has passed a pilot.
2. Jarvis picks the tier when it starts a task (a parameter on its task and build
   tools) and may raise a failed run one tier, not more. Other models can't be
   named from a conversation.
3. The owner can say "use Opus for this", or change a tier's model and effort by
   voice or in Settings; the change is stored and shown there. The allowlist
   stays the limit on what can be chosen.
4. The task page shows model, effort and usage, so the choice can be judged.
   Opus uses the subscription faster: when the quota window is nearly spent, a
   large task waits or asks instead of silently dropping a tier.

### 6. Repair the food tracker, through Jarvis

After workstreams 4 and 5, one `build_app` change given only the outcome wanted:
complete backup, g and ml basis, NEVO included, Virtuagym data loaded, checked
against the guide. This is also the acceptance test below. Until then the
current version works for daily logging; import the diary after the ml fix.

## Stages

| Stage | What | Size | Phone update |
|---|---|---|---|
| 1 | 1.1-1.4: calls stay up | small-medium | no |
| 2 | 2.1, 2.2, 2.5, 2.6: workers survive, causes recorded | medium | no |
| 3 | 2.3, 2.4, 2.7, 1.5: load, retries, phone | medium | yes |
| 4 | 3.1-3.3: request to build | medium | no |
| 5 | 4.1-4.3: ranges and paging, seeding, real runs | medium-large | no |
| 6 | 5.1-5.3: requirement list and review | small-medium | no |
| 7 | 8: model tiers | medium | no |
| 8 | 7: planning workflow | medium-large | no |
| 9 | 6 and acceptance | - | no |

Stages 1 and 2 come first: without them any large build by voice can fail again.
Deploy once per stage, with no call or build running.

## Built (2026-11-24, stages 1 and 2)

- **Calls.** `append_limit.py` keeps every append under an estimated 450 tokens;
  the notes a running call gets are a ranked brief of at most 400. A refused
  update of Jarvis's own is dropped and recorded (`live_update_rejected`), and
  the call stays open; other errors still end it. Lost-response incidents no
  longer carry request ids, and a refused request is classified `code` at once.
  A closed call stores who closed it (`closed_by`, `client_requested`).
- **Workers.** The lease is renewed in its own loop; a failed step retries with
  back-off and stops no worker; only a newer generation or a shutdown does. Lease
  and claim times count from holding the write lock. A locked database no longer
  fails a task at its start or at a renewal, nor kills a standby. A busy worker whose process
  runs is late, not stale, for up to five minutes. A death records `worker_died` with its
  cause; a second death of the same task goes to the healer.
- **Evidence.** `db/session.py` logs any statement over five seconds and any
  write transaction that held the lock over five seconds, with its statement.
- **Tests** can't reach the owner's database through a child process any more.

Checked: `test_reliable_calls_and_workers.py`. Holding the write lock past the
lease on the old code gives the build's own error ("Supervisor assignment
authority is stale") and ends the pool; on the new code the workers live.

**The cause: the disk.** A full test run beside the live Jarvis stalls its
database. While the suite ran for this change (00:44 and 00:47 local, 24
November), the old release lost its pool twice more with the same two errors,
with no task and no phone traffic. On the new release the same run lost no worker
(generation unchanged), although single writes waited up to 32 s and the lease
was renewed up to 30 s late. CPU was about 30 %; the disk was over 80 % busy in
34 of 49 samples. A first simulation on a separate small database stalled
neither release, so it didn't represent this. Likely mechanism: every test
database and the live one commit with `synchronous=FULL`, so they queue for the
same disk flushes. 2.3 therefore becomes: test databases commit without
flushing, and Jarvis's own background writers are fewer and shorter; lower CPU
priority would not help. 2.4 removes the largest of those writers.

A write of a running task (an event, a result) that waits over 30 s can still
fail that task, and other background loops still report locked-database errors
during such a stall.

Why nobody was told: a worker's death is the event `task.recovery.needed`, which
is not one that notifies (2.7, stage 3).

Not checked live: a voice call with many pending updates.

## Built (2026-11-24, stage 3)

- **Disk.** Test databases commit without flushing (`sqlite_synchronous`, FULL
  everywhere else). A full suite beside the live Jarvis, still on the old release: no statement
  over 5 s in three runs (before: up to 32 s), and 2:20 instead of 4:21. This
  confirms the flushes as the cause.
- **Idle writes** went from at least 17 a second to 3: three notifications the
  background held back were rewritten five times a second for good; health marks
  every 5 s (stale after 30); no write lock for empty assignment, intake and outbox
  rounds; idle workers report every 5 s.
- **A worker that dies.** The background retries once. The second death had been
  dropped because its failure text equals the first, so it counted as handled.
  Now it is settled: one notification with the plain cause, and no further
  automatic step. The 30-second wait before the retry was not built: workers
  no longer die of a short stall.
- **Phone.** `CursorReports` sends at most one update per five seconds, at once
  after a quiet spell. A failed call returns to "Hey Jarvis" after four seconds
  when that was on; it never starts another call.
- `latest_native_binding` orders by run: two runs within one second could swap.

Checked: `test_background_writes.py`, the suite twice, the Android unit tests, and
`verify-audio-controls.py` on the emulator (real WebRTC audio): all checks passed,
the failed call among them. Not checked: the real phone.

## Built (2026-11-24, stage 4)

- **Reading a path.** `read_file` (`services/jarvis/file_reader.py`): the first
  4,000 characters and the headings of a text file, or a folder's names, inside
  the owner's home folder. Never program folders (AppData, dot folders), the
  worker deny list, network shares, or a link that leads out.
- **Building from a document.** `build_app` takes `specification`: the file must
  exist and not be denied, its path goes into the task's goal, and the build
  starts at once. A brief opens only with `ask_first`. Without a document a
  build still opens a brief.
- **Adding to a brief.** `continue_task` on a briefing task adds a line to the
  brief, from Jarvis and from the task page; a repeated delivery adds nothing.
- **How far a build is.** `build_app`, `fix_app`, `update_brief`, `continue_task`
  (while briefing) and `get_task` return `state`: briefed, started, installed
  (only while the app is installed), or how it ended.

Checked: `test_request_to_build.py`, the suite, and a live pilot of four isolated
typed turns (nothing created): the pasted guide path went straight to
`build_app` with the document; a question about it was answered from the file;
an SSH file was refused; a vague request opened a brief. Not checked: the same
by voice.

**Speech not meant for Jarvis, measured** (all voice calls in the current
database, 3 to 23 November, transcripts read by hand):

- 36 calls, 28 with any speech. In 5 of the 28 (18%) Jarvis took in other speech:
  two on 23 November (video), one on each of 3, 6 and 7 November (conversation).
- 552 of 1,714 stored words (32%) were not meant for Jarvis. Nearly all are
  from the two calls with a video playing.
- All five were among the 31 calls opened by the wake word. Four held nothing for Jarvis at
  all, so the wake word itself was most likely false; in the fifth, the video
  played before the owner asked.
- No overheard speech started, changed or cancelled anything. Jarvis answered
  aloud in three of them, including reading out earlier results.

The observer records alone can't show this: they judge what Jarvis told the
owner, not whom speech was meant for. Words without context are ambiguous, so
these are estimates from a small sample. False wakes look like the larger cause,
and a filter on transcripts would come after they already opened a call. Nothing
was built; the owner decides.

## Built (2026-11-24, stage 5)

- **Ranges and paging.** `where` takes `gt`, `gte`, `lt`, `lte` on text or
  numbers (only values of the bound's own type match). `data.page` continues by
  a cursor with the key as tie-break, `data.all` collects every page, in the UI
  and in functions; Jarvis's `query_app_data` has both. A page stays at most 200.
  `app_platform/selection.py` holds the rules; the UI check and function tests
  order and page the same, so a test can't pass on an order the app never gets.
- **Many records at once.** `data.put_many` in functions: one transaction per 500,
  all or none. A commit per record would be thousands of disk flushes for one import.
- **Seeds** (`app_platform/seeding.py`): as planned, with one difference. A seed
  runs once per *name* and only into empty collections, also when an update
  brings it; "never on an update" would have kept the installed food tracker
  from ever getting its data. A failed seed runs again on the next install.
- **Trying it for real.** The plan had the builder run the app after installing,
  but publishing ends its task. `app_try` (`app_platform/check/live.py`) therefore runs it
  *before* installing: real network, secrets and account, on a thrown-away copy
  of the app's data, with the UI in a browser. Publishing is refused until this
  exact package was tried and every changed function (without an external
  effect) ran; what failed in its last try is written in the report.

Checked: `test_app_data_and_try.py` (2,310 records in six orders, each returned
once), the suite, and the installed food tracker tried on a copy of its data with two
real Open Food Facts lookups (one found, one not). Not checked: a whole build by
a worker with these tools; that is stage 9.

## Built (2026-11-25, stage 6)

A loop instead of the single pass of 5.2, at most **two** reviews (owner, 2026-11-25),
before installing rather than after, since publishing ends the build.

- **Which builds.** Those whose request names a specification; the run's own
  request decides, so a later small change of the same task isn't held to it.
- **Requirement list.** A requirements.json in the build's workspace: each with its
  place in the document, done, partly or not done, and evidence. The report gets
  the counts and every one that isn't done.
- **Reviewer.** `app_review` freezes the package, starts a `review_app@1` task and
  parks the build, as `app_change` does (`services/app_reviews.py`). It is its own
  worker with its own context; Jarvis starts it, not a subagent of the builder's. It reads
  the document, checks the list for what it left out, runs its own copy of the
  package with `app_try`, and publishes findings: must fix or minor. A minor
  finding doesn't block.
- **Second round.** A follow-up on the same review task with the builder's notes; it
  rechecks its findings and what the fixes touched. After it the build may
  publish, and what is open is in the report, also when the builder changed the app afterwards.
- **The gate** reads the review task's published results: an approved review of
  exactly this package (its version number aside), or two reviews. A review
  that can't run is written in the report and stops nothing.
- `app_try` returns its screenshot as an image, so it is looked at. This replaces
  "`app_check` requires that the screenshots were opened".
- Builds from a document and reviews use the large model since stage 7 (5.3).

Checked: `test_app_reviews.py` (both rounds, the limit, a review that can't run),
the suite, and two live reviews of the installed food tracker against its guide
on disposable databases, with a requirement list that claimed "done" for known
defects and left NEVO out (corrected with stage 7: not Sonnet but gpt-5.6-luna, medium, on the paid OpenAI API; about 720,000 tokens each, 90 % cached):

| Known defect | First | Second |
|---|---|---|
| Backup of 200 entries | found | found |
| No NEVO data in the app | missed | found |
| ml basis lost on import | missed | **missed** |

The first took 142 s and couldn't run the import: `app_try` had no way to give a
function a real file. So `app_try` takes `files`, and a review must give its own
verdict on every requirement, with a finding for each that isn't met (the second
then imported the real diary: 2,310 entries). The ml defect shows the limit: it was
called met from the schema, without comparing units with the source. A stronger model (stage 7)
may help; it's the check for stage 9. Not checked live: the whole loop in one build.

## Built (2026-11-25, stage 7)

- A task holds a tier, not a model. `backend/app/services/tasks/model_tiers.py` is
  the one table; the worker looks up model and effort when an attempt starts, for
  the harness it runs on. Defaults: large Opus 5.5 at medium (core changes at
  high), normal Sonnet 5.5 at medium, small Haiku 5.5 at low; on Codex
  gpt-5.6-sol, gpt-5.6-luna and gpt-5.6-luna.
- Without a tier the work decides: core changes, reviews and builds whose request
  names a document are large; the rest is normal. Small runs no workflows.
- Jarvis gives a tier with a task, build, brief or follow-up; models can't be named.
  Background handling may raise a failed run one tier, not more; the owner may
  choose any.
- `model_tiers` (voice) and Settings > Worker models change a tier; the change is
  stored and applies to whatever starts next, within the allowlist.
- The task page shows model, effort, tier and tokens.
- A large task whose subscription window is 90 % used waits when it resets within
  the hour, and otherwise asks: wait, or the normal model now. Only the owner's
  answer counts. Only quota is guarded: a Claude account that can't be used at all
  still moves on to the next harness, as before.

Checked: `test_model_tiers.py`, `test_task_execution_preferences.py` and the suite.
A review pilot and a small lookup meant for Opus and Haiku ran on gpt-5.6-sol and
gpt-5.6-luna over the paid API: a worker started outside the supervisor doesn't
get the subscription. The stage 6 pilots had done the same, with their label taken
from the request instead of the attempt. What a run really used is now recorded
with the attempt. On gpt-5.6-sol the review took 249 s and 1.86 million tokens (95 % cached),
found five must-fix defects (backup, NEVO, seeding, provenance, image credit), and still missed the ml basis.

Live after the deploy (supervised, subscription): one lookup per tier ran on Haiku 5.5,
Sonnet 5.5 and Opus 5.5; the test tasks were deleted. A run that ends through a tool
call often has no token count (about half of all runs, before this stage too), so the
task page then shows model and effort only. Not checked live: a review or build on
Opus, the quota wait and question, and choosing a tier by voice.

## Built (2026-11-25, stage 8)

- `plan_app@1` (large tier, web and files, builds nothing) researches, asks the
  owner only what changes the build, and publishes a text page in the Pages app
  with requirements numbered `R1`, `R2`, …; publishing is refused without them or
  with a number used twice. A follow-up on its task revises the page; a change by
  voice keeps the numbers.
- `build_app` takes `plan`: the page as it is at that moment is saved as a file and
  becomes the build's specification, so stage 6's list and reviews apply. The
  builder's list has to use every number.
- When the app is installed, each requirement's line shows its status and evidence,
  or what the last review left open. A requirement the owner changed during the build
  gets none. The page's `plan` field names its app; undo keeps it.
- A later change: `app_checkout` gives the builder the plan as a file, which it changes
  before the app; it is saved when the app installs, unless the owner changed the page
  meanwhile (the report says so). `build_app` with the plan again rebuilds that app.
  This does not force a review of the whole plan on a small change.
- A failing plan page never stops an install. The status is written at the install, not
  while the build runs.
- Jarvis plans a complicated app first and says so; a small one gets its brief.

Checked: `test_app_plans.py`, the suite, and five typed requests through the voice
router (complicated app, small app, plan first, build the plan, change an app): all routed as meant.

Live (subscription, Opus 5.5): a throwaway app with ten requirements and a web
service was planned (49 s, 126,000 tokens), built, reviewed and installed from the
plan page (7 min 45 s; builder 1.5 million tokens in its last part, reviewer 465,000,
no findings; the builder's part before the review has no count), and the
page showed all ten as done; everything was deleted afterwards. Started through the
task API, not by voice. It found a bug in Pages: a bare web address in a text page
made the renderer loop and the page stay blank; fixed in Pages 5 with a test.
Not checked live: a review with findings that the builder fixes, a planner's
question, a plan changed by voice, and a later change updating its plan.

## Stage 9 (2026-11-26): the food tracker, through Jarvis

Claude Code played the owner over typed turns (the same router as voice), answered
as the owner and fixed only Jarvis. What it took, and what was fixed on the way:

1. The router chose fix_app with the guide's path in its own words: no document, no
   review. Now a repair that names a document is a build from it, and a document named
   only in the request's words counts too.
2. Asked to start again from the guide, it restarted the old task unchanged and said it
   used the guide. A restart now says it reruns the same request.
3. "Build the food tracker from my guide" became a new app. A build for "my/the <app>"
   now changes the installed one.
4. The Claude 5-hour limit (shared with the supervising session) ran out 18 minutes in
   and the build failed. A run that hits the limit now waits for the reset and continues
   in the same thread.

Then the build ran on its own: version 2 in about 30 minutes after the reset (Opus,
6.4 million tokens before the limit), checked by the reviewer against the whole guide:
approved, four minor findings, 45 of 46 requirements done (the optional USDA fallback
left out). On the owner's word one follow-up fixed the four (version 3, 8 minutes). Data
checked read-only: 2,310 entries, 375 in ml including all 253 milk entries, 608 foods,
NEVO 2025/9.0 with 2,328 foods. Acceptance 4 is met. Not checked: voice, the camera.

## Testing

- **Pilots** run in the supervised live system or with API keys blocked: an
  unsupervised worker silently takes the paid route.
- **Offline:** 50 pending tasks with long results stay under the cap; the exact
  rejected-append error leaves the session ready while a transport error closes
  it; five errors with different ids make one `code` incident; a lease that
  expires mid-loop and a locked database leave a running worker alive, and a
  newer generation still stops it; two deaths escalate; paging returns all of
  2,310 records in order; seeding runs once; `continue_task` edits a brief.
- **Load:** on a test instance, a worker runs for ten minutes beside the full
  suite and a simulated phone stream, with no worker lost. This also tells
  whether the load explanation (B3) is right: first run it on the current
  release and see it fail. If it doesn't, 2.5 has to name the lock before 2.3
  counts as a fix.
- **Phone:** unit tests for the cursor rate and rearming; emulator for both.
- **Live pilots** (provider discipline in `AGENTS.md`): one voice call during a
  small build; one document build.
- **Only the owner can test:** real voice calls on the phone, and scanning real
  products.

## Acceptance

1. A call of ten minutes during a build with twenty or more pending updates
   stays up, and Jarvis answers "Hey Jarvis" after it ends.
2. The owner pastes a path and says "build this". The build starts with no
   further prompt while a core change runs its full suite, and finishes without
   a worker lost.
3. A worker killed on purpose: one retry, then a one-line message naming the
   cause, and an incident the healer takes up.
4. The food tracker repair (workstream 6) passes an independent check of every
   requirement in the guide, with a backup holding all entries.

## Not in this plan

Apps without a connection to the PC; deleting mail; narrowing worker writes.
The full Codex run of plan 19 stays open.

## Owner decisions (2026-11-24)

1. Stages 1 and 2 first, the rest after.
2. A build starts at once when the request names its specification.
3. The unfinished web-page reader (task 66dcde5c) is set aside as a later change.
4. Builds from a document may use more of the subscription.
5. Jarvis may download NEVO, asking only if terms need accepting.
6. Added: planning documents made through Jarvis and then built from
   (workstream 7, "in the future"); complicated builds on Opus 5.5 at medium or
   high, smaller tasks on Sonnet or Haiku 5.5, settable by Jarvis (workstream 8).
