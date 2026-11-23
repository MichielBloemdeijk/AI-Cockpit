# Camera and photos for apps

Status: stages 1-6 **built** (see "Built"); the new phone app is not published yet
and the acceptance (stage 7) is open. Owner decisions at the end. Follows
[19 Workers that keep going](19-workers-that-keep-going.md) and the
[vision](../VISION.md): "modular add-ons that Jarvis builds and maintains" on a
shared platform, and "show, don't just tell". The first user is the food
tracker (`C:\Users\Sander\Documents\ChatGPT\Food&Health\Food tracker build guide.md`):
barcode scanning, pack photos and photos of meals.

## Goal

An app Jarvis builds can scan a barcode, take a photo and let the owner pick
a photo or file, on the phone and on the PC, with one platform service that
every app uses the same way. Jarvis can build, test and ship apps that use it,
and can change the service itself (including the Android app) without the
owner.

## Where it stands today

| Piece | Today |
|---|---|
| App frame | `frontend/app/apps/[slug]/page.tsx`: `<iframe sandbox="allow-scripts allow-forms allow-popups allow-modals">`, no `allow` attribute; the host CSP (`app_platform/hosting.py`) sandboxes it again, so the app has an opaque origin and `connect-src 'none'` |
| Bridge | `app_platform/sdk/cockpit-app.js` posts requests to the Cockpit page (`frontend/lib/app-platform.ts`): data, files (`files.put` takes a Blob), functions, workflows. No device methods |
| Phone | `JarvisWebViewActivity.kt` loads the Cockpit page in a WebView; `onPermissionRequest` denies everything (voice belongs to the native service); no `onShowFileChooser`, so `<input type="file">` does nothing; the manifest has no `CAMERA` permission |
| Images | `img-src 'self' data: blob:`: an app can't show an Open Food Facts thumbnail without storing it first |
| Shipping Android changes | `android/scripts/publish-update.py` builds the signed APK and publishes it to the phone's update channel (`services/android_updates.py`); phones install it themselves. `change_core` doesn't know about it: its deploy covers backend and frontend only |
| App checks | `app_platform/check/harness.mjs` runs the app in the same sandboxed frame in headless Chromium; no camera |

## Design: the Cockpit page owns the camera

**Chosen (proposed): a platform service on the bridge.** The app asks; the
Cockpit page (a normal, trusted origin) opens its own camera or picker sheet,
does the work and returns the result:

- `cockpit.device.scanBarcode({formats?})` → `{code, format}` or `null` when
  cancelled. The sheet shows the camera with a scan frame, a torch toggle and
  "Type the code" for a damaged label.
- `cockpit.device.takePhoto({facing?, maxSide?})` → a JPEG `Blob` (resized,
  default longest side 1600 px), or `null`.
- `cockpit.device.pickFiles({accept?, multiple?})` → `File[]` (gallery,
  camera or files on the phone; the file dialog on the PC).

The app then stores what it wants with `cockpit.files.put`.

**Rejected: giving the frame the camera directly** (`allow="camera"` on the
iframe and in the WebView). Permission handling for an opaque-origin sandboxed
frame is unreliable across Chrome and WebView, every app would re-implement
scanning, and the app checks would need a real camera path per app. Through the
bridge, one tested implementation serves every app, the grant is enforced in
one place, and the app frame keeps its sandbox.

**Decoding:** a pinned `zxing-wasm` bundled with the frontend, everywhere.
`BarcodeDetector` was the first choice, but the emulator's WebView lists every
format and then reads nothing, without an error to fall back on. EAN-13, EAN-8, UPC-A/E and QR first.

## Workstreams

### A. Grant

The manifest declares what an app may use: `"grants": {"device": ["camera",
"files"]}`. `camera` covers `scanBarcode` and `takePhoto`, `files` covers
`pickFiles`. The Cockpit page refuses a device call the app didn't declare,
like the data and file APIs do. App status and Settings show the grant.

### B. The camera and picker sheets (frontend)

1. `frontend/lib/app-platform.ts` handles `device.*` requests: checks the
   grant, opens the sheet, resolves with the result or `null`.
2. A `DeviceSheet` component: full-screen camera (`getUserMedia`, back camera
   first), scan loop with the decoder, photo capture to a canvas and JPEG,
   cancel; "Type the code" field; a picker via a hidden `<input type="file">`.
3. One request at a time; the sheet closes when the app frame goes away.
4. The PC uses the same path (webcam, file dialog).

### C. The phone (Android)

1. `CAMERA` permission in the manifest; ask at the first device request, with
   the plain reason ("so apps can scan barcodes and take photos").
2. `onPermissionRequest`: grant `VIDEO_CAPTURE` only for the Jarvis origin,
   and only when the Android permission is granted; everything else (audio)
   stays denied, so voice stays with the native service.
3. `onShowFileChooser`: the system picker (photos, files, and the camera when
   the input asks for capture) through an `ActivityResult` contract.
4. Publish the new APK (workstream E); phones install it themselves.

### D. Jarvis knows how to build with it

1. The app platform's builder instructions and the Recipes README gain the
   device API, with one short example (scan, then look up, then store).
2. The app check harness answers `device.*` from fixtures in the package's
   `tests/ui.json` (`{"device": {"scanBarcode": {"code": "8710400..."}}}`), so
   an app's own flow is tested headless without a camera. The sheet itself is
   tested once in the frontend (below), not per app.
3. Worker context: the `docs/jarvis-tasks` map already points workers at the
   platform docs; the API goes in `13-app-platform.md`.

### E. Jarvis can ship Android changes

1. `change_core` gets an Android step: when the change touches `android/`, the
   worker runs the Android unit tests and the emulator check, and after the
   merge runs `publish-update.py` (signed APK to the update channel), the same
   as the backend deploy. Owner decision 2.
2. The healer treats a failed Android build like a failed deploy: an `owned`
   incident on the task.

### F. Product images (small, optional)

Allow `img-src` for the hosts in an app's `grants.network` (for the food
tracker: `images.openfoodfacts.org`), so an app can show a thumbnail by URL
without storing it first. Owner decision 3.

## Stages

| Stage | What | Size |
|---|---|---|
| 1 | Spike: `getUserMedia`, `BarcodeDetector` and the file chooser in the Android WebView on the emulator (virtual camera scene with a barcode image); decides whether `zxing-wasm` is needed there | small |
| 2 | A and B: grant, bridge, sheets, decoder | medium |
| 3 | C: Android permission, WebView grant, file chooser | small |
| 4 | D: harness fixtures, builder instructions, docs | small |
| 5 | E: Android step in `change_core`, publish | medium |
| 6 | F (if approved) | small |
| 7 | Acceptance | below |

## Built (2026-11-22/23)

- **A, B, D, F:** `grants.device`, `frontend/lib/device.ts`,
  `frontend/components/DeviceSheet.tsx`, the SDK's device calls, check fixtures,
  builder instructions, and images from an app's network hosts.
- **C:** camera permission, `WebDevicePolicy` (the camera for the Jarvis origin
  only, never the microphone) and the file chooser.
- **E:** `core_android` (check, publish). Tested with the Android steps mocked;
  no live check or publish through it yet.

Checked with Chromium's fake camera (scan, typed code, cancel, photo, pick) and
on the API 37 emulator, with a disposable backend on localhost (a secure
origin): the permission prompt and grant, an EAN-13 scan, a photo, cancelling
the system picker and picking a photo. Emulator findings, fixed: the WebView's
own barcode reader (above), a sheet that stayed open after cancelling the
picker, and a video placeholder before the camera started.

The emulator can't reach the running Jarvis: it doesn't resolve Tailscale names,
and the Secure session cookie isn't stored for http://localhost. Not checked: a
real phone camera (focus, light, small or curved labels).

## Testing

- **Offline:** grant checks (a device call without the grant is refused);
  bridge request/response shapes; harness fixtures answer `device.*`; manifest
  validation of `device` grants; CSP built from network grants (F).
- **Frontend:** Vitest for the sheet's state; Playwright with Chromium's fake
  camera (`--use-fake-device-for-media-stream`,
  `--use-file-for-fake-video-capture` with a barcode clip) scans a known EAN
  and takes a photo end to end through a test app.
- **Android:** unit tests for the permission decision (camera granted for the
  Jarvis origin only, audio never); the emulator with a barcode in the virtual
  scene for scan, photo and picker. The emulator needs re-pairing first (open
  since plan 17).
- **Not autonomously testable:** the real phone camera and the owner's own
  products. One short owner check after the release: scan two items, take one
  photo, pick one photo.

## Acceptance

1. **Jarvis builds a scanner app on its own:** "Build me a pantry app: scan a
   product's barcode, look it up on Open Food Facts, keep a list with a photo
   per item." Through `build_app`, no owner step; its checks use fixtures.
2. **It works on the emulator:** scan the virtual-scene barcode, see the
   product, add a photo from the camera and one from the picker.
3. **Jarvis changes the service itself:** a `change_core` task that adds a
   barcode format, with the Android step, publishes the APK and the emulator
   picks up the update.
4. **The owner's phone check** (the short check above).

After that, the food tracker build is the real test.

## Owner decisions (2026-11-22, all approved as proposed)

1. **Design:** the Cockpit page owns the camera and picker through the bridge
   (recommended), rather than giving app frames the camera directly.
2. **Android publishing without asking:** may `change_core` build and publish
   a new phone app on its own after its tests and the emulator check pass, as
   core deploys already do? Proposed: yes; a bad APK can be fixed by the next
   publish, but the phone can't roll back by itself, so the emulator check is
   required first.
3. **Images by URL from an app's granted hosts** (F): proposed yes.
4. **Your phone check:** one short check after the release (scan two items,
   take one photo, pick one photo); everything else is tested on the emulator.
