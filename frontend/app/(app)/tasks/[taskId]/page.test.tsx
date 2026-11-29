// @vitest-environment jsdom

import React, { act, Suspense } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";

import TaskDetailPage from "./page";
import type { TaskDetail } from "@/lib/api/tasks";

const api = vi.hoisted(() => ({
  getTask: vi.fn(),
  continueTask: vi.fn(),
  controlTask: vi.fn(),
  answerTaskQuestion: vi.fn(),
  updateTaskBrief: vi.fn(),
  acknowledgePushDelivery: vi.fn(),
}));

vi.mock("@/lib/api/auth", () => api);
vi.mock("@/lib/api/conversations", () => api);
vi.mock("@/lib/api/jarvis", () => api);
vi.mock("@/lib/api/knowledge", () => api);
vi.mock("@/lib/api/push", () => api);
vi.mock("@/lib/api/tasks", () => api);
vi.mock("next/link", () => ({
  default: ({ href, children, ...props }: React.AnchorHTMLAttributes<HTMLAnchorElement>) => (
    <a href={String(href)} {...props}>{children}</a>
  ),
}));

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const retainedTask = {
  id: "task-1", goal: "Original request", status: "completed", status_reason: null,
  origin_surface: "tasks_ui", origin_conversation_id: null,
  cancellation_requested_at: null, terminal_summary: "Finished result",
  current_run_id: "run-1", control_revision: 0, pending_control_id: null,
  importance: "normal", queue_position: null,
  worker_health: { status: "offline", worker_id: null, heartbeat_at: null },
  events: [], artifacts: [], questions: [], attempts: [], operations: [], controls: [], targets: [],
  runs: [{ id: "run-1", ordinal: 1, status: "completed", terminal_summary: "Finished result" }],
  turns: [{ id: "turn-1", role: "user", content: "Original request" }],
} as unknown as TaskDetail;

afterEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

it("shows exact connector arguments and submits an explicit human decision", async () => {
  api.getTask.mockResolvedValue({ ...retainedTask, status: "waiting_for_input", questions: [{
    id: "permission-1", state: "asked", question: "Approve mail/send?",
    permission: { connector: "mail", account: "primary", tool: "send", arguments: { to: "test@example.com", body: "Hello" } },
  }] });
  api.answerTaskQuestion.mockResolvedValue({});
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>); });
  expect(container.textContent).toContain("test@example.com");
  const approve = Array.from(container.querySelectorAll("button")).find(button => button.textContent === "Approve this action")!;
  await act(async () => { approve.click(); });
  expect(api.answerTaskQuestion).toHaveBeenCalledWith("task-1", "permission-1", "approve");
  await act(async () => { root.unmount(); });
  container.remove();
});

it("answers a one-choice question with one tap and a group with chosen options", async () => {
  const asked = (questions: unknown[]) => ({ ...retainedTask, status: "waiting_for_input", questions: [{
    id: "question-1", state: "asked", question: "text", owner_only: true, source_task_event_id: "event-q", questions,
  }] });
  api.answerTaskQuestion.mockResolvedValue({});
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const button = (label: string) => Array.from(container.querySelectorAll("button")).find((item) => item.textContent?.startsWith(label))!;

  api.getTask.mockResolvedValue(asked([{ question: "Which account?", options: [{ label: "Personal" }, { label: "Work" }] }]));
  await act(async () => { root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>); });
  await act(async () => { button("Work").click(); });
  expect(api.answerTaskQuestion).toHaveBeenLastCalledWith("task-1", "question-1", [{ selected: ["Work"] }]);
  await act(async () => { root.unmount(); });

  const again = createRoot(container);
  api.getTask.mockResolvedValue(asked([
    { question: "Which account?", header: "Account", options: [{ label: "Personal" }, { label: "Work" }] },
    { question: "Which folders?", header: "Folders", options: [{ label: "Inbox" }, { label: "Sent" }], multi_select: true },
  ]));
  await act(async () => { again.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>); });
  await act(async () => { button("Personal").click(); });
  await act(async () => { button("Inbox").click(); });
  await act(async () => { button("Sent").click(); });
  await act(async () => { container.querySelector<HTMLButtonElement>('button[aria-label="Answer task question"]')!.click(); });
  expect(api.answerTaskQuestion).toHaveBeenLastCalledWith("task-1", "question-1", [{ selected: ["Personal"] }, { selected: ["Inbox", "Sent"] }]);
  await act(async () => { again.unmount(); });
  container.remove();
});

it("reopens retained task history without starting another execution", async () => {
  api.getTask.mockResolvedValue(retainedTask);
  const params = Promise.resolve({ taskId: "task-1" });

  for (let opening = 0; opening < 2; opening += 1) {
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root: Root = createRoot(container);
    await act(async () => {
      root.render(<Suspense fallback={null}><TaskDetailPage params={params} /></Suspense>);
    });
    expect(container.textContent).toContain("Original request");
    expect(container.textContent).toContain("Finished result");
    await act(async () => { root.unmount(); });
    container.remove();
  }

  expect(api.getTask).toHaveBeenCalledTimes(2);
  expect(api.getTask).toHaveBeenCalledWith("task-1", 0);
  expect(api.continueTask).not.toHaveBeenCalled();
  expect(api.controlTask).not.toHaveBeenCalled();
});

it("requires an audited reason before accepting a changed shared directory", async () => {
  api.getTask.mockResolvedValue({
    ...retainedTask,
    status: "interrupted",
    status_reason: "shared_resource_changed",
    // The wording is presentation only; the projected prerequisite decides the request.
    terminal_summary: "Reworded: this cannot be checked",
    retry_requires_change_acknowledgement: true,
    attempts: [{ id: "attempt-1", attempt_number: 1, terminal_reason: "resource_changed" }],
  });
  api.controlTask.mockResolvedValue({});
  vi.spyOn(window, "prompt").mockReturnValue("I reviewed the new note");
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>);
  });
  const retry = Array.from(container.querySelectorAll("button")).find((button) => button.textContent?.includes("Retry"));
  await act(async () => { retry?.click(); });
  expect(api.controlTask).toHaveBeenCalledWith(
    "task-1", "retry", { accept_resource_changes: true }, "run-1", 0, "I reviewed the new note",
  );
  await act(async () => { root.unmount(); });
  container.remove();
});

it("renders a typed workflow result with its retained evidence references", async () => {
  api.getTask.mockResolvedValue({
    ...retainedTask,
    artifacts: [{
      id: "artifact-1", artifact_type: "workflow_result", mime_type: "application/json",
      title: "Daily report", uri: null, content_text: null,
      content_json: { schema: "text-report.v1", content: {
        title: "Daily report", body: "The requested summary is ready.",
        source_event_sequences: [2, 4],
      } },
    }],
  });
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>);
  });
  expect(container.textContent).toContain("Daily report");
  expect(container.textContent).toContain("The requested summary is ready.");
  expect(container.textContent).toContain("Task evidence: #2, #4");
  await act(async () => { root.unmount(); });
  container.remove();
});

it("links an app build result to the installed app", async () => {
  api.getTask.mockResolvedValue({
    ...retainedTask,
    artifacts: [{
      id: "artifact-1", artifact_type: "workflow_result", mime_type: "application/json",
      title: "Built Tic-tac-toe", uri: null, content_text: null,
      content_json: { schema: "app-build.v1", content: {
        title: "Built Tic-tac-toe", body: "Two players take turns; scores are kept.",
        source_event_sequences: [], slug: "tic-tac-toe", version: 1,
      } },
    }],
  });
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>);
  });
  expect(container.textContent).toContain("Two players take turns; scores are kept.");
  const link = Array.from(container.querySelectorAll("a")).find((anchor) => anchor.textContent?.includes("Open app"));
  expect(link?.getAttribute("href")).toBe("/apps/tic-tac-toe");
  await act(async () => { root.unmount(); });
  container.remove();
});

it.each(["answer", "update", "new"] as const)("submits explicit %s association without guessing a result identity", async (mode) => {
  api.getTask.mockResolvedValue({ ...retainedTask, results: [
    { result_id: "result-1", url: "/apps/pages?collection=page&key=a", title: "First" },
    { result_id: "result-2", url: "/apps/pages?collection=page&key=b", title: "Second" },
  ] });
  api.continueTask.mockResolvedValue({});
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>); });
  expect(container.querySelector('a[href="/apps/pages?collection=page&key=b"]')).not.toBeNull();
  const result = container.querySelector<HTMLSelectElement>('select[aria-label="Selected result"]')!;
  await act(async () => { result.value = "result-2"; result.dispatchEvent(new Event("change", { bubbles: true })); });
  const intent = container.querySelector<HTMLSelectElement>('select[aria-label="Follow-up result intent"]')!;
  await act(async () => { intent.value = mode; intent.dispatchEvent(new Event("change", { bubbles: true })); });
  const textarea = container.querySelector("textarea")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(textarea, "Follow-up");
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
  const send = container.querySelector<HTMLButtonElement>('button[aria-label="Send follow-up"]')!;
  await act(async () => { send.click(); });
  expect(api.continueTask).toHaveBeenCalledWith("task-1", "Follow-up", mode === "new" ? { mode: "new" }
    : mode === "answer" ? { mode: "answer", result_id: "result-2" }
      : { mode: "update", result_id: "result-2" });
  await act(async () => { root.unmount(); });
  container.remove();
});

it("retries without an acknowledgement when the projection does not require one", async () => {
  api.getTask.mockResolvedValue({
    ...retainedTask,
    status: "interrupted",
    status_reason: "shared_resource_unobservable",
    terminal_summary: "A shared target changed while this task did not hold its lease.",
    retry_requires_change_acknowledgement: false,
  });
  api.controlTask.mockResolvedValue({});
  const prompt = vi.spyOn(window, "prompt");
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>); });
  const retry = Array.from(container.querySelectorAll("button")).find((button) => button.textContent?.includes("Retry"));
  await act(async () => { retry?.click(); });
  expect(prompt).not.toHaveBeenCalled();
  expect(api.controlTask).toHaveBeenCalledWith("task-1", "retry", {}, "run-1", 0, undefined);
  await act(async () => { root.unmount(); });
  container.remove();
});

it("does not offer answer-only completion when the run cannot finish with an answer", async () => {
  api.getTask.mockResolvedValue({ ...retainedTask,
    follow_up_answer_supported: false,
    runs: [{ id: "run-1", execution_kind: "workflow", configuration: { workflow: { capabilities: ["task.result.publish@1"] } } }],
    results: [{ result_id: "result-1", title: "First", url: "/apps/pages?collection=page&key=a" }],
  });
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>); });
  const intent = container.querySelector<HTMLSelectElement>('select[aria-label="Follow-up result intent"]')!;
  expect(intent.value).toBe("update");
  expect(intent.querySelector('option[value="answer"]')).toBeNull();
  await act(async () => { root.unmount(); });
  container.remove();
});

it("shows a brief instead of activity until the owner starts it", async () => {
  api.getTask.mockResolvedValue({ ...retainedTask, status: "briefing", terminal_summary: null,
    goal: "Build a new app: A plant tracker\n- Tracks watering per plant" });
  api.updateTaskBrief.mockResolvedValue({});
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>); });
  expect(container.querySelector("[aria-label='Brief']")?.textContent).toContain("Tracks watering per plant");
  expect(container.querySelector("[aria-label='Activity']")).toBeNull();
  const start = Array.from(container.querySelectorAll("button")).find(button => button.textContent?.includes("Start building"))!;
  await act(async () => { start.click(); });
  expect(api.updateTaskBrief).toHaveBeenCalledWith("task-1", { start: true });
  await act(async () => root.unmount());
  container.remove();
});

it("opens only the latest result and folds earlier ones at the end of their turn", async () => {
  const report = (id: string, sequence: number, run: string, title: string, body: string) => ({
    id, execution_run_id: run, source_task_event_id: `event-${sequence}`, artifact_type: "workflow_result",
    mime_type: "application/json", title, uri: null, content_text: null, created_at: "2026-11-28T10:00:00Z",
    content_json: { schema: "text-report.v1", content: { title, body, source_event_sequences: [] } },
  });
  const event = (sequence: number, run: string, event_type: string) => ({
    id: `event-${sequence}`, sequence, execution_run_id: run, event_type, payload: {},
  });
  api.getTask.mockResolvedValue({
    ...retainedTask,
    turns: [{ id: "turn-1", sequence: 1, role: "user", content: "Original request", origin: "tasks_ui", execution_run_id: "run-1" },
      { id: "turn-2", sequence: 2, role: "user", content: "Make it shorter", origin: "tasks_ui", execution_run_id: "run-2" }],
    events: [event(1, "run-1", "task.artifact.created"), event(2, "run-1", "task.completed"),
      event(3, "run-2", "task.claimed"), event(4, "run-2", "task.artifact.created"), event(5, "run-2", "task.completed")],
    artifacts: [report("artifact-1", 1, "run-1", "First draft", "The long first version."),
      report("artifact-2", 4, "run-2", "Short draft", "The short version.")],
  });
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>); });
  const text = container.querySelector("[aria-label='Activity']")!.textContent!;
  expect(text).toContain("The short version.");
  expect(text).not.toContain("The long first version.");
  // The earlier result closes its own turn, before the follow-up that replaced it.
  expect(text.indexOf("Result: First draft")).toBeLessThan(text.indexOf("Make it shorter"));
  expect(text.indexOf("Make it shorter")).toBeLessThan(text.indexOf("The short version."));
  const earlier = Array.from(container.querySelectorAll("button")).find((button) => button.textContent?.includes("Result: First draft"))!;
  await act(async () => { earlier.click(); });
  expect(container.textContent).toContain("The long first version.");
  await act(async () => { root.unmount(); });
  container.remove();
});

it("keeps secondary details and controls behind Details", async () => {
  api.getTask.mockResolvedValue({ ...retainedTask, status: "running", worker_health: { status: "online", worker_id: "w", heartbeat_at: null },
    targets: [{ id: "target-1", resource_type: "directory", resource_key: "C:/project", mutable: true }] });
  api.controlTask.mockResolvedValue({});
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => { root.render(<Suspense fallback={null}><TaskDetailPage params={Promise.resolve({ taskId: "task-1" })} /></Suspense>); });
  const button = (label: string) => Array.from(container.querySelectorAll("button")).find((item) => item.textContent?.trim() === label);
  expect(button("Cancel")).toBeDefined();
  expect(button("Yield")).toBeUndefined();
  expect(container.textContent).not.toContain("C:/project");
  const details = container.querySelector<HTMLButtonElement>("button[aria-controls='task-details']")!;
  expect(details.getAttribute("aria-expanded")).toBe("false");
  await act(async () => { details.click(); });
  expect(container.textContent).toContain("C:/project");
  expect(container.querySelector("[aria-label='Task details'] select")).not.toBeNull();
  await act(async () => { button("Yield")!.click(); });
  expect(api.controlTask).toHaveBeenCalledWith("task-1", "yield", { immediate: false }, "run-1", 0, undefined);
  await act(async () => { root.unmount(); });
  container.remove();
});
