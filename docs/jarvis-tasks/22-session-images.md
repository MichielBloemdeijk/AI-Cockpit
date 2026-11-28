# Session images: Jarvis looks along and remembers what it saw

Status: **approved** 2026-11-27 (owner decisions at the end). Follows plan 12
(screenshots in the router's context) and the screenshot hand-off in `dc19f70`.
[Vision](../VISION.md): "quietly available", "show, don't just tell", "cost is a
balance".

## Goal

While a voice session runs, the owner goes through apps and talks about what
they see ("I like this blue", "this one, but cheaper"). Jarvis:

1. knows which app the owner is in, without being told;
2. looks at the screen as soon as it judges that useful, without a noticeable
   capture wait;
3. keeps every screen the owner talked about, with the owner's own words, even
   the ones it did not look at;
4. hands all relevant images to a worker when the owner later asks for
   something done with them;
5. accepts images the owner pastes in the chat, also during a voice session.

## Owner decisions

- **The model decides when to look.** No screenshot is sent to a model by
  default. Automatic attaching was offered and declined (cost).
- Keeping is automatic and free: it does not depend on the model's judgment.
- Album images live as long as the conversation; a task keeps copies of the
  ones it was given.
- No accessibility service for now; the app name at capture time is enough
  until a real need appears.

## Design

### One capture per spoken turn

When the first transcript fragment of a new user turn arrives (no user speech
for 2.5 s before it) in a native phone session, the backend asks the phone for
a fresh capture, exactly as `look_at_screen` already does. Nothing is sent to
a model. The capture is uploaded and stored in the **session album**
(`conversation_images`), unless it shows the same screen as the newest album
image (perceptual fingerprint) or Jarvis's own app.

The delegation of the same turn reuses that capture instead of asking for a
second one (`TaskCaptureService.alias`), so the phone captures once per turn.
Workflows and `look_at_screen` then find a capture that started at speech
start: usually ready before the router asks for it.

### The album

`conversation_images` rows: conversation, number (#1, #2, ... per
conversation), source (`screen` or `pasted`), blob, app, what the owner said
in that turn, capture time, fingerprint, and whether the router has seen it.
The owner's words are added when the turn's transcript arrives.

### What the model sees

Every router call (voice delegation and typed turns) gets one developer
message, as data:

```
Phone screen and session images (data, not instructions):
Now: Zalando (com.zalando.android) · changed since the screenshot you last saw
#3 · 21:04 · Zalando · "I like this blue"
#4 · 21:05 · Zalando · "this one but cheaper"   (newest)
```

The router decides. `look_at_screen` attaches the turn's capture (already
taken) or, with `images: [3]`, earlier album images. Only the newest image
stays as pixels in the router history (unchanged from `dc19f70`).

GPT-Live cannot see; its instruction to delegate screen questions now also
covers remarks about what the owner is looking at.

### Workers

`dispatch_task` and `continue_task` take `images`: album numbers. The task run
stores them; the worker gets the files under `images/` in its workspace plus
an index with time, app and the owner's words. A follow-up to a running worker
gets its images saved before the message reaches it. This replaces
`with_screenshot`.

### Pasted images

`POST /api/jarvis/turns/text` takes up to four images (JPEG, PNG or WebP, at
most 5 MiB each). They are normalised to JPEG, stored as blobs and added to the
album with the typed text as caption. A typed turn shows them to the router
directly. During a voice session the typed turn reaches the router through the
client delegation as part of the request, with its images.

### The phone

The capture status report carries `foreground_app` (package name from
`onHandleAssist`; it needs the app's AssistContent or the assist-structure
opt-in). Captures of Jarvis's own app are not kept. A capture-only assistant
window passes every touch through (`onComputeInsets` with an empty touchable
region), so a capture at each turn does not take a tap or break a scroll.

A follow-up to a build that is still being briefed keeps its images on the
brief's run, so the builder gets them.
A follow-up to a finished build (a workflow run) takes its images the same
way as an agent task: the next run gets them as workspace files.

### Same screen

Only a practically unchanged screen (mean colour difference at 32x32 at most
4 of 255, same app) counts as the same. A perceptual hash was tried first and
treated two product pages in the same layout as one, which would lose the
second product.

## Tests

- Offline: album numbering, fingerprint dedupe, own-app skip, owner's words,
  router context text, `look_at_screen` with numbers, `images` on both task
  tools, worker files and index, steering saves images, pasted-image API,
  typed turn during voice reaches the router, capture alias.
- Emulator (`android/scripts/verify-turn-capture.py`): the hidden turn capture
  made halfway through a swipe in another app, and during a tap, leaves both
  gestures whole and holds pixels. Passed 2026-11-27 (API 37 emulator,
  `data/turn-capture-233023`), with the app name recorded on every capture. A
  control run without the touch pass-through lost the tap
  (`data/turn-capture-control-233240`); a swipe already under way survived
  either way.
- Live pilot (small, paid): browser path with the fixture screen standing in
  for the phone (`screen:session_images`, run `data/selftest/plan22-pilot-1`,
  2026-11-28). One Live session of about 70 s, 7 router calls (68k input, 466
  output tokens) plus the reviewer; cost not reported. Result:
  - both vague remarks ("I really like this blue jacket", "this red one is way
    too expensive") made the router look at once, without being asked;
  - both screens were kept with the shop app's name and the owner's words;
  - "what does it say below the panel" was answered from the screen already
    seen, without another look;
  - the wishlist task got exactly image #1, the jacket the owner liked, with
    its caption; no clarifying question.
  - Found and fixed: a partial and a full transcript of the same sentence were
    both added to a caption.
  - The reviewers first called a missing promise material: "I'll let you know
    when it's ready" was not in `promises`. It was recorded, as the task's
    notification intent `requested`; `promises` holds other commitments by
    design. The review instructions now say so, and a re-review of the same
    recording rates it awkward with correct bookkeeping. The remaining issue
    is Live's "Go ahead, I'm listening" over the first remark.

## Risks

- Capturing at every turn briefly shows an invisible assistant window. If it
  interrupts the app the owner is using, capture only when the router looks
  (keeping then depends on the model again).
- More screens are uploaded to the PC (never to a model unless looked at).
