# Visual pages: results Jarvis shows and changes with the owner

Status: **Phase 0 implemented**, Pages not built. Follows the [vision](../VISION.md) principles "show,
don't just tell", "modular add-ons that Jarvis builds and maintains" and "simple
first, migrate when needed". Builds on the [app platform](13-app-platform.md).

## Owners

- Code (planned): `backend/apps/pages/`, `backend/app/services/pages/`, `backend/app/services/jarvis/phone_display.py`, `backend/app/services/jarvis/tool_catalog.py`, `backend/app/services/results/`
- Android: `android/app/src/main/java/nl/sander/aicockpit/jarvis/web/PhoneDisplay.kt`, `android/app/src/main/java/nl/sander/aicockpit/jarvis/data/CockpitApi.kt`
- Tests (planned): `backend/tests/test_pages.py`, `backend/tests/test_phone_display.py`, `android/scripts/verify-show-on-phone.py`

## Goal

What the owner asks for arrives as a page they can see and use, unless a quick
spoken answer is all that's needed. Jarvis opens the page or sends a link. The
owner asks for a change and sees it happen while looking at the page.

## Why this first needs fixes

The Arsenal session of 2026-11-06 could not have delivered a page. Its failures
are the first part of this plan.

| Failure | Cause | Evidence |
|---|---|---|
| Nothing reached the phone | A clean end of the event stream (backend restart at 19:13) is never handled: `CockpitApi.liveEvents` has no `onClosed`, so `JarvisEventStream` waits forever | 4 device updates after the restart against 272 in the run before; no reconnect at cursor 270; 14 capture requests left pending. Not reproduced: the phone was not on adb |
| "I've opened it" when nothing opened | `phone_display.open_path` reports success once the event is queued | 11 display events, no app data requested |
| "Arsenal are top" kept repeating | The guard in `reserve_in_session` stops at the newest receipt, and every second receipt is a private notes update without `notification`; a false playback `gap` kept the update pending | Strict alternation in the session events. 0 of 14 "complete" verdicts passed the playback check; all 14 pass with the rule in step 0.2, replayed on the stored evidence |
| Caveats lost, formation invented | The task summary is the first line of the document (`agent_task_runtime.py:396`), so Live only had a title | The summary was `# Arsenal Starting XI: 4-2-3-1`; Live said 4-3-3 |
| A test task was announced | A smoke check of the running system got a normal presentation | "The READY check came back" |

## Phase 0: fixes

### 0.1 Reconnect the phone

- Add `onClosed` to `CockpitApi.liveEvents` so a clean end reconnects like a
  failure.
- Test in `LiveEventStreamClientTest`: a server that ends the stream cleanly gets
  a second connection.
- Publish a new APK. The phone needs one force-stop to pick it up.

### 0.2 Stop the repeat loop

- `reserve_in_session`: skip receipts without `notification` instead of stopping
  at them, so an announced outcome stays announced. Keep the one re-offer for
  `possibly_unheard`.
- `playback_support`: a `gap` report counts when the player advanced consistently
  with elapsed time and nothing was concealed.
- `PlaybackEvidence.kt`: set `gap` only for real loss: a lost report, a replaced
  track, or a player head that did not advance with time. A slow reporting timer
  is not a gap.
- `notes.py`: a "complete" verdict without playback proof reads as already told,
  not as still waiting. It is never "did not finish".
- Tests: the alternating receipts as a regression test, and a trimmed fixture of
  the real playback reports. Add a self-test scenario for a long conversation
  with one requested update, which must be spoken once.

### 0.3 Report delivery honestly

- The phone confirms what happened with a new status call:
  `POST /api/jarvis/display/{event_id}/status` with `opened` or `notified`.
  `opened` comes from `JarvisWebViewActivity` when it actually resumes, because
  `startActivity` can be blocked without an exception.
- `PhoneDisplay` posts the notification when the activity has not resumed after
  2 seconds, and reports `notified`.
- `open_path` waits up to 4 seconds for that status, which also covers a phone
  whose stream is down. Without it the tool fails. `client_delegation` already
  refuses a receipt after a failed operation, so the router must then speak the
  failure.
- Add `delivery: open | link` to `show_on_phone`. `link` sends a notification
  with the link and opens nothing. `open_app` gets the same honest result.
- Router policy: only claim what the tool result confirms. Never promise a
  delivery no tool offers. After a second identical delivery failure, say what is
  wrong instead of retrying.

### 0.4 Keep results truthful

- The task summary becomes plain text from the start of the body, without its
  heading, up to about 500 characters.
- Worker instructions: state anything you could not do at the top of the result.
- No presentations for tasks from `origin_surface: diagnostic`, the surface for
  smoke checks of the running system. (`test` is what the automated tests use, and
  they need presentations.)

### Phase 0 acceptance

- Unit and self-test suites pass; `verify-show-on-phone.py` passes on the
  emulator, including a backend restart in the middle.
- On the owner's phone (cannot be done autonomously): with the sheet hidden and
  another app in front, a page opens, or a notification arrives within 3 seconds
  and Jarvis says which. Android may block the background start here; the
  notification path covers that.

## Design

**One page per result.** A built-in app, Pages, holds a `page` collection:
`title`, `summary`, `html` (self-contained, at most 200 KiB) and optional
`sources`. Pages needs no special platform support and no new APK: its links use
the existing `/apps/pages?collection=page&key=…` form. Its UI shows the HTML in a
nested `srcdoc` frame with scripts allowed, inside the existing sandbox.

Recipes and Documents stay as structured formats for results with a fixed shape.
A page with no storage works for interactive things like a small game. A page
that needs saved data or background work is promoted to an app with `build_app`.

**Direct generation.** A page is made by one call to a fast model through
`services/pages/`, not by a queued agent task, because `build_app` and the task
worker are too slow to feel like a conversation.

- `create_page(brief)` writes a page from what the conversation already knows.
- `change_page(instruction, page_reference?)` targets the page on screen by
  default (`last_opened_result`). The model returns search-and-replace edits.
  If one doesn't match, it regenerates the page once. Changes to one page run in
  order.
- The system prompt carries a small shared style kit, for a consistent look and
  less output.
- Every revision is kept in a `page_version` collection, so "undo that" works.

**When research is needed.** `dispatch_task` runs as today, with a new
`format: page | document` on the result request, defaulting to `page`. The worker
gathers the facts and ends with its result text. Publishing then calls the same
generator inside the idempotent `task.result.publish@1` operation, so a retry
cannot create a second page. If generation fails, the result is published as a
Document and the summary says so. A follow-up that needs new information goes
through `continue_task`; one that doesn't uses `change_page`.

**Seeing changes live.** While visible, the Pages UI checks the record's revision
every second. A new revision renders in a second frame and swaps in, keeping the
scroll position. This needs no new SDK. A push channel can replace it if the
delay matters.

**Choosing a page or speech.** Router policy: speak when a sentence or two is
enough; use a page when there is something to look at or keep, or when the owner
asks to see it. Jarvis opens the page when the owner asked for it in this
conversation and the phone is unlocked. Otherwise it sends the link. Success is
quiet: the page is the answer. Failure is always spoken.

**Errors.** The page frame reports console errors to the Pages UI, which records
them as app errors. A page that throws on load gets one automatic regeneration.
The full headless check is too slow for edits, so generated pages skip it.

### Decisions and limits

- Links work on the owner's own Tailscale devices; opening one outside the Jarvis
  app needs a login. Public sharing is out of scope.
- Pages have no network access, as for all apps, so everything is embedded in
  the HTML. Outside images (a club crest) would need a wider `img-src` for this
  app. Add that when a real page needs it.
- Storage inside a page (`localStorage`) is unavailable in the sandbox.

## Build order

Each step ends in something usable and tested.

1. **Phase 0.** Fixes 0.1 to 0.4 and a new APK.
2. **Model pilot.** Local first: the prompt, the edit format and a mocked
   generator. Then a small paid pilot of two or three fast models on five fixed
   requests (a formation diagram, a comparison, a chart, a schedule, a small
   game), each with one follow-up edit. Measure time to page, edit time, cost
   and whether it renders without errors. The owner picks from screenshots.
3. **Pages app and generator.** The package, `services/pages/`, `create_page`,
   `change_page` and undo. Test: a mocked model creates, edits and undoes a page,
   and a failed edit falls back once.
4. **Live changes and delivery.** Revision polling, the frame swap and the opening
   rule. Test: an emulator script (`verify-pages.py`) opens a page, changes it
   without reloading the app, and sends a link.
5. **Default to pages.** Router policy, `format` on results and publishing through
   the generator. Test: the quiet-success self-test scenarios still pass, and a
   small live pilot replays the Arsenal request end to end.
6. **Recipes and Documents check.** Confirm the router still picks them when the
   shape fits, and update the app platform doc.

## Open questions

- Which model, from the pilot in step 2.
- Whether a page should open first and fill in while it generates. Add this if
  the measured time to page feels too long.
- Whether Documents should eventually become a page template rather than a
  separate app.
