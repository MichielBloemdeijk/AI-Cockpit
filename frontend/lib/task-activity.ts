import type { TaskEvent, TaskTurn } from "./api/tasks";

/** What an agent did, grouped the way coding agents show it: messages split runs of tool calls. */

export type ActivityKind = "command" | "edit" | "read" | "search" | "subagent" | "reasoning" | "tool";

export interface ActivityItem {
  id: string;
  kind: ActivityKind;
  label: string;
  detail: string;
  running: boolean;
  failed: boolean;
  /** Edited file paths with the lines each write added and removed. */
  edits: { path: string; added: number; removed: number }[];
  /** Exit code of a command, when it reported one. */
  exitCode: number | null;
  test: boolean;
  steps: number;
}

export interface ActivityGroup {
  type: "group";
  id: string;
  items: ActivityItem[];
}

export interface ActivityNote {
  type: "message" | "user" | "question" | "answer" | "system" | "outcome";
  id: string;
  text: string;
  tone: "info" | "warning" | "success" | "error";
  /** A message the agent has not taken in yet. */
  pending?: boolean;
}

/** A published result, placed at the end of the turn that produced it. */
export interface ActivityResult {
  type: "result";
  id: string;
}

export type ActivityEntry = ActivityGroup | ActivityNote | ActivityResult;

export interface ChangeTotals {
  files: number;
  added: number;
  removed: number;
}

export interface TaskActivity {
  entries: ActivityEntry[];
  totals: ChangeTotals;
  /** The last test command and whether it passed. */
  lastTest: { label: string; passed: boolean } | null;
}

type Item = Record<string, unknown>;

const TEST_COMMAND = /\b(pytest|vitest|jest|unittest|tsc|npm (run )?test|uv run pytest|cargo test|go test|gradlew\S* test)\b/i;

function string(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function firstLine(value: string, length = 120): string {
  const line = value.trim().split(/\r?\n/, 1)[0] ?? "";
  return line.length > length ? `${line.slice(0, length - 1)}…` : line;
}

function serialized(value: unknown): string {
  return typeof value === "string" ? value : JSON.stringify(value ?? "");
}

function diffCounts(diff: string): { added: number; removed: number } {
  let added = 0;
  let removed = 0;
  for (const line of diff.split(/\r?\n/)) {
    if (line.startsWith("+++") || line.startsWith("---")) continue;
    if (line.startsWith("+")) added += 1;
    else if (line.startsWith("-")) removed += 1;
  }
  return { added, removed };
}

/** One stored native item (any harness) as a displayable step. */
export function activityItem(item: Item, running = false): ActivityItem {
  const type = string(item.type);
  const status = string(item.status);
  const base: ActivityItem = {
    id: string(item.id),
    kind: "tool",
    label: type || "Step",
    detail: "",
    running,
    failed: ["failed", "declined", "error"].includes(status),
    edits: [],
    exitCode: null,
    test: false,
    steps: 0,
  };
  const args = (item.arguments && typeof item.arguments === "object" ? item.arguments : {}) as Item;
  const result = serialized(item.result);
  if (type === "reasoning") {
    const summary = Array.isArray(item.summary) ? item.summary.map(String).join("\n") : "";
    return { ...base, kind: "reasoning", label: "Thought", detail: summary };
  }
  if (type === "commandExecution") {
    const text = string(item.command);
    const exitCode = typeof item.exitCode === "number" ? item.exitCode : null;
    return { ...base, kind: "command", label: firstLine(text), detail: string(item.aggregatedOutput), exitCode,
      failed: base.failed || (exitCode !== null && exitCode !== 0), test: TEST_COMMAND.test(text) };
  }
  if (type === "fileChange") {
    const changes = Array.isArray(item.changes) ? item.changes as Item[] : [];
    const edits = changes.map((change) => ({ path: string(change.path), ...diffCounts(string(change.diff)) }));
    return { ...base, kind: "edit", label: edits.map((edit) => edit.path).join(", ") || "Files", edits };
  }
  if (type === "webSearch") {
    const action = (item.action && typeof item.action === "object" ? item.action : {}) as Item;
    const opened = string(action.type) === "openPage";
    const target = string(item.query) || string(action.query) || string(action.url);
    return { ...base, kind: "search", label: opened ? `Opened ${target}` : `Searched “${target}”` };
  }
  if (type === "collabAgentToolCall") {
    return { ...base, kind: "subagent", label: firstLine(string(item.prompt)) || "Subagent", detail: string(item.result) };
  }
  if (type === "mcpToolCall") {
    const tool = string(item.tool);
    if (tool === "browser_navigate") return { ...base, kind: "search", label: `Opened ${string(args.url)}` };
    if (tool.startsWith("browser_")) {
      const target = string(args.element);
      return { ...base, label: `Browser: ${tool.slice("browser_".length).replaceAll("_", " ")}${target ? ` ${target}` : ""}` };
    }
    if (tool === "app_call") return { ...base, label: `Used ${string(args.app)}: ${string(args.function)}` };
    const names: Record<string, string> = {
      task_history: "Read the task history", task_context_images: "Looked at the screen images",
      result_publish: "Published the result",
      task_question: "Asked a question", app_list: "Looked up the installed apps", task_finish: "Finished", app_checkout: "Checked out the app",
      app_catalog: "Looked up the installed apps", app_check: "Checked the app",
    };
    return { ...base, label: names[tool] || tool.replaceAll("_", " ") || "Tool call" };
  }
  const tool = string(item.tool);
  // Claude Code's own tools (plan 18): files, search and the shell, like Codex's items above.
  const file = string(args.file_path) || string(args.notebook_path);
  if (tool === "Edit") {
    return { ...base, kind: "edit", label: file,
      edits: [{ path: file, added: lines(args.new_string), removed: lines(args.old_string) }] };
  }
  if (tool === "Write") return { ...base, kind: "edit", label: file, edits: [{ path: file, added: lines(args.content), removed: 0 }] };
  if (tool === "NotebookEdit") return { ...base, kind: "edit", label: file, edits: [{ path: file, added: lines(args.new_source), removed: 0 }] };
  if (tool === "Read") return { ...base, kind: "read", label: file };
  if (tool === "Glob" || tool === "Grep") {
    const where = string(args.path);
    return { ...base, kind: "read", label: `${tool === "Grep" ? "Searched" : "Listed"} “${string(args.pattern)}”${where ? ` in ${where}` : ""}`,
      detail: result === '""' ? "" : result };
  }
  if (tool === "Bash" || tool === "PowerShell") {
    const text = string(args.command);
    return { ...base, kind: "command", label: firstLine(text), detail: result === '""' ? "" : result,
      test: TEST_COMMAND.test(text), exitCode: running || status === "inProgress" ? null : base.failed ? 1 : 0 };
  }
  return { ...base, label: tool || type || "Tool call", detail: result === '""' ? "" : result };
}

function lines(value: unknown): number {
  const text = string(value);
  return text ? text.replace(/\n$/, "").split(/\r?\n/).length : 0;
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** "Ran 3 commands · edited 2 files · searched the web 4 times" for a group's line. */
export function groupSummary(items: ActivityItem[]): string {
  const of = (kind: ActivityKind) => items.filter((item) => item.kind === kind);
  const parts: string[] = [];
  const commands = of("command").length;
  const edited = new Set(of("edit").flatMap((item) => item.edits.map((edit) => edit.path))).size;
  const read = of("read").length;
  const searches = of("search").length;
  const subagents = of("subagent").length;
  const tools = of("tool").length;
  if (commands) parts.push(`ran ${plural(commands, "command", "commands")}`);
  if (edited) parts.push(`edited ${plural(edited, "file", "files")}`);
  if (read) parts.push(`read ${plural(read, "file", "files")}`);
  if (searches) parts.push(searches === 1 ? "searched the web" : `searched the web ${searches} times`);
  if (subagents) parts.push(plural(subagents, "subagent", "subagents"));
  if (tools) parts.push(plural(tools, "other step", "other steps"));
  if (!parts.length) parts.push("thought it over");
  const text = parts.join(" · ");
  return text[0].toUpperCase() + text.slice(1);
}

export function changeTotals(items: ActivityItem[]): ChangeTotals {
  const edits = items.flatMap((item) => item.edits);
  return {
    files: new Set(edits.map((edit) => edit.path)).size,
    added: edits.reduce((sum, edit) => sum + edit.added, 0),
    removed: edits.reduce((sum, edit) => sum + edit.removed, 0),
  };
}

const OUTCOMES: Record<string, { label: string; tone: ActivityNote["tone"]; reason: boolean }> = {
  "task.completed": { label: "Completed", tone: "success", reason: false },
  "task.cancelled": { label: "Cancelled", tone: "warning", reason: false },
  "task.failed": { label: "Failed", tone: "error", reason: true },
  "task.interrupted": { label: "Interrupted", tone: "error", reason: true },
};

const HARNESSES: Record<string, string> = { claude: "Claude", codex: "Codex" };
const DENIALS: Record<string, string> = {
  subscription_quota_exhausted: "limit reached", subscription_rate_limited: "rate limited",
  subscription_auth_denied: "needs signing in again",
};
const CONTROLS: Record<string, string> = {
  yield: "Yielded to other work", suspend: "Paused", resume: "Resumed", retry: "Retried",
  restart_from_beginning: "Restarted from the beginning",
};
const REQUESTERS: Record<string, string> = { jarvis: "Jarvis", orchestration: "Jarvis", worker_policy: "Jarvis" };

function harnessName(value: unknown): string {
  return HARNESSES[string(value)] ?? string(value);
}

function clock(epochSeconds: unknown): string {
  return typeof epochSeconds === "number"
    ? new Date(epochSeconds * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
}

/**
 * The task's events as activity: agent messages split tool calls into collapsible
 * groups. The first request opens it; follow-ups appear where their run starts.
 * Results (by the sequence of the event that recorded them) close their turn:
 * they show before the next follow-up, or at the end.
 */
export function taskActivity(events: TaskEvent[], turns: TaskTurn[] = [],
  results: { id: string; sequence: number | null }[] = []): TaskActivity {
  const entries: ActivityEntry[] = [];
  const located = new Map<string, ActivityGroup>();
  let current: ActivityGroup | null = null;
  let lastTest: TaskActivity["lastTest"] = null;

  const group = (): ActivityGroup => {
    if (!current) {
      current = { type: "group", id: `group-${entries.length}`, items: [] };
      entries.push(current);
    }
    return current;
  };
  const note = (entry: ActivityNote) => {
    entries.push(entry);
    current = null;
  };
  const subagents: ActivityItem[] = [];
  const place = (step: ActivityItem) => {
    const owner = located.get(step.id);
    const existing = owner?.items.find((item) => item.id === step.id);
    if (existing) {
      // A completion updates its started step in place, keeping counted subagent steps.
      Object.assign(existing, { ...step, steps: existing.steps });
    } else {
      group().items.push(step);
      located.set(step.id, group());
      if (step.kind === "subagent") subagents.push(step);
    }
    if (step.test && !step.running && step.exitCode !== null) lastTest = { label: step.label, passed: step.exitCode === 0 };
  };

  // A worker records its last steps after the run ends (an outcome or a question); the end shows after them.
  let outcome: ActivityNote | null = null;
  const settle = () => {
    if (outcome) note(outcome);
    outcome = null;
  };

  // Answers to questions show where they were given, from their answered event; a message
  // that reached a running turn shows where the agent took it in.
  const steered = new Set(events.filter((event) => event.event_type === "task.turn.steered")
    .map((event) => string(event.payload?.turn_id)));
  const followups = turns.filter((turn) => turn.role === "user" && turn.content && turn.origin !== "question_answer")
    .sort((a, b) => a.sequence - b.sequence);
  const unplaced = [...results].sort((a, b) => (a.sequence ?? Infinity) - (b.sequence ?? Infinity));
  // Without a bound, every result still unplaced (one without a known event closes the last turn).
  const close = (before?: number) => {
    while (unplaced.length && (before === undefined || (unplaced[0].sequence ?? Infinity) < before)) {
      entries.push({ type: "result", id: unplaced.shift()!.id });
      current = null;
    }
  };
  const said = (turn: TaskTurn, pending = false) =>
    note({ type: "user", id: turn.id, text: string(turn.content), tone: "info", ...(pending ? { pending } : {}) });
  // The request that started the task opens the conversation.
  const request = followups.shift();
  if (request) said(request);
  // What happened to the run itself, when it explains a pause or a different agent.
  const system = (event: TaskEvent, text: string, tone: ActivityNote["tone"] = "info") =>
    note({ type: "system", id: event.id, text, tone });
  let harness = "";

  for (const event of [...events].sort((a, b) => a.sequence - b.sequence)) {
    const payload = event.payload ?? {};
    if (!event.event_type.startsWith("agent.native.")) settle();
    const starts = followups.findIndex((turn) => !steered.has(turn.id)
      && turn.execution_run_id && turn.execution_run_id === event.execution_run_id);
    if (starts >= 0) {
      close(event.sequence);
      said(followups.splice(starts, 1)[0]);
    }
    const item = payload.item && typeof payload.item === "object" ? payload.item as Item : null;
    switch (event.event_type) {
      case "agent.native.item":
        if (!item) break;
        if (item.type === "agentMessage") {
          const text = string(item.text).trim();
          if (text) note({ type: "message", id: event.id, text, tone: "info" });
        } else if (item.type !== "userMessage") {
          place(activityItem(item));
        }
        break;
      case "agent.native.item.started":
      case "agent.native.action.started":
        if (item && !located.has(string(item.id))) place(activityItem(item, true));
        break;
      case "agent.native.subagent.item": {
        // A subagent's steps count toward the call that started it: by thread
        // where the harness names it (Claude), otherwise the latest running one.
        const owner = subagents.find((step) => step.id === string(payload.thread_id))
          ?? [...subagents].reverse().find((step) => step.running) ?? subagents.at(-1);
        if (owner) owner.steps += 1;
        break;
      }
      case "task.requires_input": {
        const question: ActivityNote = { type: "question", id: event.id, text: string(payload.question) || "Asked for input", tone: "warning" };
        // A blocking question ends the run's steps; the agent keeps working through a non-blocking one.
        if (payload.blocking === false) note(question);
        else outcome = question;
        break;
      }
      case "task.turn.steered": {
        const at = followups.findIndex((turn) => turn.id === string(payload.turn_id));
        if (at >= 0) {
          close(event.sequence);
          said(followups.splice(at, 1)[0]);
        }
        break;
      }
      case "task.question.answered":
        note({ type: "answer", id: event.id, text: string(payload.answer) || "Answered", tone: "info" });
        break;
      case "task.auth.selected":
      case "task.auth.fallback": {
        const next = string(payload.harness);
        const key = payload.route === "api" ? " (API key)" : "";
        if (harness && next && next !== harness) system(event, `Switched to ${harnessName(next)}${key}`);
        harness = next || harness;
        break;
      }
      case "task.auth.unavailable": {
        const until = clock(payload.resets_at);
        const what = DENIALS[string(payload.reason)] ?? "unavailable";
        system(event, `${harnessName(payload.harness)} ${what}${until ? ` until ${until}` : ""}`, "warning");
        break;
      }
      case "task.recovery.queued":
        system(event, "The worker stopped; picking up again", "warning");
        break;
      case "task.recovery.needed":
        system(event, "Stopped: needs a check before it can continue", "warning");
        break;
      case "task.writes.outside": {
        const changes = (payload.changes && typeof payload.changes === "object" ? payload.changes : {}) as Record<string, unknown>;
        const where = Object.entries(changes).map(([root, paths]) => `${root} (${Array.isArray(paths) ? paths.length : 0})`);
        system(event, `Changed files outside its own folders: ${where.join(", ")}`, "warning");
        break;
      }
      case "task.resumed":
        system(event, "Resumed as scheduled");
        break;
      case "task.brief.started":
        system(event, "Started from the brief");
        break;
      case "task.control.requested": {
        const action = CONTROLS[string(payload.action)];
        const who = REQUESTERS[string(payload.requester)];
        if (action) system(event, who ? `${action} by ${who}` : action);
        break;
      }
      default:
        // The agent's own messages are the progress; only the end of a run is noted.
        if (event.event_type in OUTCOMES) {
          const { label, tone, reason } = OUTCOMES[event.event_type];
          const why = reason ? firstLine(string(payload.summary), 160) : "";
          outcome = { type: "outcome", id: event.id, text: why ? `${label}: ${why}` : label, tone };
        }
    }
  }
  settle();
  close();
  followups.forEach((turn) => said(turn, true));  // admitted, not taken in yet
  const items = entries.flatMap((entry) => entry.type === "group" ? entry.items : []);
  return { entries, totals: changeTotals(items), lastTest };
}
