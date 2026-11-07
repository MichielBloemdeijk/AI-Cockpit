# Visual pages: results Jarvis shows and changes with the owner

Status: **implemented** 2026-11-06, extended 2026-11-07 with text pages, which replaced
the Documents app (see [Text pages](#text-pages-and-change-speed-2026-11-07)). Follows the [vision](../VISION.md) principles "show,
don't just tell", "modular add-ons that Jarvis builds and maintains" and "simple
first, migrate when needed". Builds on the [app platform](13-app-platform.md).

## Owners

- Code: `backend/apps/pages/`, `backend/app/services/pages/`, `backend/app/services/jarvis/phone_display.py`, `backend/app/services/jarvis/tool_catalog.py`, `backend/app/services/results/`
- Android: `android/app/src/main/java/nl/sander/aicockpit/jarvis/web/PhoneDisplay.kt`, `android/app/src/main/java/nl/sander/aicockpit/jarvis/data/CockpitApi.kt`
- Tests: `backend/tests/test_pages.py`, `backend/tests/test_phone_display.py`, `android/scripts/verify-show-on-phone.py`, `android/scripts/verify-pages.py`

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
  `opened` comes from `JarvisWebViewActivity` when it actually starts, because
  `startActivity` can be blocked without an exception.
- `PhoneDisplay` posts the notification when the activity has not arrived after
  3 seconds, and reports `notified`.
- `open_path` waits up to 6 seconds for that status, which also covers a phone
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

Recipes stay a structured format for results with a fixed shape. A page with no storage works for interactive things like a small game. A page
that needs saved data or background work is promoted to an app with `build_app`.

**Direct generation.** A page is made by one call to a fast model (`PAGES_MODEL`)
through `services/pages/`, not by a queued agent task, because `build_app` and the
task worker are too slow to feel like a conversation. The call runs inside the
voice tool. Delegations run one at a time, so a change said straight after a request
applies to the finished page. The cost is that other requests wait for it.

- `create_page(brief)` writes a page from what the conversation already knows.
- `change_page(instruction, page_reference?)` targets the page last opened by
  default. The model returns search-and-replace edits. If any doesn't match
  exactly once, it rewrites the page once. Changes to one page run in order.
- `show_page(page_reference?, delivery?)` opens a page again or sends its link,
  because a page from `create_page` has no task for `show_on_phone` to use.
- The system prompt carries a small shared style kit, for a consistent look and
  less output.
- Every revision is kept in a `page_version` collection, so "undo that" works.

**When research is needed.** `dispatch_task` runs as today, with a new
`format: page | document` on the result request, defaulting to `page`. The worker
gathers the facts and ends with its result text. Publishing then calls the same
generator before the publishing transaction, in the worker's own run. `document`,
a result over 12,000 characters, an update to a text page and a failed generation
all publish a text page, so a task's result kind never changes partway. A follow-up that needs new information goes through
`continue_task`; one that doesn't uses `change_page`.

**Seeing changes live.** While visible, the Pages UI keeps a request waiting on the
server (`cockpit.data.get` with `unlessRevision` and `waitSeconds`), which answers the
moment the record is saved. A new revision renders in a second frame and swaps in,
keeping the scroll position. A write from the task worker's process ends no wait, so
it shows within two seconds, when the UI asks again. `page_status` shows "Changing…"
while a change runs.

**Choosing a page or speech.** Router policy: speak when a sentence or two is
enough; use a page when there is something to look at or keep, or when the owner
asks to see it. Jarvis opens the page when the owner asked for it in this
conversation and the phone is unlocked. Otherwise it sends the link. A task's page
opens when its result is reported in the conversation that asked for it
(`open_finished_pages`). Success is quiet: the page is the answer. Failure is always
spoken.

**Errors.** The page frame reports script errors to the Pages UI, which stores them
as a `page_issue` for the next change to fix. They are not app errors, because those
start an automatic paid repair of the Pages app itself. The full headless check is
too slow for edits, so generated pages skip it.

### Decisions and limits

- Links work on the owner's own Tailscale devices; opening one outside the Jarvis
  app needs a login. Public sharing is out of scope.
- Pages have no network access, as for all apps, so everything is embedded in
  the HTML. Outside images (a club crest) would need a wider `img-src` for this
  app. Add that when a real page needs it.
- Storage inside a page (`localStorage`) is unavailable in the sandbox.

## Model pilot (2026-11-06)

Five fixed requests (formation, comparison, chart, schedule, memory game), each with
one follow-up edit, on three models. All 15 pages and 15 changes rendered in Chromium
at 390 px under the app CSP with no console errors, sideways scrolling or external
resources.

| Model | Create, average | Edit, average | Output tokens per create / edit |
|---|---|---|---|
| `gpt-5.6-luna` | 9.8 s | 4.1 s | 2182 / 539 |
| `gpt-6-luna` | 7.8 s | 3.0 s | 2183 / 609 |
| `gpt-6.1-terra` | 10.4 s | 2.7 s | 1532 / 258 |

`gpt-6.1-terra` is the default. On the formation edit it changed all eleven players
consistently, where `gpt-6-luna` changed two and left them covering their neighbours,
and `gpt-5.6-luna` let names spill out of their circles. Prices were not compared.
Edits to the game needed the rewrite on all three models, at 8 to 11 seconds.

## Text pages and change speed (2026-11-07)

The owner's priorities: first how fast a page changes on request, then flexibility.
Documents was little used and overlapped with Pages, so it became a kind of page.

**Two kinds of page, one app.** A page holds `html` (a visual page, as above) or a
Markdown `body` with optional `sources` (a text page, shown exactly as written, with
no model call). A fenced `page-html` block in a body holds HTML or SVG, so a text page
can contain a chart. The Pages UI renders the Markdown into a document that is never
shown, then opens it in the same frame as a visual page. `research_screen` and
`screen_document` moved here and publish text pages.

**Changing a page**, from fast to slow:

1. Small edits, without reasoning effort. A find may ignore whitespace differences and
   may apply to every match.
2. On a text page, one edit can replace a whole section by its heading, so the model
   writes only the new section. An edit that misses is tried once more, with the reason.
3. A new design of a short page: a rewrite, while the owner waits.
4. A new design of a page over 16,000 characters runs in the background, because
   a conversation should not wait longer than about 30 seconds. A text page goes
   section by section, four at a time, and fills in as it goes, with each section
   given a share of the room left on the page. A section over 12,000 characters, and
   the opening under the title, stay as text. Undo stops it and returns to the
   page as it was. It is not durable: a restart leaves the sections finished so far.

### Measurements

Real `gpt-6.1-terra` calls, model time only, except the display row.

| Change | Before | After |
|---|---|---|
| Small edit, 13,000-character visual page | 2.5 to 5.3 s | 1.9 to 2.6 s |
| Page shows the saved change | Up to 1 s more | Under 0.2 s |
| Small edit, text page of 15,000 to 180,000 characters | Not possible | 1.7 to 2.6 s |
| One section rewritten | Often a full rewrite | 3.1 s |
| Chart added to a text page | Not possible | 6.5 s |
| Redesign of a 30,000-character page, 44 sections | Failed | 115 s, 160,000 characters |

Removing the title and summary from edit replies and turning off reasoning made the
difference. The formation edit that separated the models in the pilot stayed correct
at no reasoning effort: all players moved consistently.

Designing a whole result took 17 s at 6,000 characters, 36 s at 12,000 and 64 s at
25,000. At 25,000 the page came out shorter than the text, so the model was condensing.
That is why 12,000 is the limit for designing a result.

Without a size budget a section grew about eightfold and the same redesign came to
252,000 characters, over the limit. Blocks scroll inside themselves, so one too wide
for the phone cannot push the page sideways.

### Limits

| Limit | Value |
|---|---|
| Page size, either kind | 200,000 characters |
| Whole new design while the owner waits | 16,000 characters |
| Result designed by the model | 12,000 characters |
| Section designed in a redesign | 12,000 characters |
| One model reply | 16,000 tokens, 80 s |
| Earlier versions kept | 20 per page |

## Build order

All steps are done.

1. **Phase 0.** Fixes 0.1 to 0.4 and a new APK.
2. **Model pilot.** Above.
3. **Pages app and generator.** The package, `services/pages/`, `create_page`,
   `change_page`, `show_page` and undo.
4. **Live changes and delivery.** Revision polling, the frame swap and the opening
   rule, accepted by `verify-pages.py`.
5. **Default to pages.** Router policy, `format` on results and publishing through
   the generator.
6. **Recipes and Documents check.** A routing check of real phrases on the real
   router sends recipes to their workflow, documents to `format: document`, an app
   with saved data to `build_app`, a game or overview to `create_page`, current
   facts to `dispatch_task` and a plain question to speech.

## Open questions

- Whether a page should open first and fill in while it generates. Add this if
  the measured time to page feels too long.
