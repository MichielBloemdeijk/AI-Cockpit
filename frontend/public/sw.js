/* Root-scoped Jarvis notification worker. */
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  const payload = event.data ? event.data.json() : {};
  event.waitUntil((async () => {
    const clients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const visible = clients.find((client) => client.visibilityState === "visible" && new URL(client.url).pathname === "/jarvis");
    if (visible) {
      visible.postMessage({ type: "jarvis-push", payload });
      return;
    }
    await self.registration.showNotification(payload.task_title || "Jarvis update", {
      body: payload.summary || "There is a new Jarvis update.",
      tag: `jarvis-${payload.event_id || payload.delivery_id || Date.now()}`,
      data: payload,
      renotify: payload.importance === "urgent",
      badge: "/icon-192.svg",
      icon: "/icon-192.svg",
      // A one-choice question can be answered from the notification; browsers show up to two buttons.
      actions: payload.question_id ? (payload.options || []).slice(0, 2).map((label, index) => ({ action: `answer:${index}`, title: label })) : [],
    });
  })());
});

async function answerFromNotification(payload, label) {
  const response = await fetch(`/api/tasks/${encodeURIComponent(payload.task_id)}/questions/${encodeURIComponent(payload.question_id)}/answer`, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    // One delivery answers at most once, however often the button is pressed.
    body: JSON.stringify({ answer: label, idempotency_key: `notification:${payload.delivery_id}` }),
  });
  return response.ok;
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const payload = event.notification.data || {};
  const label = String(event.action || "").startsWith("answer:")
    ? (payload.options || [])[Number(event.action.slice("answer:".length))] : undefined;
  if (label) {
    // Answered quietly; if that fails (signed out, already answered), the question opens instead.
    event.waitUntil(answerFromNotification(payload, label).then((answered) => answered || self.clients.openWindow(
      new URL(payload.url || `/tasks/${payload.task_id}`, self.location.origin).toString())));
    return;
  }
  const url = new URL(payload.url || "/jarvis", self.location.origin);
  if (payload.delivery_id) url.searchParams.set("delivery", payload.delivery_id);
  event.waitUntil((async () => {
    const clients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const existing = clients.find((client) => "focus" in client);
    if (existing) {
      await existing.focus();
      if ("navigate" in existing) await existing.navigate(url.toString());
      existing.postMessage({
        type: url.pathname === "/jarvis" ? "jarvis-open-update" : "ai-cockpit-open-notification",
        payload,
      });
      return;
    }
    await self.clients.openWindow(url.toString());
  })());
});
