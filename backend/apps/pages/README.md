# Pages

A built-in app: visual pages Jarvis makes for the owner and changes on request.
See [15-visual-pages](../../../docs/jarvis-tasks/15-visual-pages.md).

## What it does

- **List:** every page, newest first, with its summary and a search box.
- **Page:** the generated HTML in a sandboxed frame, full size. It can run
  scripts, so a page can be interactive, but it has no network or storage, and
  everything it needs is inside the HTML.
- **Live changes:** while a page is visible the app checks its revision every
  second. A new revision loads behind the current one and replaces it at the same
  scroll position.
- **Opening a page:** a notification, a link or Jarvis can open the app on one
  page. Opening a page calls `cockpit.viewing`, so Jarvis knows which one "this
  page" is.
- **Errors:** a script error in a page is stored as a `page_issue` for the next
  change to fix. It is not an app error, because those start an automatic repair
  of the Pages app itself.
- **Delete:** removes a page after a confirmation.

## Package

- `cockpit-app.json`: the result collection `page`, plus `page_version` (earlier
  versions, for undo) and `page_issue`.
- `schemas/`: the record schemas.
- `ui/index.html`: the whole UI, with no build step or dependencies.
- `tests/ui.json`: the UI tests the platform check runs before install.

Jarvis writes pages through `app/services/pages/`, not through `write_app_data`.
