/** Track test-harness completion of client-managed delegations, not speech quality. */
export function clientDelegationProgress(rows) {
  const pending = new Set();
  const commands = new Map();
  let lastActivity = 0;
  for (const row of rows) {
    const e = row.event || {};
    if (e.type === "session.delegation.created" && e.delegation?.target === "client" && e.delegation.id) {
      pending.add(e.delegation.id);
      lastActivity = Math.max(lastActivity, row.epoch_ms || 0);
    }
    if (row.stream === "client_experiment" && e.type === "responses.completed") {
      lastActivity = Math.max(lastActivity, row.epoch_ms || 0);
    }
    if (row.stream === "client_experiment" && e.type === "delegation.completed_without_speech") {
      pending.delete(e.delegation_id);
      lastActivity = Math.max(lastActivity, row.epoch_ms || 0);
    }
    if (row.stream === "outgoing" && ["session.thinking.append", "session.commentary.append"].includes(e.type)
        && e.delegation_id && e.event_id) {
      commands.set(e.event_id, e.delegation_id);
      lastActivity = Math.max(lastActivity, row.epoch_ms || 0);
    }
    if (row.stream === "incoming" && ["session.thinking.appended", "session.commentary.appended"].includes(e.type)) {
      const delegation = commands.get(e.client_event_id);
      if (delegation) {
        pending.delete(delegation);
        lastActivity = Math.max(lastActivity, row.epoch_ms || 0);
      }
    }
  }
  return { pending, lastActivity };
}

/** Track context injections so the recorder does not close a session mid-append. */
export function contextAppendProgress(rows) {
  const pending = new Set();
  let lastActivity = 0;
  for (const row of rows) {
    const event = row.event || {};
    if (row.stream === "outgoing" && ["session.thinking.append", "session.commentary.append"].includes(event.type)
        && event.event_id) {
      pending.add(event.event_id);
      lastActivity = Math.max(lastActivity, row.epoch_ms || 0);
    }
    if (row.stream === "incoming" && ["session.thinking.appended", "session.commentary.appended"].includes(event.type)
        && event.client_event_id && pending.has(event.client_event_id)) {
      pending.delete(event.client_event_id);
      lastActivity = Math.max(lastActivity, row.epoch_ms || 0);
    }
  }
  return { pending, lastActivity };
}
