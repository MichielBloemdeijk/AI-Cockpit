import { describe, expect, it } from "vitest";

import type { TaskEvent } from "./api/tasks";
import { activityItem, groupSummary, taskActivity, type ActivityEntry, type ActivityGroup } from "./task-activity";

let sequence = 0;
function event(event_type: string, payload: Record<string, unknown>): TaskEvent {
  sequence += 1;
  return {
    id: `event-${sequence}`, sequence, task_id: "task-1", attempt_id: "attempt-1", execution_run_id: "run-1",
    native_item_id: null, event_type, payload, causality: null, created_at: "2026-11-08T10:00:00Z",
  };
}

/** An entry as one short line: its type and text, or the result's id. */
const line = (entry: ActivityEntry) => entry.type === "group" ? "group" : entry.type === "result" ? `result:${entry.id}`
  : `${entry.type}:${entry.text}${entry.pending ? " (pending)" : ""}`;

const native = (item: Record<string, unknown>) => event("agent.native.item", { item });
const started = (item: Record<string, unknown>) => event("agent.native.item.started", { item });
// A Claude edit: the added and removed lines come from its arguments.
const write = (id: string, path: string, added: number, removed: number) => native({
  id, type: "toolCall", tool: "Edit", status: "completed",
  arguments: { file_path: path, old_string: Array(removed).fill("old").join("\n"), new_string: Array(added).fill("new").join("\n") },
  result: "The file was updated.",
});

describe("task activity", () => {
  it("splits tool calls into groups at each agent message and totals the changed lines", () => {
    const activity = taskActivity([
      event("task.claimed", {}),
      event("agent.native.event", { method: "claude/SystemMessage" }),
      native({ id: "m1", type: "agentMessage", text: "Looking at the app first." }),
      native({ id: "r1", type: "toolCall", tool: "Read", arguments: { file_path: "a.py" }, result: "x = 1" }),
      write("w1", "a.py", 10, 2),
      native({ id: "s1", type: "webSearch", query: "sqlite json", action: { type: "search" } }),
      native({ id: "m2", type: "agentMessage", text: "Now the tests." }),
      native({ id: "c1", type: "toolCall", tool: "Bash", status: "failed",
        arguments: { command: "uv run pytest -q" }, result: "1 failed" }),
      write("w2", "a.py", 3, 1),
      write("w3", "b.ts", 5, 0),
      native({ id: "c2", type: "commandExecution", command: "uv run pytest -q", exitCode: 0, aggregatedOutput: "ok" }),
      event("task.completed", { summary: "Done" }),
    ]);
    expect(activity.entries.map((entry) => entry.type)).toEqual(["message", "group", "message", "group", "outcome"]);
    const [first, second] = activity.entries.filter((entry): entry is ActivityGroup => entry.type === "group");
    expect(groupSummary(first.items)).toBe("Edited 1 file · read 1 file · searched the web");
    expect(groupSummary(second.items)).toBe("Ran 2 commands · edited 2 files");
    expect(second.items[0]).toMatchObject({ kind: "command", exitCode: 1, failed: true, test: true });
    expect(activity.totals).toEqual({ files: 2, added: 18, removed: 3 });
    expect(activity.lastTest).toEqual({ label: "uv run pytest -q", passed: true });
  });

  it("shows a started step as running until its completion replaces it", () => {
    const begin = started({ id: "t1", type: "toolCall", tool: "Bash", status: "inProgress",
      arguments: { command: "npm test" } });
    const running = taskActivity([begin]);
    expect((running.entries[0] as ActivityGroup).items).toMatchObject([{ id: "t1", running: true, label: "npm test" }]);
    const done = taskActivity([begin, native({ id: "t1", type: "toolCall", tool: "Bash", status: "completed",
      arguments: { command: "npm test" }, result: "ok" })]);
    expect((done.entries[0] as ActivityGroup).items).toMatchObject([{ id: "t1", running: false, exitCode: 0 }]);
  });

  it("counts a subagent's own steps on the subagent call", () => {
    const activity = taskActivity([
      event("agent.native.action.started", { item: { id: "a1", type: "collabAgentToolCall", prompt: "Check the docs" } }),
      event("agent.native.subagent.item", { thread_id: "a1", item: { id: "x", type: "webSearch", query: "q" } }),
      event("agent.native.subagent.item", { thread_id: "a1", item: { id: "y", type: "agentMessage", text: "found" } }),
      native({ id: "a1", type: "collabAgentToolCall", prompt: "Check the docs", result: "done" }),
    ]);
    expect((activity.entries[0] as ActivityGroup).items).toMatchObject([{ kind: "subagent", steps: 2, running: false }]);
  });

  it("reads Codex file changes and escaped tool results", () => {
    expect(activityItem({ id: "f", type: "fileChange", changes: [
      { path: "x.ts", kind: "update", diff: "--- a/x.ts\n+++ b/x.ts\n@@ -1 +1,2 @@\n-old\n+new\n+more" },
    ] }).edits).toEqual([{ path: "x.ts", added: 2, removed: 1 }]);
  });

  it("reads Claude's own file, search and shell tools", () => {
    expect(activityItem({ id: "e", type: "toolCall", tool: "Edit", status: "completed",
      arguments: { file_path: "C:/repo/a.py", old_string: "x = 1\n", new_string: "x = 2\ny = 3\n" } }))
      .toMatchObject({ kind: "edit", label: "C:/repo/a.py", edits: [{ path: "C:/repo/a.py", added: 2, removed: 1 }] });
    expect(activityItem({ id: "w", type: "toolCall", tool: "Write", arguments: { file_path: "b.md", content: "one\ntwo" } }).edits)
      .toEqual([{ path: "b.md", added: 2, removed: 0 }]);
    expect(activityItem({ id: "r", type: "toolCall", tool: "Read", arguments: { file_path: "c.ts" } })).toMatchObject({ kind: "read", label: "c.ts" });
    expect(activityItem({ id: "g", type: "toolCall", tool: "Grep", arguments: { pattern: "todo", path: "src" } }).label)
      .toBe("Searched “todo” in src");
    expect(activityItem({ id: "b", type: "toolCall", tool: "Bash", status: "failed", arguments: { command: "uv run pytest -q" } }))
      .toMatchObject({ kind: "command", label: "uv run pytest -q", test: true, failed: true, exitCode: 1 });
    expect(activityItem({ id: "p", type: "toolCall", tool: "PowerShell", status: "completed", arguments: { command: "Get-ChildItem" } }))
      .toMatchObject({ kind: "command", exitCode: 0 });
  });

  it("shows the outcome after the steps a worker records once the task is done", () => {
    const activity = taskActivity([
      native({ id: "m1", type: "agentMessage", text: "Running the tests." }),
      event("task.completed", { summary: "Both tests pass" }),
      native({ id: "f1", type: "mcpToolCall", tool: "task_finish", result: "{}" }),
      native({ id: "m2", type: "agentMessage", text: "Done: both tests pass." }),
    ]);
    expect(activity.entries.map((entry) => entry.type)).toEqual(["message", "group", "message", "outcome"]);
  });

  it("keeps questions, answers and the outcome as notes between groups", () => {
    const activity = taskActivity([
      event("task.requires_input", { question: "Which account?" }),
      event("task.question.answered", { answer: "Personal" }),
      event("task.failed", { summary: "Tests kept failing" }),
    ]);
    expect(activity.entries).toMatchObject([
      { type: "question", text: "Which account?", tone: "warning" },
      { type: "answer", text: "Personal" },
      { type: "outcome", text: "Failed: Tests kept failing", tone: "error" },
    ]);
  });

  it("notes a completion briefly and leaves progress to the agent's messages", () => {
    const activity = taskActivity([
      event("task.progress", { summary: "Agent execution started" }),
      event("task.completed", { summary: "A long summary the messages already said" }),
    ]);
    expect(activity.entries).toMatchObject([{ type: "outcome", text: "Completed", tone: "success" }]);
  });

  it("notes a switch to another agent, its reason, recoveries and controls", () => {
    const activity = taskActivity([
      event("task.auth.selected", { harness: "claude", route: "subscription" }),
      event("task.auth.unavailable", { harness: "claude", reason: "subscription_quota_exhausted" }),
      event("task.recovery.queued", { reason: "observed_worker_exit" }),
      event("task.auth.selected", { harness: "codex", route: "subscription" }),
      event("task.control.requested", { action: "suspend", requester: "tasks_ui" }),
      event("task.control.requested", { action: "resume", requester: "orchestration" }),
      event("task.control.requested", { action: "set_importance", requester: "tasks_ui" }),
    ]);
    expect(activity.entries.map((entry) => line(entry).replace(/^system:/, ""))).toEqual([
      "Claude limit reached", "The worker stopped; picking up again", "Switched to Codex", "Paused", "Resumed by Jarvis",
    ]);
  });

  it("opens with the request, shows a follow-up where its run starts, and one still waiting at the end", () => {
    const turn = (id: string, sequence: number, run: string, content: string) =>
      ({ id, sequence, role: "user", content, origin: "tasks_ui", execution_run_id: run, created_at: "" });
    const second = (type: string, payload: Record<string, unknown>) => ({ ...event(type, payload), execution_run_id: "run-2" });
    const activity = taskActivity([
      native({ id: "m1", type: "agentMessage", text: "First answer." }),
      event("task.completed", {}),
      second("task.claimed", {}),
      { ...native({ id: "m2", type: "agentMessage", text: "Second answer." }), execution_run_id: "run-2" },
    ], [turn("t1", 1, "run-1", "Original"), turn("t2", 2, "run-2", "Use grams"), turn("t3", 3, "run-3", "And metric")]);
    expect(activity.entries.map(line)).toEqual([
      "user:Original", "message:First answer.", "outcome:Completed", "user:Use grams", "message:Second answer.", "user:And metric (pending)",
    ]);
  });

  it("closes each turn with the results it published, before the next follow-up", () => {
    const turn = (id: string, sequence: number, run: string, content: string) =>
      ({ id, sequence, role: "user", content, origin: "tasks_ui", execution_run_id: run, created_at: "" });
    const second = (type: string, payload: Record<string, unknown>) => ({ ...event(type, payload), execution_run_id: "run-2" });
    const published = event("task.artifact.created", {});
    const message = native({ id: "m1", type: "agentMessage", text: "Published it." });
    const done = event("task.completed", {});
    const claimed = second("task.claimed", {});
    const republished = second("task.artifact.created", {});
    const activity = taskActivity([published, message, done, claimed, republished],
      [turn("t1", 1, "run-1", "Write it"), turn("t2", 2, "run-2", "Shorter"), turn("t3", 3, "run-3", "Even shorter")],
      [{ id: "unknown", sequence: null }, { id: "second", sequence: republished.sequence }, { id: "first", sequence: published.sequence }]);
    expect(activity.entries.map(line)).toEqual([
      "user:Write it", "message:Published it.", "outcome:Completed", "result:first", "user:Shorter",
      "result:second", "result:unknown", "user:Even shorter (pending)",
    ]);
  });

  it("shows a question after the message the worker sends while asking", () => {
    const activity = taskActivity([
      event("task.requires_input", { question: "Which greeting?" }),
      native({ id: "m1", type: "agentMessage", text: "Waiting for your answer." }),
      event("task.question.answered", { answer: "Good morning" }),
    ]);
    expect(activity.entries.map((entry) => entry.type === "group" ? "group" : entry.type)).toEqual(["message", "question", "answer"]);
  });

  it("shows a message where the running turn took it in, and marks one not taken in yet", () => {
    const turn = (id: string, sequence: number, content: string, origin = "tasks_ui", run = "run-1") =>
      ({ id, sequence, role: "user", content, origin, execution_run_id: run, created_at: "" });
    const activity = taskActivity([
      started({ id: "c1", type: "commandExecution", command: "pytest" }),
      event("task.requires_input", { question: "Metric or imperial?", blocking: false }),
      native({ id: "c1", type: "commandExecution", command: "pytest", exitCode: 0 }),
      event("task.turn.steered", { turn_id: "t2" }),
      native({ id: "m1", type: "agentMessage", text: "Switching to metric." }),
      event("task.question.answered", { answer: "Metric", blocking: false }),
      event("task.turn.steered", { turn_id: "t3" }),
    ], [turn("t1", 1, "Measure it"), turn("t2", 2, "Use grams too"), turn("t3", 3, "Answer to your question: Metric", "question_answer"),
      turn("t4", 4, "And round it", "tasks_ui", "run-2")]);
    expect(activity.entries.map(line)).toEqual([
      "user:Measure it", "group", "question:Metric or imperial?", "user:Use grams too",
      "message:Switching to metric.", "answer:Metric", "user:And round it (pending)",
    ]);
  });
});
