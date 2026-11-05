# Acknowledgment handoff integration — 5 November 2026

Scope approved by the owner: merge the acknowledgment fix, treating GPT-Live's occasional failure to delegate a heard request as a separate intake issue. That issue was observed before the backend ran; it is not established as a regression caused by this fix. This change does not add transcript-triggered admission, a fallback router, a new model, word filters or audio suppression.

## Runtime change

The normal openai_live singleton now uses ClientDelegatingLiveAdapter. The tested application-owned Responses continuation is a production service, not a selftest monkey-patch. It uses the existing configured backend model, tool catalog, coordinator, authority/generation checks and durable action identity.

An explicit finish_delegation decision separates verified successful receipts from substantive answers, necessary questions and unresolved failures. Successful receipts do not become another Live conversational stimulus. Private empty bookkeeping and explicitly suppressed outcomes also remain in backend context; requested and useful discretionary updates retain the existing delivery path. Delivery submission is not marked as heard.

The supporting image, complete-history, consumed-context and request-scoping repairs are included to preserve existing capabilities. Snapshot freshness prevents an independent later request from being misread as an amendment to an earlier one. Tool results exclude internal admission timing metadata, matching the managed transport. Private history is bounded to 24 complete exchanges and scoped to the configured database directory. Close cancels outstanding work and drops old transport context; confirmed history remains durable across replacement sessions and backend restart.

Only short acknowledgment guidance is added to the existing spoken prompt. The broader experimental personality charter, roleplay research and example conversations are not merged. No task worker, queue or GPT-Live delegation-trigger policy is replaced. The provider-managed base transport remains available for controlled comparisons; the normal application uses the client subclass.

The selftest observer records the normal runtime loop; the manual-review option, complete client-settle tracking, provider-error detection and authenticated teardown make the integration check reviewable. These are test facilities, not runtime personality scoring. The Android harness receives the same completion tracking and clock/pairing repairs; Android application code is unchanged.

## Evidence

Prior manual comparison: the managed control had six clear duplicate acknowledgments in eight requests; one further response was a long recap and one had incomplete input transcription. The earlier quiet candidate admitted eight of eight work requests with no duplicate admission acknowledgments. Later required-decision testing exposed and repaired an ambiguous plain-text backend exit and a max_messages failure caused by an inconsistent reply protocol. The final protocol candidate admitted five of six tasks, with the remaining task never delegated by Live; no second admission receipts were spoken. These small samples are descriptive, not a statistical guarantee of silence or perfect style.

The request-intake failure and occasional unnecessary greeting/recap remain known limitations. They are not concealed by the acknowledgment count and are not claimed fixed here. Actual document, research and code quality were not tested by fixture workers. Physical-device testing remains deferred.

## Integration validation

The integration regression suite passed 170 network-blocked backend tests, covering the real guarded gateway, existing managed transport, current default client runtime, images, request corrections, notification preferences, lifecycle, stored history and generation fencing. Nine JavaScript driver tests pass; driver syntax, Ruff and the configured Pyright gate pass. The final adapter cleanup also passed a focused 72-test rerun covering the client and managed transport paths; this overlaps the broader count.

Integration also caught a session-control edge: when end_voice_session closes its own client job, transport cleanup must exclude that job from the cancellation/gather list. Once the control has closed the session, the loop exits without waiting for a result that is intentionally never returned. A real guarded-gateway end-session regression covers this; no extra provider request was needed.

## One targeted live integration check

The normal runtime, with no experimental mode installed, accepted the workshop-outline task and the noise-research report as separate queued tasks. Notification preferences were discretionary for the outline and requested for the report. Both finish_delegation receipts stayed private; no receipt-triggered confirmation was spoken. Workers were fixtures, so actual artifact quality is not assessed.

Manual wording review: generated “Sure” at 18.33 seconds precedes the first dispatch (22.72 s) and quiet finish (26.57 s). “Mm” and “Okay” at 39.71/41.33 s occur after the second spoken request and before its dispatch (45.24 s) and quiet finish (52.58 s). There is an extra brief backchannel before that second acknowledgment; this is not a second successful-admission receipt, but it prevents claiming exactly one utterance per request. The recorded voiced intervals align with those three utterances, with no later voiced interval after either finish receipt. Independent Whisper transcription recognized only “Mmm”; it omitted the very short “Sure” and “Okay”, so the exact wording of those two relies on the provider transcript plus recorded audio intervals, not independent ASR confirmation. Complete capture, playback and clock checks passed.

All semantic and wording judgments above are manual. There is no script or reviewer model assigning a personality verdict. Structural checks and usage sums are automated. The existing request-intake issue is explicitly outside this scoped merge, rather than silently counted as fixed.

Pilot spending: one Live connection, 53 seconds of confirmed final usage; four backend Responses requests, 22,221 input tokens (15,274 cached) and 421 output tokens; one five-second transcription. Zero evaluation-grader requests. Monetary cost is unavailable. The session.closed event and authenticated local cleanup confirm the pilot was closed. No additional full corpus or model sweep was run for the merge.

The earlier comparison and Android evidence are retained in the separate personality worktree. This pilot specifically checks production integration; Android application code has not changed, and no new physical-device acceptance is claimed. The post-pilot session-control fix is exercised offline; it does not alter the successful-admission path observed in this pilot.

Representative evidence is retained in [acknowledgment-merge-evidence-2026-11-05](acknowledgment-merge-evidence-2026-11-05). Raw audio, full events and diagnostics remain in the integration worktree’s data/selftest/acknowledgment-merge-pilot-20261105 folder.
