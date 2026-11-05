import assert from "node:assert/strict";
import { test } from "node:test";
import { awaitReplyAfterCaller, inputUnderstood } from "./announcement-recognition.mjs";

test("conversation recognition requires every declared pattern", () => {
  const scenario = { expectation: "query", recognition_patterns: ["afternoon", "breaks", "enough"] };
  assert.equal(inputUnderstood(scenario, "Afternoon. I know about breaks. Enough.", []), true);
  assert.equal(inputUnderstood(scenario, "Afternoon. Enough.", []), false);
  assert.equal(inputUnderstood({ ...scenario, recognition_patterns: [] }, "anything", []), false);
});

test("task recognition still requires the task, admission and notification intent", () => {
  const requested = { expectation: "required" };
  assert.equal(inputUnderstood(requested, "create a hello world page and tell me when", ["task"]), true);
  assert.equal(inputUnderstood(requested, "create a hello world page and tell me when", []), false);
  assert.equal(inputUnderstood(requested, "create a hello world page", ["task"]), false);
  assert.equal(inputUnderstood({ expectation: "forbidden" }, "create a hello world page stay quiet", ["task"]), true);
  assert.equal(inputUnderstood({ expectation: "forbidden" }, "create a hello world page", ["task"]), false);
});

test("await reply requires new playback and sustained quiet after the latest sound", async () => {
  let clock = 10000;
  const activity = () => ({lastOutputEpoch: clock < 12000 ? 9000 : clock < 14000 ? 12000 : 14000});
  const result = await awaitReplyAfterCaller(activity, 10000, {
    quietMs: 3000, timeoutMs: 10000, now: () => clock,
    pause: async ms => { clock += ms; },
  });
  assert.equal(result.last_output_ms, 14000);
  assert.equal(clock, 17000);
});

test("await reply fails explicitly when no new playback arrives or speech never settles", async () => {
  let clock = 10000;
  const options = {quietMs: 3000, timeoutMs: 1000, now: () => clock,
    pause: async ms => { clock += ms; }};
  await assert.rejects(awaitReplyAfterCaller(() => ({lastOutputEpoch: 9000}), 10000, options), /without new playback/);
  clock = 10000;
  await assert.rejects(awaitReplyAfterCaller(() => ({lastOutputEpoch: clock}), 9999, options), /before playback became quiet/);
  await assert.rejects(awaitReplyAfterCaller(() => ({}), undefined, options), /preceding caller end/);
});

test("minimum observation window does not advance after only an early backchannel", async () => {
  let clock = 10000;
  const activity = () => ({lastOutputEpoch: clock < 10500 ? 9000 : clock < 16000 ? 10500 : 16000});
  const result = await awaitReplyAfterCaller(activity, 10000, {
    quietMs: 3000, minimumObservationMs: 8000, timeoutMs: 30000,
    now: () => clock, pause: async ms => { clock += ms; },
  });
  assert.equal(result.last_output_ms, 16000);
  assert.equal(result.minimum_observation_ms, 8000);
  assert.equal(clock, 19000);
  await assert.rejects(awaitReplyAfterCaller(activity, 10000, {
    minimumObservationMs: 30000, timeoutMs: 30000,
  }), /window must fit/);
});
