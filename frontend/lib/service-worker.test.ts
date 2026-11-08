import { readFileSync } from "node:fs";
import { describe, expect, it, vi } from "vitest";

type WorkerListener = (event: Record<string, unknown>) => void;

function loadWorker(windowClients: Array<Record<string, unknown>> = []) {
  const listeners: Record<string, WorkerListener> = {};
  const showNotification = vi.fn(async () => undefined);
  const openWindow = vi.fn(async () => undefined);
  const clientsApi = {
    claim: vi.fn(async () => undefined),
    matchAll: vi.fn(async () => windowClients),
    openWindow,
  };
  const worker = {
    location: { origin: "https://jarvis.test" },
    skipWaiting: vi.fn(),
    clients: clientsApi,
    registration: { showNotification },
    addEventListener: (type: string, listener: WorkerListener) => { listeners[type] = listener; },
  };
  const source = readFileSync(new URL("../public/sw.js", import.meta.url), "utf8");
  new Function("self", "clients", source)(worker, clientsApi);
  return { listeners, showNotification, openWindow };
}

describe("Jarvis service worker", () => {
  it("delivers a push to a visible Jarvis page without also showing a notification", async () => {
    const postMessage = vi.fn();
    const { listeners, showNotification } = loadWorker([{
      visibilityState: "visible",
      url: "https://jarvis.test/jarvis",
      postMessage,
    }]);
    let work: Promise<unknown> = Promise.resolve();
    listeners.push({
      data: { json: () => ({ event_id: "event-1", delivery_id: "delivery-1" }) },
      waitUntil: (promise: Promise<unknown>) => { work = promise; },
    });
    await work;
    expect(postMessage).toHaveBeenCalledWith({
      type: "jarvis-push",
      payload: { event_id: "event-1", delivery_id: "delivery-1" },
    });
    expect(showNotification).not.toHaveBeenCalled();
  });

  it("opens the durable event and delivery deep link when a notification is clicked", async () => {
    const { listeners, openWindow } = loadWorker();
    let work: Promise<unknown> = Promise.resolve();
    listeners.notificationclick({
      notification: {
        close: vi.fn(),
        data: { event_id: "event-2", delivery_id: "delivery-2", url: "/jarvis?update=event-2" },
      },
      waitUntil: (promise: Promise<unknown>) => { work = promise; },
    });
    await work;
    expect(openWindow).toHaveBeenCalledWith("https://jarvis.test/jarvis?update=event-2&delivery=delivery-2");
  });

  it("navigates an existing app window to the exact task-question deep link", async () => {
    const navigate = vi.fn(async () => undefined);
    const focus = vi.fn(async () => undefined);
    const postMessage = vi.fn();
    const { listeners } = loadWorker([{
      visibilityState: "hidden",
      url: "https://jarvis.test/chat",
      navigate,
      focus,
      postMessage,
    }]);
    let work: Promise<unknown> = Promise.resolve();
    listeners.notificationclick({
      notification: {
        close: vi.fn(),
        data: {
          delivery_id: "outbox-1",
          url: "/tasks/task-1?question=question-1",
        },
      },
      waitUntil: (promise: Promise<unknown>) => { work = promise; },
    });
    await work;
    expect(navigate).toHaveBeenCalledWith(
      "https://jarvis.test/tasks/task-1?question=question-1&delivery=outbox-1",
    );
    expect(postMessage).toHaveBeenCalledWith({
      type: "ai-cockpit-open-notification",
      payload: {
        delivery_id: "outbox-1",
        url: "/tasks/task-1?question=question-1",
      },
    });
  });

  it("offers one-tap answers for a one-choice question and answers without opening the app", async () => {
    const { listeners, showNotification, openWindow } = loadWorker();
    const payload = { task_id: "task-1", question_id: "question-1", delivery_id: "delivery-3", options: ["Personal", "Work", "Both"] };
    let work: Promise<unknown> = Promise.resolve();
    listeners.push({ data: { json: () => payload }, waitUntil: (promise: Promise<unknown>) => { work = promise; } });
    await work;
    expect(showNotification).toHaveBeenCalledWith("Jarvis update", expect.objectContaining({
      actions: [{ action: "answer:0", title: "Personal" }, { action: "answer:1", title: "Work" }],
    }));

    const fetch = vi.fn(async () => ({ ok: true }));
    vi.stubGlobal("fetch", fetch);
    listeners.notificationclick({ action: "answer:1", notification: { close: vi.fn(), data: payload },
      waitUntil: (promise: Promise<unknown>) => { work = promise; } });
    await work;
    expect(fetch).toHaveBeenCalledWith("/api/tasks/task-1/questions/question-1/answer", expect.objectContaining({
      method: "POST", body: JSON.stringify({ answer: "Work", idempotency_key: "notification:delivery-3" }),
    }));
    expect(openWindow).not.toHaveBeenCalled();

    fetch.mockResolvedValueOnce({ ok: false });
    listeners.notificationclick({ action: "answer:0", notification: { close: vi.fn(), data: { ...payload, url: "/tasks/task-1?question=question-1" } },
      waitUntil: (promise: Promise<unknown>) => { work = promise; } });
    await work;
    expect(openWindow).toHaveBeenCalledWith("https://jarvis.test/tasks/task-1?question=question-1");
    vi.unstubAllGlobals();
  });
});
