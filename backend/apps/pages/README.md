# Pages

A built-in app: the pages Jarvis makes for the owner and changes on request.
See [15-visual-pages](../../../docs/jarvis-tasks/15-visual-pages.md).

## What it does

- **List:** every page, newest first, with its summary and a search box.
- **Visual page:** generated HTML in a sandboxed frame, full size. It can run
  scripts, so a page can be interactive, but it has no network or storage, and
  everything it needs is inside the HTML.
- **Text page:** a Markdown `body`, shown exactly as written, with optional
  `sources`. The UI builds the page in a detached document and opens it in the same
  frame. Text only ever becomes text nodes and only http(s) links are clickable.
  A fenced `page-html` block holds HTML or SVG for a chart or diagram, and runs in
  the frame like a visual page.
- **Live changes:** an open page keeps a request waiting on the server, which
  answers the moment the record changes. The new revision loads behind the current
  one and replaces it at the same scroll position. `page_status` shows "Changing…"
  while a change is under way.
- **Opening a page:** a notification, a link or Jarvis can open the app on one
  page. Opening a page calls `cockpit.viewing`, so Jarvis knows which one "this
  page" is.
- **Errors:** a script error in a page is stored as a `page_issue` for the next
  change to fix. It is not an app error, because those start an automatic repair
  of the Pages app itself.
- **Delete:** removes a page after a confirmation.

## Package

- `cockpit-app.json`: the result collection `page`, plus `page_version` (earlier
  versions, for undo), `page_issue` and `page_status`.
- `schemas/`: the record schemas. A page holds `html` or `body`, never both.
- `ui/index.html`: the whole UI, including the Markdown renderer, with no build step
  or dependencies.
- `tests/ui.json`: the UI tests the platform check runs before install.
- `workflows/`: `research_screen` (a sourced explanation of what is on screen) and
  `screen_document` (answers a question about the screen). Both publish a text page.

Jarvis writes pages through `app/services/pages/`, not through `write_app_data`.
