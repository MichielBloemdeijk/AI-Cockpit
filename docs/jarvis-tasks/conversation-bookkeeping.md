# Natural updates and conversation bookkeeping

Jarvis keeps two kinds of memory about task updates:

- **What the user asked for.** Each task has a durable notification preference
  (`requested`, `discretionary` or `suppressed`, with a reason and revision) in the
  task event history. Live saves it through the normal admission and
  update-policy tools. Requested outcomes reach Live as commentary, so Live is
  prompted to speak, once. Other outcomes arrive as quiet thinking context. Live
  decides wording and timing. There is no forced speech and no timed retry.
- **What Jarvis actually told the user.** A background conversation observer, the
  "bookkeeper", reads the dialogue (transcript fragments from both sides) plus
  client playback evidence. It decides per outcome whether it was communicated:
  complete, partial, none, possibly_unheard or uncertain, and whether the user
  acknowledged it. A finding that Jarvis said it is validated against result
  identity, staleness and client playback, then sets `said_at` (and
  `acknowledged_at` if the user reacted). Said is durable and closes the item
  (`handled_by=conversation_observer`), acknowledged or not, and supersedes any
  queued away notification. Later assessments cannot undo it. Uncertain
  communication stays pending. It is shown to Live as a fact, not as an order to
  repeat.

## When Jarvis brings something up

Like a personal assistant, Jarvis says a thing once, when it fits:

- **Listen first.** Anything that came in before this conversation waits until
  the user has spoken and there are 8 s of quiet (`OPENING_SILENCE`). Only urgent
  items open a conversation: a failure or interruption of a high-importance task.
- **Requested results** get one spoken-update prompt, ever, across all
  conversations (`commentary_attempted_at`).
- **Results nobody asked for** are offered once if they finish during a quiet
  conversation. From an earlier conversation they stay in the notes, for Live to
  mention only if they bear on what the user is doing.
- **Said is said.** Silence, moving on or talking over it leaves it told. It comes
  back at most once (`reoffered_at`), and only when the user asked to hear it again
  or later, Jarvis was cut off before the point came across, or it is urgent and
  the user never reacted. That last case is why said and acknowledged are separate.
- **Unchanged notes are not re-sent.** Live treats any append as a cue to speak.

## Owners

- Code: `backend/app/services/jarvis/observer.py` (what the user heard), `notes.py` and `task_updates.py` (what Live is told), `backend/app/services/updates/presentations.py` (task facts and their state)
- Tests (`backend/tests/`): `test_conversation_observer.py`, `test_assistant_notes.py`, `test_task_attention.py`, `test_notification_context_floors.py`
- Free diagnosis first: `uv run python -m app.selftest doctor` ([self-testing](self-testing.md))

## Jarvis notes

With the observer enabled, Live gets one readable notes view instead of JSON
checklists. It is built by `app/services/jarvis/notes.py`, put into the
session instructions at start, and re-sent as quiet thinking context whenever it
changes. It has three sections:

- **Waiting for the user:** pending results with the user's wish (asked to be
  told, asked for silence, or no request), questions and reminders, and a
  one-time re-offer hint when one is owed.
- **You promised:** commitments Jarvis made in conversation ("I'll wait until
  you're done"). The bookkeeper records them from its `unrecorded_promise`
  findings and marks them kept once fulfilled. Unkept promises are dropped
  after the following conversation.
- **Already told them:** recently said or prompted results, so Jarvis does not
  bring them up again unless asked.

The spoken-update prompt uses plain words that name the task and the result. The
Live prompt asks for brief, self-contained updates at natural openings, kept
promises, and polite interruptions only for urgent matters.

Promises are tracked only while a task result or an open promise is in play;
general promises in unrelated small talk are not assessed (cost bound).

## How the bookkeeper judges communication

- **It waits for the user's reaction.** An update is assessed only after the
  user's next turn has ended, or after about 6 s of silence following it
  (30 s at most in continuous conversation). User speech that arrives during
  inference defers the commit to the next batch.
- **It judges whether Jarvis told them, not how it landed.** Conveying what came
  of the task is complete; it need not cover every detail the task asked for.
  Partial means cut off before the point came across. `possibly_unheard` is only
  for a user who says so (asks to wait, to hear it later or again, or what was
  said). It stays pending and Live sees that as a fact. A later status answer the
  user accepts counts as complete.
- **Validation is deterministic and narrow.** It checks result identity and
  staleness, ignores citations made before the outcome was known, and requires
  at least one cited utterance to be fully played by the client. Short telemetry
  holes are bridged only when the player position advanced through them. Android
  reports no usable playback for about the first 2 s of a track, so a result
  Jarvis was prompted to say also counts when only that telemetry is missing.
- **The model sees short handles** (`a1`, `u2`, `r1`) instead of UUIDs.
- **One malformed model answer fails only that assessment.** Provider and
  transport failures still stop the observer.

The L1 replay (`python -m app.selftest replay`) re-checks these rules against
the recorded real conversations with agreed truth listed in
`app/selftest/replay_labels.yaml` (private recordings; see
[self-testing](self-testing.md#replay-inputs)).

The observer is always on (default since 19 October 2026; the `off`/`shadow`
modes and model-reported acknowledgment were removed afterwards). It alone
records that results and reminders were communicated; Live reads Jarvis notes.
Questions close when the user answers them, and progress updates when a newer
update or the result supersedes them. Opening a push notification still handles
its exact update.

The observer uses `gpt-5.6-luna` with low reasoning, the priority tier and
structured output, and no tools. It never blocks voice or task control. It holds
no database transaction during inference. Its failures leave attention pending
and are shown at `/api/jarvis/live/observer`; there are no paid retries. Work and
evidence are durable in `conversation_observations`.

## History

The OpenAI Decisions integration (native transcript triggers for preference
detection and bookkeeping) was evaluated in October 2026 and removed: it showed no
benefit over the Responses observer and gives no transcript-independent delivery
proof. See the
[natural assistant comparison](reports/2026-10-18-natural-assistant-comparison.md)
and earlier reports for the evidence. The confirmation there stopped on an
interruption case, where the observer committed "handled" before seeing the
user's reaction. The follow-up design (reaction-aware bookkeeping, assistant
notes, promise tracking) is tracked in [self-testing](self-testing.md) and the
reports index.

Official interface references:
[transcripts and playback](https://developers.openai.com/api/docs/guides/live-conversations#transcript-deltas),
[thinking and commentary](https://developers.openai.com/api/docs/guides/live-migration#route-updates-and-corrections).
