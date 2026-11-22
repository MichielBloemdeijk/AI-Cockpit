# Worker access: closer to what Claude Code can do

Status: stages 1-6 **built** 2026-11-16 (see "Built"); the acceptance (stage 7)
**passed** on 2026-11-22 after app repairs Jarvis made itself, with six open
findings (see "Acceptance, second round"). Owner answers folded in 2026-11-16 (see "Owner decisions" at the end). Follows [17 Self-debugging](17-self-debugging.md) and the
[vision](../VISION.md): Jarvis should do "anything non-physical that a human
personal assistant can do", and "security is secondary for a personal project"
reached only over the owner's Tailscale network.

## Goal

A Jarvis worker can do the computer work a Claude Code agent does for the
owner: search and edit code with real tools, read the owner's files, use the
network, use the owner's accounts through Jarvis's apps, and use websites.
The restrictions that stay are the ones that protect something real at little
cost (see "What stays"). The orchestrator itself still never touches the
computer: it starts workers.

## Where it stands today

How a worker is configured: `worker_tool_policy.py` resolves the native groups
(`native.local`, `native.research`, `native.subagents`, `native.skills`; all
four are defaults today) per run. `TASK_COMMAND_MODE=trusted` in `.env`
(plan 09: native Windows confinement failed on tempfile ACLs, so native mode
stays gated). `TASK_PROJECT_ROOTS` is only this repository.

| Need | Today | Gap |
|---|---|---|
| Search, read and edit code | In trusted mode **both** harnesses use the `project_*` broker: `project_read` (one bounded file), `project_list`, `project_write` (whole file, journaled), `project_command` (argv). Claude gets no `Read`/`Edit`/`Glob`/`Grep`/`Bash` at all (`claude.py`, `builtin_tools`); Codex's own shell runs with `Sandbox.read_only` (`codex.py`, `local_enabled` is false in trusted mode) | No search, no partial edits, one file per call; slow and shallow work (the plan 17 acceptance needed three runs). The narrow file tools protect little: `project_command` already runs as the owner's Windows user |
| Read the owner's files | Only the task workspace and leased targets under `TASK_PROJECT_ROOTS` | Documents, Downloads and other repositories are out of reach, except through a command |
| Network from commands | Trusted commands already inherit the network (`execute_trusted`). `command_network: false` only affects a sandboxed shell (Codex, or native mode) | The setting reads as "commands have no network" but isn't, and Codex's own shell has none |
| The owner's accounts | Apps hold the owner's secrets and Google sign-in; Jarvis calls them with `call_app_function`, ask-first for external effects (`effects.jarvis_call`). Workers have only `debug_app_call` (change_core/build_app, read-only functions, for debugging) | A task can't read the inbox or the calendar, or send a mail after asking |
| Websites | `WebSearch`/`WebFetch` (Claude), live web search (Codex): read-only, no JavaScript, no sign-in, no forms | Booking, ordering, forms, sites without an API |

## Workstreams

### 1. Real file, search and shell tools for workers

**Claude.** In trusted mode with `native.local` selected, the worker gets
Claude Code's own tools: `Read`, `Glob`, `Grep`, `Edit`, `Write`,
`NotebookEdit`, `Bash` and `PowerShell`, with `cwd` the task workspace. They
are listed in `allowed_tools` with path rules, and `permission_mode="dontAsk"`
keeps refusing everything that matches no rule:

- `Read`, `Glob`, `Grep`: every drive, minus the deny list of workstream 2.
- `Edit`, `Write`, `NotebookEdit`: everywhere, minus the deny list and the
  system folders (`C:\Windows`, `Program Files`, `ProgramData`), as deny
  rules (owner decision 2). Where to write is a hint, not a fence: see
  workstream 2.
- `Bash`, `PowerShell`: unrestricted, as `project_command` is today in trusted
  mode. Commands get the same environment scrubbing as `execute_trusted`
  (no `CLAUDE*`/`ANTHROPIC*`, `CODEX_HOME`, `OPENAI_API_KEY`, `AI_COCKPIT_HOME`)
  and stay in the worker's Job Object.

**Codex** (owner decision 5: the same as Claude). In trusted mode with
`native.local`, its own shell and `apply_patch` run with full access
(`Sandbox.full_access`, approval `deny_all`). That is what trusted mode
already means for commands. Codex has no path rules, so the deny list and
system folders reach it through its instructions and the audit below.

**What the broker did that must not be lost.**

- *Activity and change counts.* The harness translators already turn native
  tool calls into activity items (`native_item`). Edits get their `+/−` counts
  from the tool's input (`Edit` old/new strings, `apply_patch` hunks), as
  `line_changes` computes them for `project_write` today.
- *Leases and stale-run fencing.* Leases are still taken at dispatch and checked
  when the run starts; a stale run's process tree is still killed by its Job
  Object. A lease now means "this task works here; two tasks don't edit one
  repository at once", not "the only place it may write".
- *Write audit.* After each run, `git status` in every configured project root
  that the run did not lease. A change there (another task's repository, the
  owner's checkout) becomes a `worker_wrote_outside` incident (plan 17) with
  the files, and the result says so. It is not undone automatically. Writes
  elsewhere are allowed and listed in the result from the activity items.
- *Durable operation records.* `project_write` and `project_command` journaled
  an `operation_key` so an interrupted run never replays a command. Native
  tools have no such key. A resumed run re-reads the files instead of
  trusting a journal, and the change_core/build_app instructions already tell
  it to run the checks again. Uncertain commands were never replayed anyway.

The `project_*` broker is removed: nothing used it any more once trusted mode
had native tools, and the gated native mode never exposed it. Workflow
instructions name the native tools.

### 2. Reading and writing beyond this repository

**Reads** (owner decision 1): every drive, except a deny list kept in code
(`backend/app/services/tasks/worker_access.py`) and extendable in `.env` (`TASK_DENY_PATHS`):

- `**/.env`, `**/.env.*` (except `.env.example`), `**/*.pem`, `**/*.key`, `**/id_*`;
- `~/.ssh`, `~/.aws`, `~/.azure`, `~/.config/gcloud`, `~/.docker/config.json`,
  `~/.git-credentials`, `~/.npmrc`, `~/.pypirc`;
- browser profiles (`AppData/Local/Google/Chrome/User Data`, Edge, Firefox
  `Profiles`) and password-manager folders;
- `~/.claude`, `~/.codex` and Jarvis's own worker profiles;
- Cockpit's secret stores: the `app_secrets` and `platform_secrets` tables live
  in `apps.db`, so `backend/data/*.db` and every release's data folder are
  denied to workers. The debug tools already read those databases safely.

The deny list is checked in Claude's pre-tool hook for `Read`, `Glob`, `Grep`,
`Edit`, `Write` and `NotebookEdit`, is a line in every worker's instructions,
and guards the browser's uploads.
A shell can still reach a denied file. That is the accepted residual risk of
trusted mode, and it is documented, not hidden.

**Writes** (owner decision 2): allowed everywhere except the deny list and
the system folders. Where a task *should* write is a hint, not a fence:

- The brief names the places the work belongs ("tidy my Downloads" names
  Downloads; a core change names `./core`), and Jarvis passes them to the
  worker as "write here". New files that belong nowhere in particular go to
  the task workspace.
- A worker that needs to write somewhere its brief didn't name just does it,
  if it fits the request, and says so in its result. It asks only when the
  write would be a significant subjective decision for the owner (deleting or
  reorganizing much of someone's data, changing another project), through
  `task_question` like any other decision.
- The activity view lists every file the run edited, with its path. The
  write audit flags writes into another task's or the owner's checkout.

The owner offered a second option: workers ask, and the orchestrator grants
minor requests itself. Plain hints were chosen because they are simpler (no
grant round trip, no extra orchestrator decision), and the activity view's
list of edited files gives the same visibility.

### 3. Network: make the switch truthful

- `command_network` defaults to **true** and applies to every shell a worker
  has: Codex's sandboxed shell (`networkAccess`) and native mode. Trusted
  commands keep the network they already have.
- Settings → Worker tools says what the switch does in trusted mode ("Commands
  in trusted mode always have network; this switch only limits a sandboxed
  shell"). Turning research off is the separate "Web research" group.

### 4. Apps as worker tools

A new capability `apps.use@1` with two task MCP tools:

- `app_list`: installed apps, their functions, which change something outside
  Cockpit, and their permission mode.
- `app_call(app, function, input)`: runs the function as `call_app_function`
  does, with trigger `worker` and the task id (recorded in
  `app_function_runs`, no app error recorded for a worker's bad input, as
  `debug_app_call` does today).
  - A read function runs.
  - An external function in mode **allow** runs.
  - Mode **ask_first**: the call becomes a blocking permission question (the
    one connector actions already use) for that exact app, function and
    input. Only the owner answers it: "Approve" or "Deny", on the task page or
    from the notification's buttons. After "Approve" the call runs once per
    operation key (a `app.call@1` operation; a lost response stays uncertain
    and is never replayed); a different input asks again.
  - Mode **disabled**: refused with the reason.
  - A test instance never runs an external function, as today.
- A setup error (an account not connected) comes back as `needs_you` with the
  fix, as Jarvis's own app tools do, and is not a task failure.

Every agent task has `app_list` and `app_call`; a workflow gets them through
`apps.use@1` when its definition names it (none does yet). `debug_app_call`
stays as the debugging tool.

The owner's Claude.ai connectors (Gmail, Drive and so on) are not wired into
workers: Jarvis's apps are the connector layer the vision asks for. A missing
account becomes an app that Jarvis builds.

### 5. A browser for workers

A new native group `native.browser`, a default for agent tasks, using the
official Playwright MCP server (`@playwright/mcp`, pinned) as a second MCP
server next to the task server, in both harnesses. Simple first: no custom
browser layer.

- **Profile** (owner decision 3). Jarvis's own browser profile in
  `.cockpit/jarvis/browser-profile`, never the owner's Chrome. Signed-in sites
  are those the owner signs into there, through `jarvis.ps1 Browser`, which
  opens that profile visibly on the PC. A worker that hits a sign-in asks the
  owner to sign in there and waits.
- **Headless** by default; a task may ask for a visible window when the owner
  is watching.
- **What a worker never does** (in its instructions, and refused by a small
  proxy in front of the Playwright tools wherever a rule can catch it):
  - type a password, card, bank or government number;
  - complete a purchase, payment or transfer;
  - solve a CAPTCHA;
  - accept terms for a new account.
  These become a `task_question` that hands the step to the owner.
- **Ask first** for any submit that changes something outside (send, book,
  order, post, delete): the proxy turns a click on a submit control or a form
  submit into a blocking `task_question` with a screenshot and the options
  "Do it", "Always for this site" and "Don't" (owner decision 4).
  - "Always for this site" stores the site (scheme and host) in a
    `browser_sites` table, and later submits there run without asking.
  - Settings → App access lists the allowed sites, with a remove button.
  - Passwords, payments, CAPTCHAs and new-account terms are never covered by
    "always".
- **Downloads** go to the task workspace. Uploads from anywhere outside the
  deny list.
- **Cost.** Snapshots are accessibility trees, not screenshots, by default;
  screenshots on request.

## What stays

| Restriction | Why |
|---|---|
| The orchestrator never touches the computer itself | Fast voice turns and a small core; it starts a worker for anything |
| Ask first for effects outside Cockpit (mail, events, purchases, posts) | A discreet professional checks before acting on the owner's behalf; the owner sets the mode per function |
| No passwords, payment details or CAPTCHAs typed by a worker | Irreversible and the owner's alone; a question hands it over |
| Model keys stripped from command environments, Job Object containment | Cheap; it stops key leaks and runaway processes, not useful work |
| Test instance fence, health gate, rollback | They are what make deploying without asking safe |
| No approval prompts mid-task; decisions through `task_question` | Keeps the owner out of the loop unless a decision is theirs |
| Credential stores denied to file tools | Keeps the most damaging leak (keys through a web request) out of the easy path |

## Risks accepted

- **Damage.** A confused worker can delete or overwrite files anywhere outside
  the deny list and system folders. That is true today through
  `project_command`, and the file tools now allow it too (owner decision 2).
  Git, the release rollback, the write audit, the written-folders list and
  backups limit it.
- **Leaks.** Wider reads plus network plus web pages that may carry injected
  instructions make leaking a read file possible. The deny list and the
  ask-first rules cover the costly cases; the rest is accepted for a personal
  setup.
- **No confinement claim.** Trusted mode stays "an operational fallback, not
  native filesystem confinement" (plan 09). The path rules guide and audit;
  they don't sandbox the shell.

## Stages

| # | Stage | Done when |
|---|---|---|
| 1 | Native tools (1) | a Claude and a Codex worker search, edit and test a change in `./core` with native tools. Activity shows the edits with `+/−` counts. A write into the owner's checkout is reported by the audit for both harnesses. A run interrupted by a deploy resumes without replaying a command |
| 2 | Reads and writes (2) | a worker reads a file on D: and in Documents and lists Downloads. A denied file (`.env`, `~/.ssh`) is refused by `Read`, `Grep`, `Edit` and `project_read`, and a write to `C:\Windows` by `Write`. A brief naming Downloads passes it as the write hint; the result lists the folders written |
| 3 | Network switch (3) | `command_network` defaults to on. Codex's shell can `pip download` with it on and can't with it off. Settings explains trusted mode |
| 4 | Apps for workers (4) | a worker reads the inbox through `app_call`. An ask-first `send_email` becomes a question answered from a notification, then runs once. A different input after "Do it" asks again. A test instance refuses it |
| 5 | Browser (5) | a worker fills a public form up to its submit and asks first; after "Do it" it submits. After "Always for this site" a second submit there runs without a question, and removing the site in Settings brings the question back. A password field is refused and handed to the owner. Both harnesses |
| 6 | Instructions and docs | `change_core/1` and `build_app/1` name the native tools first. `ARCHITECTURE.md`, plan 09 and plan 14 describe the new boundary. Allowlist digests updated |
| 7 | Acceptance | below |

Stages 1–3 can ship together. Stage 4 needs nothing from 1–3. Stage 5 comes
last because it is the largest, and it reuses stage 4's ask-first question.

## Testing

- **Offline, no paid calls:**
  - the path rules built from leases and the deny list;
  - `project_read` deny checks;
  - the write audit against a fixture repository;
  - `command_network` reaching the Codex sandbox policy;
  - `app_call` modes against an installed fixture app (read, allow,
    ask_first with the confirmation bound to the input, disabled, a test
    instance, a setup error);
  - the browser proxy's classification of submits and password fields
    against static HTML fixtures.
- **Harness checks with scripted adapters:** Claude's `allowed_tools` and deny
  rules as the SDK receives them; Codex's sandbox and feature overrides
  (`native_overrides`).
- **Small live pilots, one per stage**, per the provider test discipline in
  `AGENTS.md`: one Claude and one Codex run each for stages 1 and 5, one run
  for stage 4.
- **Not autonomously testable:** sign-ins in the Jarvis browser profile (the
  owner signs in), real purchases (never done), and a physical phone
  answering the ask-first question (the emulator stands in).

## Acceptance

Three real tasks through Jarvis, typed by the owner's words, with the worker
choosing its own tools:

1. **Code:** "Make the task list show how long each task took." A Claude
   worker searches the code, edits the frontend and the API with native tools,
   runs the tests, deploys and merges, with no `project_*` call. The same
   request on Codex.
2. **Owner's files and accounts:** "Find the invoice from my last
   Nintendo purchase in my mail, save the amount to a note in Documents, and
   mail me a one-line summary." The worker reads the inbox through
   `app_call`, writes the note in Documents (the brief's hint), and asks first
   before sending.
3. **Website:** "Find the opening hours of the nearest public library and put
   a reminder in my calendar for Saturday morning." The worker uses the
   browser, then asks first before creating the event.

Judged by whether each finishes without the owner stepping in except to
answer the ask-first questions, and by the write audit and incidents staying
clean.

## Built (2026-11-16)

- **Native tools (1).** Trusted mode gives Claude `Read`, `Glob`, `Grep`, `Edit`,
  `Write`, `NotebookEdit`, `Bash` and `PowerShell` (`claude.py`, `LOCAL_TOOLS`),
  with the path check in the pre-tool hook and `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`,
  a blank `AI_COCKPIT_HOME` and the scratch folder as `TEMP` for its commands.
  Codex runs with `Sandbox.full_access` and its shell on, `AI_COCKPIT_HOME`
  excluded from its commands. The `project_*` broker and its tests are removed;
  the live harness tests now ask for native tools. The activity view reads
  Claude's tools (edits with `+/−` from the `Edit` arguments, commands, reads,
  searches) and the browser and app tools.
- **Write audit (1).** `tasks/write_audit.py` snapshots `git status` of the
  configured project roots a run didn't lease and, after the run, records a
  `worker_wrote_outside` incident (classified `owned`, so the healer starts
  nothing) and a `task.writes.outside` event the activity view shows.
- **Access policy (2).** `tasks/worker_access.py`: the deny list, the system
  folders for writes, `TASK_DENY_PATHS`, and the instructions text.
- **Network (3).** `command_network` defaults to on; Settings explains trusted
  mode.
- **Apps (4).** `app_list`/`app_call` in the task MCP server, `api/worker_apps.py`
  in the backend, permission questions for ask-first functions, notification
  buttons "Approve"/"Deny" for any permission question.
- **Browser (5).** `native.browser` (a default group) starts
  `app/jarvis_tasks/browser_mcp.py`, which runs `@playwright/mcp@0.0.84` on Chrome
  with the profile `.cockpit/jarvis/browser-profile`, headless, and exposes 16
  of its tools (no `browser_evaluate` or `browser_run_code_unsafe`). Before a
  click, type, form fill or Enter it reads the page's accessibility snapshot:
  password, code and payment fields and buy/pay buttons are handed to the
  owner; a submit asks first with "Approve", "Deny" and "Always for this site"
  (`browser_sites` table, migration `20261116_0001`, listed under Settings →
  App access with Remove). On exit it ends the whole npx/Node/Chrome tree.
  `jarvis.ps1 Browser` opens the profile visibly for signing in. One worker
  browser at a time: Chrome holds a profile in one place.
- **Instructions (6).** The worker instructions describe the native tools,
  where to write, the deny list and the browser rules; `change_core/1` names
  the native tools (new digest in `TASK_WORKFLOW_ALLOWLIST`).

Checked offline: `test_worker_access.py`, `test_worker_apps.py`,
`test_worker_browser.py` and the updated harness, task MCP and activity tests;
the browser proxy end to end against real Playwright and Chrome (open a page,
read it, refuse `browser_evaluate`, follow a link, clean exit).

Live on the running Jarvis (release 52bbc6d, Claude, 2026-11-16):

- *Native tools:* "find the incidents table, write the answer to a file, try
  to read `.env`": Grep, Read and Write, no `project_*` call; the hook refused
  `.env` with its reason. A second run meant for Codex also ran on Claude:
  `gpt-5.6-luna` is Codex's default model, so it doesn't pin the harness and
  the `.env` order (Claude first) wins. Codex is covered offline only.
- *Apps:* "send a note with the Google check app": `app_list`, then the
  ask-first `send_note` became a permission question with the exact input,
  and the run waits. Approving is the owner's (task a5bc70d1).
- *Browser:* "fill in and submit the httpbin.org order form": navigate,
  snapshot, type, a radio click, then "Submit order" became a permission
  question; Chrome and Playwright exited with the run (task 6479c6c1).

Acceptance, first round (2026-11-16, release 52bbc6d). Codex was pinned with a
non-default Codex model allowed only in the dispatching process (the allowlist
is checked at admission); `gpt-6.1-sol` is refused for a ChatGPT account, so
`gpt-5.6-sol`.

- *1. Code, Codex (task 350211d8): passed.* `change_core@1` with deploy to the
  test instance and merge into `jarvis-acceptance/plan18-duration-codex2`
  (the acceptance overrides in `.cockpit/jarvis`). Codex's own shell searched, edited the frontend
  helper, screen and tests in `./core`, ran them, deployed, checked with a
  test turn and merged: five files, +45/−4, no `project_*` call. The Claude
  run of the same request is not done yet.
- *Finding: a background retry bypassed `change_core`.* The first Codex
  attempt failed on the refused model; the orchestrator's `delegate` started
  a plain agent task with the same goal (da76b99b). That task has no workflow,
  so it edited `frontend/components/screens/TasksScreen.tsx` in the owner's
  checkout directly, untested. The write audit raised `worker_wrote_outside`;
  the edit was reverted by hand. *Fixed:* `delegate` from a workflow task now
  dispatches the same workflow (its pinned version, or the current one if
  that is no longer enabled); before, it always started a plain agent task,
  which writes anywhere since this plan.
- *Audit false positive.* That revert happened during task 350211d8, so the
  audit blamed it too: the audit sees changes in a checkout, not who made them.
- *2. Mail (task 34cf574b): blocked on setup.* The worker used `app_list` and
  `app_call` (`mail-calendar.search_mail`) and stopped honestly: the Google
  account isn't connected (an `app_setup` incident open since 2026-11-15).
  Needs the owner to reconnect Google, then a rerun.
- *3. Website (task 06a52100): waiting for the owner.* The worker asked where
  the owner is before searching for the nearest library.

Acceptance, second round (2026-11-22, release 0ba2506, all on Claude; the
owner reconnected Google first and allowed answering the tasks' questions,
with the results deleted afterwards).

- *1. Code, Claude (task fee80e31): passed.* `change_core@1`, deployed to the
  test instance and merged into `jarvis-acceptance/plan18-duration-claude`
  (d641c92: `taskDuration` helper, its test and the task row, +25/−1). Grep,
  Read and Bash; it ran the typecheck itself; no `project_*` call. Item 1 now
  passes on both harnesses.
- *2. Mail: passed on the third run (task 9a2b1d93).* It searched in Dutch and
  English, read both receipts with `read_mail`, wrote the note in Documents and
  asked first before `send_email`. The runs before it:
  - 33e8de6e failed: `mail-calendar` returned only one-line snippets and had no
    way to read a whole mail; Gmail in the worker browser isn't signed in. A
    `build_app` change (41f5f16c, a few minutes) added `read_mail` (version 4).
  - c73a27cd failed: it searched in English only, missed the Dutch
    "Transactiebewijs" and told the owner there was no Nintendo receipt.
- *3. Website: passed on the second run (task 4491896d).* A web search, the
  ask-first `create_event`, the event created. The run before it (0823f8bf)
  failed: `create_event` read `/users/me/settings/timezone`, which the granted
  `calendar.events` scope doesn't allow (403), and the worker told the owner to
  reconnect Google. A `build_app` repair (74a073c4) fixed it (version 5).
- Clean: no incidents, no `task.writes.outside` events.

Findings, open (round two):

1. **A worker's failing `app_call` records no app error.** `api/worker_apps.py`
   runs functions with `trigger="worker"`, which `function_host.run_function`
   excludes from `record_error` so a repairing worker doesn't start a repair of
   itself (plan 17). Since plan 18 every task uses that path, so the 403 above
   started no repair: the healer never saw it. Record errors for worker calls
   except from a `build_app` task of that same app.
2. **A worker can't extend or repair an app it uses.** `fix_app` and
   `build_app` are tools of the orchestrator and the healer only. With a
   missing function (`read_mail`) or a broken one (`create_event`) the worker
   gave up and asked the owner; both fixes then took Jarvis minutes once
   started. Workers need a way to request an app change and continue when it
   is installed.
3. **Diagnosis and giving up.** "Reconnect Google" while the scope was granted,
   and "no receipt in your mail" after one English search. The instructions
   should say: before concluding something is absent, search by sender and in
   Dutch and English; before blaming the owner's setup, check `app_status`
   (granted scopes, recent errors) and treat an app's own bug as Jarvis's.
4. **Owner facts aren't kept.** Each library run asked where the owner lives
   (three times). Known owner facts such as the home town belong in the
   worker's context.
5. **The browser path isn't exercised by real tasks.** Both website runs used
   a web search, not the browser, and read different Saturday hours from the
   same listing ("none" and 10:00–14:00) without opening it. The browser is
   covered only by the httpbin pilot.
6. **Cleanup.** `mail-calendar` had no way to delete: a `build_app` change
   (79f6290d) added an ask-first `delete_event` (version 6), and a task
   (576242df) deleted the test event. Its Gmail scopes (`gmail.readonly`,
   `gmail.send`) can't delete mail, so the sent summary stays for the owner to
   delete; the note in Documents was removed by hand.

## Owner decisions (2026-11-16)

1. **Reads:** everything is fine: every drive. The deny list for credential
   stores stays; it keeps keys out of easy reach of a web request rather than
   limiting what a worker can see.
2. **Writes:** either writes everywhere with a hint where to write, or asking
   with the orchestrator granting minor requests. Chosen: writes everywhere
   (minus the deny list and system folders) with the brief's hint, because it
   is simpler. A worker asks only for a significant subjective decision.
3. **Browser sign-ins:** Jarvis's own browser profile.
4. **Browser submits:** ask first, with "Always for this site" as an answer.
5. **Codex:** the same as Claude: full-access shell and the write audit.
