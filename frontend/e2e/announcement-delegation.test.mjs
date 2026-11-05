import test from "node:test";
import assert from "node:assert/strict";
import { clientDelegationProgress, contextAppendProgress } from "./announcement-delegation.mjs";

test("verified quiet completion settles only the matching client delegation", () => {
  const rows = [
    { stream: "incoming", epoch_ms: 1, event: { type: "session.delegation.created", delegation: { target: "client", id: "d1" } } },
    { stream: "incoming", epoch_ms: 2, event: { type: "session.delegation.created", delegation: { target: "client", id: "d2" } } },
    { stream: "client_experiment", epoch_ms: 3, event: { type: "responses.completed" } },
  ];
  assert.deepEqual([...clientDelegationProgress(rows).pending], ["d1", "d2"]);
  rows.push({ stream: "client_experiment", epoch_ms: 4, event: { type: "delegation.completed_without_speech", delegation_id: "d1" } });
  assert.deepEqual([...clientDelegationProgress(rows).pending], ["d2"]);
  assert.equal(clientDelegationProgress(rows).lastActivity, 4);
});

test("client delegation stays pending until its own context append is acknowledged", () => {
  const rows = [
    { stream: "incoming", epoch_ms: 10, event: { type: "session.delegation.created", delegation: { target: "client", id: "d1" } } },
    { stream: "outgoing", epoch_ms: 11, event: { type: "session.thinking.append", delegation_id: null, event_id: "unrelated" } },
    { stream: "outgoing", epoch_ms: 12, event: { type: "session.thinking.append", delegation_id: "d1", event_id: "context" } },
    { stream: "incoming", epoch_ms: 13, event: { type: "session.thinking.appended", client_event_id: "unrelated" } },
  ];
  assert.deepEqual([...clientDelegationProgress(rows).pending], ["d1"]);
  rows.push({ stream: "incoming", epoch_ms: 14, event: { type: "session.thinking.appended", client_event_id: "context" } });
  const done = clientDelegationProgress(rows);
  assert.equal(done.pending.size, 0);
  assert.equal(done.lastActivity, 14);
});

test("quiet session-wide notes must be acknowledged before the harness settles", () => {
  const rows = [
    { stream: "outgoing", epoch_ms: 10, event: { type: "session.thinking.append", delegation_id: null, event_id: "notes" } },
    { stream: "incoming", epoch_ms: 11, event: { type: "session.thinking.appended", client_event_id: "other" } },
  ];
  assert.deepEqual([...contextAppendProgress(rows).pending], ["notes"]);
  rows.push({ stream: "incoming", epoch_ms: 12, event: { type: "session.thinking.appended", client_event_id: "notes" } });
  assert.equal(contextAppendProgress(rows).pending.size, 0);
  assert.equal(contextAppendProgress(rows).lastActivity, 12);
});

test("a second client delegation cannot be cleared by the first one's completion", () => {
  const rows = [
    { stream: "incoming", event: { type: "session.delegation.created", delegation: { target: "client", id: "d1" } } },
    { stream: "incoming", event: { type: "session.delegation.created", delegation: { target: "client", id: "d2" } } },
    { stream: "outgoing", event: { type: "session.commentary.append", delegation_id: "d1", event_id: "c1" } },
    { stream: "incoming", event: { type: "session.commentary.appended", client_event_id: "c1" } },
  ];
  assert.deepEqual([...clientDelegationProgress(rows).pending], ["d2"]);
});
