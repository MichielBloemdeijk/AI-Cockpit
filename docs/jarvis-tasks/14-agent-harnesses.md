# Agent harnesses

## Owners

- Code: `backend/app/services/agent_task_runtime.py`, `backend/app/services/harness/`, `backend/app/services/runtime_auth_routes.py`, `backend/app/services/orchestration/runtime.py`, `backend/app/jarvis_tasks/orchestration_host.py`
- Tests: `backend/tests/test_harness_contract.py`, `backend/tests/test_claude_harness_live.py`, `backend/tests/test_agent_task_runtime_live.py`

## The rule

Codex and Claude are interchangeable because Jarvis's behavior does not live in
either of them. `AgentTaskRuntime` and `OrchestrationRuntime` own the tool policy,
route selection, prompts, native bindings, fencing, event recording, revocation
and outcomes. An adapter in `services/harness/` only opens a session, runs a turn,
translates what happens into the events in `harness/types.py`, and stops on
request. An adapter never decides what a task means.

Stored native items keep one vocabulary whichever harness produced them, so
research proof, `task_history`, the timeline and the clients stay unchanged:
`agentMessage`, `reasoning`, `mcpToolCall`, `webSearch`, `collabAgentToolCall`,
`commandExecution` and `fileChange`.

## Choosing a harness

`TASK_HARNESS_ORDER` lists harnesses by preference, for example `claude,codex`.
At each execution boundary Jarvis tries every enabled subscription in that order
and then every authorized API key. A busy, unavailable or exhausted subscription
moves on to the next route. Selection never happens during a turn, and a failed
turn is never replayed to change route.

A task holds a tier (small, normal or large), not a model. The tier's model for
the harness that runs the attempt is chosen when the attempt starts
(`backend/app/services/tasks/model_tiers.py`, plan 21).

Sessions do not cross harnesses. A follow-up on the same harness and profile
resumes its native thread. Any other route starts a new thread from the portable
task context under the same task, with the replacement recorded in its binding.

## Claude specifics

| Jarvis need | Claude mechanism |
|---|---|
| Exact tools | `tools` for built-ins, a checked MCP inventory before the turn, a failed-closed check of the session's tool list, and a pre-tool hook that denies anything off the list |
| Start recorded before a subagent runs | The pre-tool hook awaits the durable write |
| Thread binding before the turn | Jarvis chooses the session ID itself |
| Crash outcome | The transcript is terminal only when it ended in assistant text; anything else is uncertain |
| Approved skills | A generated local plugin holds only the approved paths |
| Isolation from the owner's setup | `setting_sources=[]`, `strict_mcp_config`, its own `CLAUDE_CONFIG_DIR`, and every inherited `CLAUDE*`/`ANTHROPIC*` variable blanked |
| Long-lived login | `CLAUDE_OAUTH_TOKEN` reaches the CLI as `CLAUDE_CODE_OAUTH_TOKEN`, never through a stored credential file |
| Quota | Rate-limit events become `task.auth.quota`; a rejected window becomes a denial that expires at its reset |

`TASK_COMMAND_MODE=native` needs a sandbox Claude Code does not have on native
Windows, so such a run skips Claude routes. In `trusted` mode both harnesses use
their own tools unsandboxed (plan 18): Claude gets `Read`, `Glob`, `Grep`,
`Edit`, `Write`, `NotebookEdit`, `Bash` and `PowerShell`, with file paths checked
in the pre-tool hook (`worker_access`) and `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB` for
its commands; Codex runs with full access. A worker with `native.browser` also
gets the `jarvis_browser` MCP server.

Claude's search and helper calls run on Haiku and use plan quota. Usage reports
list every model involved. On a subscription `cost_usd` stays unavailable; the
list-price estimate is recorded separately.

Set up once:

```bash
uv run python -m app.jarvis_tasks subscription-login --harness claude
```

Then set `CLAUDE_SUBSCRIPTION_ENABLED=true` and `TASK_HARNESS_ORDER=claude,codex`.
The dedicated profile is never the desktop `~/.claude` profile.

Anthropic offers no permanent login. A browser sign-in lasted 28 days when
checked. For a one-year login, add `--long-lived` to the command above, which
saves the token to `.env` as `CLAUDE_OAUTH_TOKEN`. A profile sign-in has one
owner at a time, because its credential file is refreshed in place. The token has
nothing to refresh, so workers and background decisions can use the plan in
parallel. When it expires, turns are denied and work moves to the next route.

## Keeping the harnesses consistent

- Add behavior to the shared runtimes. Add to an adapter only what translates a
  native protocol.
- `test_harness_contract.py` writes each scenario once, renders it in each
  harness's native protocol, translates it with the real adapter, and drives it
  through the real worker and runtime. Both must leave the same durable timeline.
  A change that alters one harness's record fails this suite.
- A new harness implements the `Harness` protocol, joins `all_harnesses()` and
  adds a renderer to that suite.
- Each SDK is pinned exactly (`CODEX_RUNTIME_PIN`, `CLAUDE_RUNTIME_PIN`) and
  checked before every run. Upgrading one means rerunning its live suite.
- `test_claude_harness_live.py` covers the supervised subscription path, session
  resume, two workers overlapping on the long-lived token, cancelling a running
  command, moving a task to Codex, and a real background decision. It runs only with `JARVIS_LIVE_CLAUDE=1`.
