import { describe, expect, it } from "vitest";

import type { TaskSummary } from "./api/tasks";
import { ACTIVE_TASK_STATUSES, isOverdueReminder, relativeTime, taskLine, taskStatusLabel, taskTitle } from "./task-status";


function task(overrides: Partial<TaskSummary> = {}): TaskSummary {
  return {
    id: "task-1",
    origin_surface: "test",
    origin_conversation_id: null,
    origin_turn_id: null,
    goal: "Take medicine",
    title: null,
    execution_kind: "agent",
    status: "waiting_until",
    status_reason: null,
    creation_order: 1,
    current_attempt_id: null,
    current_run_id: null,
    pending_control_id: null,
    goal_revision: 1,
    control_revision: 0,
    retry_requires_change_acknowledgement: false,
    workspace_generation: 1,
    queue_entered_at: "2026-09-03T07:00:00Z",
    cancellation_requested_at: null,
    importance: "normal",
    presentation_policy: "critical_only",
    terminal_summary: null,
    waiting_until: "2026-09-03T08:00:00Z",
    resume_at: "2026-09-03T08:00:00Z",
    wait_reason: "reminder",
    scheduled_delivery: { kind: "reminder" },
    scheduled_delivered_at: null,
    queue_position: null,
    created_at: "2026-09-03T07:00:00Z",
    updated_at: "2026-09-03T07:00:00Z",
    finished_at: null,
    ...overrides,
  };
}

describe("task status presentation", () => {
  it("keeps every durable waiting state active", () => {
    expect(ACTIVE_TASK_STATUSES.has("waiting_for_worker")).toBe(true);
    expect(ACTIVE_TASK_STATUSES.has("waiting_until")).toBe(true);
    expect(ACTIVE_TASK_STATUSES.has("paused")).toBe(true);
  });

  it("labels only due reminder waits as overdue", () => {
    const now = Date.parse("2026-09-03T08:01:00Z");
    expect(isOverdueReminder(task(), now)).toBe(true);
    expect(taskStatusLabel(task(), now)).toBe("overdue reminder");
    expect(isOverdueReminder(task({ scheduled_delivery: null }), now)).toBe(false);
    expect(isOverdueReminder(task({ resume_at: "2026-09-03T09:00:00Z" }), now)).toBe(false);
  });
});

describe("task list lines", () => {
  it("names a task by its title, or the start of its request until it has one", () => {
    expect(taskTitle(task({ title: "Medicine Reminder" }))).toBe("Medicine Reminder");
    expect(taskTitle(task({ goal: "x".repeat(100) }))).toBe(`${"x".repeat(69)}…`);
  });

  it("says what a task needs or how it ended, in one line", () => {
    expect(taskLine(task({ status: "waiting_for_input" }))).toBe("Waiting for your answer");
    expect(taskLine(task({ status: "queued", queue_position: 2 }))).toBe("Queued · #2");
    expect(taskLine(task({ status: "waiting_until", scheduled_delivery: null, wait_reason: "Deploying a core change (0a1b2c3d4e5f)" }))).toBe("Deploying…");
    expect(taskLine(task({ status: "completed", terminal_summary: "Both tests pass.\nDetails follow." }))).toBe("Both tests pass.");
    expect(taskLine(task({ status: "failed", status_reason: "Claude limit reached" }))).toBe("Claude limit reached");
    expect(taskLine(task({ status: "completed", terminal_summary: "# Arsenal **XI**: `4-2-3-1`" }))).toBe("Arsenal XI: 4-2-3-1");
  });

  it("shows short relative times", () => {
    const now = Date.parse("2026-11-08T12:00:00Z");
    expect(relativeTime("2026-11-08T11:59:40Z", now)).toBe("now");
    expect(relativeTime("2026-11-08T11:55:00Z", now)).toBe("5m");
    expect(relativeTime("2026-11-08T09:00:00Z", now)).toBe("3h");
    expect(relativeTime("2026-11-07T10:00:00Z", now)).toBe("Yesterday");
    expect(relativeTime("2026-11-08T11:55:00", now)).toBe("5m");
    expect(relativeTime("2026-11-08T12:55:00+01:00", now)).toBe("5m");
  });
});
