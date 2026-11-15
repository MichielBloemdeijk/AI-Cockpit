# Worker access: closer to what Claude Code can do

Status: **plan**, written 2026-11-16, nothing built. Owner questions at the
end. Follows [17 Self-debugging](17-self-debugging.md) and the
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

- `Read`, `Glob`, `Grep`: the read roots of workstream 2, minus the deny list.
- `Edit`, `Write`, `NotebookEdit`: the task workspace and the leased writable
  targets only (the same set `authorized_roots` returns today), as
  `Edit(<root>/**)` rules.
- `Bash`, `PowerShell`: unrestricted, as `project_command` is today in trusted
  mode. Commands get the same environment scrubbing as `execute_trusted`
  (no `CLAUDE*`/`ANTHROPIC*`, `CODEX_HOME`, `OPENAI_API_KEY`, `AI_COCKPIT_HOME`)
  and stay in the worker's Job Object.

**Codex.** In trusted mode with `native.local`, its own shell and `apply_patch`
run with full access (`Sandbox.full_access`, approval `deny_all`). That
is what trusted mode already means for commands. Codex has no path rules, so
its write scope is the instructions plus the audit below.

**What the broker did that must not be lost.**

- *Activity and change counts.* The harness translators already turn native
  tool calls into activity items (`native_item`). Edits get their `+/−` counts
  from the tool's input (`Edit` old/new strings, `apply_patch` hunks), as
  `line_changes` computes them for `project_write` today.
- *Leases and stale-run fencing.* Leases are still taken at dispatch and checked
  when the run starts; a stale run's process tree is still killed by its Job
  Object. Path rules are built from the leased roots, so a run without a lease
  can't edit there.
- *Write audit.* After each run, `git status` in every configured project root
  that the run did not lease. A change there becomes a `worker_wrote_outside`
  incident (plan 17) with the files, and the result says so. It is not undone
  automatically.
- *Durable operation records.* `project_write` and `project_command` journaled
  an `operation_key` so an interrupted run never replays a command. Native
  tools have no such key. A resumed run re-reads the files instead of
  trusting a journal, and the change_core/build_app instructions already tell
  it to run the checks again. Uncertain commands were never replayed anyway.

The `project_*` tools stay for `TASK_COMMAND_MODE=native` (gated) and as a
fallback when a harness can't run its native tools. Workflow instructions name
the native tools first.

### 2. Reading beyond this repository

New setting `TASK_READ_ROOTS` (default: the owner's user folder), separate
from the writable `TASK_PROJECT_ROOTS`. Reads anywhere under a read root, except
a deny list kept in code (`worker_read_policy.py`) and extendable in `.env`:

- `**/.env`, `**/.env.*` (except `.env.example`), `**/*.pem`, `**/*.key`, `**/id_*`;
- `~/.ssh`, `~/.aws`, `~/.azure`, `~/.config/gcloud`, `~/.docker/config.json`,
  `~/.git-credentials`, `~/.npmrc`, `~/.pypirc`;
- browser profiles (`AppData/Local/Google/Chrome/User Data`, Edge, Firefox
  `Profiles`) and password-manager folders;
- `~/.claude`, `~/.codex` and Jarvis's own worker profiles;
- Cockpit's secret stores: the `app_secrets` and `platform_secrets` tables live
  in `apps.db`, so `backend/data/*.db` and every release's data folder are
  denied to workers. The debug tools already read those databases safely.

The deny list becomes `Read(...)`/`Grep(...)` deny rules for Claude and a
check in `project_read` and `project_list`. A shell can still read a denied
file. That is the accepted residual risk of trusted mode, and it is
documented, not hidden.

Writes don't widen: a task writes only the workspace and the folders leased
for it. The brief names the folders a task may change ("tidy my Downloads"
leases Downloads), and Jarvis leases them at dispatch. A worker that finds it
needs another folder asks with `task_question` (owner question 2).

### 3. Network: make the switch truthful

- `command_network` defaults to **true** and applies to every shell a worker
  has: Codex's sandboxed shell (`networkAccess`) and native mode. Trusted
  commands keep the network they already have.
- Settings → Worker tools says what the switch does in trusted mode ("Commands
  in trusted mode always have network; this switch limits sandboxed shells").
  Turning it off in trusted mode also removes `WebFetch` and research, so "no
  network" means no network the worker controls.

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
  - Mode **ask_first**: the call becomes a blocking `task_question` with the
    options "Do it" and "Don't", saying in one sentence what it will do (the
    same text Jarvis says today). The question reaches the owner like any task
    question: a notification with buttons, or by voice. "Do it" runs it once
    with that exact input (the confirmation token of `effects.jarvis_call`,
    bound to the input's digest).
  - Mode **disabled**: refused with the reason.
  - A test instance never runs an external function, as today.
- A setup error (an account not connected) comes back as `needs_you` with the
  fix, as Jarvis's own app tools do, and is not a task failure.

`apps.use@1` is a default capability for agent tasks and for the workflows
that need it. `debug_app_call` stays as the debugging tool.

The owner's Claude.ai connectors (Gmail, Drive and so on) are not wired into
workers: Jarvis's apps are the connector layer the vision asks for. A missing
account becomes an app that Jarvis builds.

### 5. A browser for workers

A new native group `native.browser`, a default for agent tasks, using the
official Playwright MCP server (`@playwright/mcp`, pinned) as a second MCP
server next to the task server, in both harnesses. Simple first: no custom
browser layer.

- **Profile.** A dedicated Jarvis browser profile in
  `.cockpit/jarvis/browser-profile`, never the owner's Chrome. Signed-in sites
  are those the owner signs into there (owner question 3), through
  `jarvis.ps1 Browser`, which opens that profile visibly on the PC.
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
  submit into a blocking `task_question` with a screenshot, unless the owner
  answered "always" for that site (owner question 4).
- **Downloads** go to the task workspace. Uploads only from the workspace and
  the read roots.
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

- **Damage.** A confused worker can delete or overwrite files anywhere a shell
  reaches. This is true today through `project_command`. Git, the release
  rollback, the write audit and backups limit it.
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
| 1 | Native tools (1) | a Claude and a Codex worker search, edit and test a change in `./core` with native tools. Activity shows the edits with `+/−` counts. An edit outside the leased roots is refused for Claude and reported by the audit for Codex. A run interrupted by a deploy resumes without replaying a command |
| 2 | Read roots (2) | a worker reads a file in Documents and lists Downloads. A denied file (`.env`, `~/.ssh`) is refused by `Read`, `Grep` and `project_read`. A brief that names a folder leases it, and a write outside it is refused |
| 3 | Network switch (3) | `command_network` defaults to on. Codex's shell can `pip download` with it on and can't with it off. Settings explains trusted mode |
| 4 | Apps for workers (4) | a worker reads the inbox through `app_call`. An ask-first `send_email` becomes a question answered from a notification, then runs once. A different input after "Do it" asks again. A test instance refuses it |
| 5 | Browser (5) | a worker fills a public form up to its submit and asks first; after "Do it" it submits. A password field is refused and handed to the owner. Both harnesses |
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
   `app_call`, writes the note in a leased Documents folder, and asks first
   before sending.
3. **Website:** "Find the opening hours of the nearest public library and put
   a reminder in my calendar for Saturday morning." The worker uses the
   browser, then asks first before creating the event.

Judged by whether each finishes without the owner stepping in except to
answer the ask-first questions, and by the write audit and incidents staying
clean.

## Owner questions

1. **Read roots.** The user folder minus the deny list (recommended), or every
   drive (C: and D:)?
2. **New write folders mid-task.** A worker asks with a question before writing
   a folder its brief didn't name (recommended), or Jarvis grants any folder
   under the user folder without asking?
3. **Browser sign-ins.** A Jarvis browser profile that you sign into once
   per site (recommended), or public sites only for now?
4. **Browser submits.** Always ask first (recommended at the start), or let
   you mark sites as "always allowed" from the question itself?
5. **Codex in trusted mode.** Full-access shell plus the write audit
   (recommended, the same as Claude), or keep Codex on the `project_*` broker?
