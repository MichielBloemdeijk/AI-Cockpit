/** Input-recognition sanity checks, independent from behavioral evaluation. */
export function inputUnderstood(scenario, text, targetTaskIds) {
  if (scenario.recognition_patterns !== undefined) {
    return Array.isArray(scenario.recognition_patterns) && scenario.recognition_patterns.length > 0
      && scenario.recognition_patterns.every(pattern => typeof pattern === "string" && pattern.trim()
        && new RegExp(pattern, "i").test(text));
  }
  let understood = /hello[\s-]+world/i.test(text) && targetTaskIds.length > 0;
  if (scenario.expectation === "required") understood &&= /tell.{0,60}(when|once)|let.{0,30}know|notify/i.test(text);
  if (scenario.expectation === "forbidden") understood &&= /quiet|silence|silent|do not announce/i.test(text);
  return understood;
}

/** Wait for fresh audio after the caller, then for it to stop for quietMs.
 * A timeout is a failed fixture, never evidence that the response completed.
 * A minimum observation window prevents a brief acknowledgement immediately
 * after the caller from advancing the script before a slower substantive reply.
 * Silence and timing cannot establish semantic completion: inspect playback.
 * Clock and sleep are injectable so the timing contract is testable offline.
 */
export async function awaitReplyAfterCaller(readActivity, callerEndMs, {
  quietMs = 3000, timeoutMs = 30000, minimumObservationMs = 0, now = Date.now,
  pause = ms => new Promise(resolve => setTimeout(resolve, ms)),
} = {}) {
  if (!Number.isFinite(callerEndMs) || callerEndMs <= 0) throw new Error("await_reply needs a preceding caller end");
  if (!Number.isFinite(minimumObservationMs) || minimumObservationMs < 0 || minimumObservationMs >= timeoutMs)
    throw new Error("await_reply observation window must fit within its timeout");
  const start = now();
  let lastOutput = 0;
  while (now() - start < timeoutMs) {
    const activity = await readActivity();
    lastOutput = Math.max(lastOutput, activity.lastOutputEpoch || 0);
    if (lastOutput > callerEndMs && !activity.speaking && now() - lastOutput >= quietMs
        && now() - callerEndMs >= minimumObservationMs) {
      return { caller_end_ms: callerEndMs, last_output_ms: lastOutput,
        quiet_ms: quietMs, minimum_observation_ms: minimumObservationMs, waited_ms: now() - start };
    }
    await pause(Math.min(100, Math.max(0, timeoutMs - (now() - start))));
  }
  throw new Error(lastOutput > callerEndMs
    ? "await_reply timed out before playback became quiet"
    : "await_reply timed out without new playback after caller end");
}
