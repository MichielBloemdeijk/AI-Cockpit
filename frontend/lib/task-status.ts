import type { TaskSummary } from "@/lib/api/tasks";


export const ACTIVE_TASK_STATUSES = new Set<TaskSummary["status"]>([
  "briefing",
  "queued",
  "waiting_for_worker",
  "running",
  "waiting_for_input",
  "waiting_until",
  "paused",
]);

/** Mirrors the backend's retryable statuses; the server still validates every command. */
export const RETRYABLE_TASK_STATUSES = new Set<TaskSummary["status"]>(["failed", "interrupted", "cancelled"]);

export function isOverdueReminder(task: TaskSummary, now = Date.now()): boolean {
  const kind = task.scheduled_delivery?.kind;
  const dueAt = task.resume_at || task.waiting_until;
  if (task.status !== "waiting_until" || kind !== "reminder" || !dueAt) return false;
  const dueTime = Date.parse(dueAt);
  return Number.isFinite(dueTime) && dueTime <= now;
}

export function taskStatusLabel(task: TaskSummary, now = Date.now()): string {
  if (isOverdueReminder(task, now)) return "overdue reminder";
  return task.status.replaceAll("_", " ");
}

/** The task's name; until one is generated, the start of its request. */
export function taskTitle(task: Pick<TaskSummary, "title" | "goal">): string {
  if (task.title) return task.title;
  const goal = task.goal.trim();
  return goal.length > 70 ? `${goal.slice(0, 69).trimEnd()}…` : goal;
}

/** The first line as plain text: summaries are often markdown. */
function firstLine(text: string | null): string {
  const line = (text ?? "").trim().split(/\r?\n/, 1)[0] ?? "";
  return line.replace(/^(#+|>|[-*]|\d+\.)\s+/, "").replace(/\*\*|__|`/g, "");
}

/** One line on where the task stands: what it needs, or how it ended. */
export function taskLine(task: TaskSummary, now = Date.now()): string {
  switch (task.status) {
    case "briefing": return "Brief ready: start it when it's right";
    case "waiting_for_input": return "Waiting for your answer";
    case "running": return task.cancellation_requested_at ? "Stopping…" : "Working…";
    case "queued":
    case "waiting_for_worker": return task.queue_position ? `Queued · #${task.queue_position}` : "Queued";
    case "waiting_until":
      if (isOverdueReminder(task, now)) return "Reminder overdue";
      // A core change waits while the supervisor builds, tests and switches its release.
      return task.wait_reason?.startsWith("Deploying") ? "Deploying…" : "Scheduled";
    case "paused": return "Paused";
    case "cancelled": return "Cancelled";
    case "completed": return firstLine(task.terminal_summary) || "Done";
    default: return firstLine(task.status_reason) || firstLine(task.terminal_summary) || "Stopped";
  }
}

/** "now", "5m", "3h", "Yesterday", then a date. */
export function relativeTime(iso: string, now = Date.now()): string {
  // The API sends UTC times without a zone; read them as UTC, not local time.
  const then = Date.parse(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  if (!Number.isFinite(then)) return "";
  const minutes = Math.floor((now - then) / 60_000);
  if (minutes < 1) return "now";
  if (minutes < 60) return `${minutes}m`;
  if (minutes < 24 * 60) return `${Math.floor(minutes / 60)}h`;
  if (minutes < 48 * 60) return "Yesterday";
  return new Date(then).toLocaleDateString([], { day: "numeric", month: "short" });
}
