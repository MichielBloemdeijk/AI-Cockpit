"""Pages as records in the Pages app: create, change, undo and render task results."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from uuid import uuid4

from app import app_platform
from app.services.pages import generator
from app.services.pages.generator import Draft, PageError

log = logging.getLogger(__name__)
APP, PAGE, VERSION, ISSUE = "pages", "page", "page_version", "page_issue"
KEPT_VERSIONS = 20
RECENT_VIEW = timedelta(hours=12)
_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


@dataclass(frozen=True)
class Page:
    key: str
    title: str
    summary: str
    url: str


def page_url(key: str) -> str:
    return f"/apps/{APP}?collection={PAGE}&key={key}"


def _view(key: str, value: dict) -> Page:
    return Page(key, value["title"], value.get("summary") or "", page_url(key))


def _value(draft: Draft) -> dict:
    return {"title": draft.title, "html": draft.html, **({"summary": draft.summary} if draft.summary else {})}


def view(record: dict) -> Page:
    return _view(record["key"], record["value"])


async def _store(key: str, value: dict, *, expected_revision: int) -> None:
    try:
        await app_platform.put_record(APP, PAGE, key, value, expected_revision=expected_revision)
    except app_platform.RecordError as exc:
        raise PageError("That page came out too large to save.") from exc


async def _keep_version(key: str, record: dict) -> None:
    """Earlier versions are what "undo that" returns to."""
    revision = record["revision"]
    await app_platform.put_record(APP, VERSION, f"{key}.{revision}", {**record["value"], "page": key, "revision": revision})
    stale = await app_platform.query_records(APP, VERSION, where={"page": key}, order="-revision", limit=200)
    for version in stale[KEPT_VERSIONS:]:
        await app_platform.delete_record(APP, VERSION, version["key"])


async def create_page(brief: str) -> Page:
    draft = await generator.create(brief)
    key = uuid4().hex
    await _store(key, _value(draft), expected_revision=0)
    return _view(key, _value(draft))


async def find_page(reference: str | None = None) -> dict:
    """The page meant by a key, a title, or "this page": the one last opened, else the newest."""
    wanted = " ".join(str(reference or "").split())
    if wanted:
        direct = await app_platform.get_record(APP, PAGE, wanted) if wanted.replace("-", "").isalnum() else None
        if direct:
            return direct
        matches = [record for record in await app_platform.query_records(APP, PAGE, order="-updated_at", limit=50)
                   if wanted.casefold() in record["value"]["title"].casefold()]
        if matches:
            return matches[0]
    view = await app_platform.last_view(datetime.now(timezone.utc) - RECENT_VIEW)
    if view and view["app"] == APP and view["collection"] == PAGE:
        opened = await app_platform.get_record(APP, PAGE, view["key"])
        if opened:
            return opened
    newest = await app_platform.query_records(APP, PAGE, order="-updated_at", limit=1)
    if not newest:
        raise PageError("There is no page to change yet.")
    return newest[0]


async def change_page(instruction: str, reference: str | None = None) -> Page:
    found = await find_page(reference)
    key = found["key"]
    async with _locks[key]:  # Changes said in a row apply in order, each to the result of the last.
        record = await app_platform.get_record(APP, PAGE, key)
        if record is None:
            raise PageError("That page was deleted.")
        issue = await app_platform.get_record(APP, ISSUE, key)
        if issue:
            instruction += f"\n\nAlso fix this script error from the page: {issue['value']['message']}"
        value = record["value"]
        draft = await generator.change(Draft(value["title"], value.get("summary") or "", value["html"]), instruction)
        await _keep_version(key, record)
        await _store(key, _value(draft), expected_revision=record["revision"])
        if issue:
            await app_platform.delete_record(APP, ISSUE, key)
    return _view(key, _value(draft))


async def undo_page_change(reference: str | None = None) -> Page:
    found = await find_page(reference)
    key = found["key"]
    async with _locks[key]:
        versions = await app_platform.query_records(APP, VERSION, where={"page": key}, order="-revision", limit=1)
        if not versions:
            raise PageError("There is no earlier version of that page.")
        record = await app_platform.get_record(APP, PAGE, key)
        if record is None:
            raise PageError("That page was deleted.")
        value = {name: versions[0]["value"][name] for name in ("title", "summary", "html") if name in versions[0]["value"]}
        await _store(key, value, expected_revision=record["revision"])
        await app_platform.delete_record(APP, VERSION, versions[0]["key"])
    return _view(key, value)


async def render_task_result(goal: str, text: str, *, title: str, record_key: str | None = None) -> dict:
    """A finished task's text as a page. A failure still gives a readable page, so the result is never lost."""
    record = await app_platform.get_record(APP, PAGE, record_key) if record_key else None
    brief = f"Request:\n{goal}\n\nVerified result to present:\n{text}"
    try:
        if record is None:
            draft = await generator.create(brief)
        else:
            value = record["value"]
            draft = await generator.change(Draft(value["title"], value.get("summary") or "", value["html"]),
                f"Update the page for this request, using the verified result.\n\n{brief}")
    except PageError:
        log.warning("Task result published as a plain page")
        draft = generator.plain_page(title, text)
    if record is not None:
        await _keep_version(record["key"], record)
    return _value(draft)
