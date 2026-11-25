"""Pages as records in the Pages app: create, change, undo and render task results."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import logging
from uuid import uuid4

from app import app_platform
from app.services.pages import generator
from app.services.pages.generator import Draft, PageError, Text, TooLongToWaitFor

log = logging.getLogger(__name__)
APP, PAGE, VERSION, ISSUE, STATUS = "pages", "page", "page_version", "page_issue", "page_status"
KEPT_VERSIONS = 20
CUT_NOTE = "\n\n*This result was too long for one page, so the rest was cut.*"
# Longer results skip the model: it would be slow, could run out of room and would retype every value.
MODEL_TEXT_LIMIT = 12_000
DESIGNS_AT_ONCE = 4
BACKGROUND_NOTE = "That takes a while on a page this long, so it is running in the background. The page fills in as it goes."
FAILURE_SHOWN_SECONDS = 20
RECENT_VIEW = timedelta(hours=12)
_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_redesigns: dict[str, asyncio.Task] = {}


@dataclass(frozen=True)
class Page:
    key: str
    title: str
    summary: str
    url: str
    note: str = ""  # said to the owner


def page_url(key: str) -> str:
    return f"/apps/{APP}?collection={PAGE}&key={key}"


def _view(key: str, value: dict) -> Page:
    return Page(key, value["title"], value.get("summary") or "", page_url(key))


def _value(draft: Draft | Text, sources: list | None = None, plan: str | None = None) -> dict:
    content = {"html": draft.html} if isinstance(draft, Draft) else {"body": draft.body, **({"sources": sources} if sources else {})}
    return {"title": draft.title, **content, **({"summary": draft.summary} if draft.summary else {}),
            **({"plan": plan} if plan else {})}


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


async def replace_page(record: dict, value: dict) -> None:
    """Jarvis's own change to a page as it was read; undo returns to it."""
    await _keep_version(record["key"], record)
    await _store(record["key"], value, expected_revision=record["revision"])


@asynccontextmanager
async def _working(key: str, message: str = "Changing…") -> AsyncIterator[None]:
    """Shows on the open page, so the owner sees the request was heard before the model answers."""
    await app_platform.put_record(APP, STATUS, key, {"message": message})
    try:
        yield
    finally:
        await app_platform.delete_record(APP, STATUS, key)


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
        from app.services import app_plans
        if app_plans.is_plan(value):
            instruction += app_plans.EDIT_NOTE
        try:
            async with _working(key):
                if "body" in value:
                    draft = await generator.change_text(Text(value["title"], value.get("summary") or "", value["body"]), instruction)
                else:
                    draft = await generator.change(Draft(value["title"], value.get("summary") or "", value["html"]), instruction)
                await _keep_version(key, record)
                await _store(key, _value(draft, value.get("sources"), value.get("plan")), expected_revision=record["revision"])
        except TooLongToWaitFor:
            if key in _redesigns:
                raise PageError("That page is still being redesigned.") from None
            _redesigns[key] = asyncio.create_task(_redesign(key, instruction))
            _redesigns[key].add_done_callback(lambda _: _redesigns.pop(key, None))
            return replace(_view(key, value), note=BACKGROUND_NOTE)
        if issue:
            await app_platform.delete_record(APP, ISSUE, key)
    return _view(key, _value(draft, value.get("sources")))


async def undo_page_change(reference: str | None = None) -> Page:
    found = await find_page(reference)
    key = found["key"]
    if key in _redesigns:
        _redesigns[key].cancel()
    async with _locks[key]:
        versions = await app_platform.query_records(APP, VERSION, where={"page": key}, order="-revision", limit=1)
        if not versions:
            raise PageError("There is no earlier version of that page.")
        record = await app_platform.get_record(APP, PAGE, key)
        if record is None:
            raise PageError("That page was deleted.")
        value = {name: content for name, content in versions[0]["value"].items() if name not in ("page", "revision", "plan")}
        if plan := record["value"].get("plan"):
            value["plan"] = plan
        await _store(key, value, expected_revision=record["revision"])
        await app_platform.delete_record(APP, VERSION, versions[0]["key"])
    return _view(key, value)


async def _redesign(key: str, instruction: str) -> None:
    """A long page gets its new design in the background; undo returns to the page as it was."""
    record = await app_platform.get_record(APP, PAGE, key)
    if record is None:
        return
    async with _locks[key]:
        await _keep_version(key, record)
    value = record["value"]
    try:
        if "body" in value:
            designed = await _design_sections(key, value["body"], instruction)
        else:
            await _set_status(key, "Redesigning…")
            draft = await generator.rewrite(Draft(value["title"], value.get("summary") or "", value["html"]), instruction)
            async with _locks[key]:
                current = await app_platform.get_record(APP, PAGE, key)
                if current is not None:
                    await _store(key, _value(draft, plan=current["value"].get("plan")), expected_revision=current["revision"])
            designed = True
        if not designed:
            raise PageError("No section could be designed.")
    except PageError:
        log.warning("A page redesign failed")
        await _set_status(key, "The redesign failed.")
        await asyncio.sleep(FAILURE_SHOWN_SECONDS)
    finally:
        await app_platform.delete_record(APP, STATUS, key)


async def _set_status(key: str, message: str) -> None:
    await app_platform.put_record(APP, STATUS, key, {"message": message})


async def _design_sections(key: str, body: str, instruction: str) -> bool:
    """Several sections at once; each shows on the page as it finishes. One that fails stays as text."""
    wanted = [section for section in generator.sections(body) if generator.worth_designing(section)]
    budget = generator.section_budget(body, len(wanted))
    gate = asyncio.Semaphore(DESIGNS_AT_ONCE)
    finished = 0
    await _set_status(key, f"Redesigning 0 of {len(wanted)}…")

    async def design(section: str) -> None:
        nonlocal finished
        async with gate:
            try:
                block = await generator.design_section(section, instruction, budget)
            except PageError:
                log.warning("A page section stayed as text")
                return
        if await _swap_section(key, section, block):
            finished += 1
            await _set_status(key, f"Redesigning {finished} of {len(wanted)}…")

    await asyncio.gather(*(design(section) for section in wanted))
    if 0 < finished < len(wanted):
        await _set_status(key, f"Redesigned {finished} of {len(wanted)} sections. The rest stayed as text.")
        await asyncio.sleep(FAILURE_SHOWN_SECONDS)
    return finished > 0


async def _swap_section(key: str, section: str, block: str) -> bool:
    async with _locks[key]:
        record = await app_platform.get_record(APP, PAGE, key)
        # Text the owner changed in the meantime stays as they left it.
        if record is None or section not in record["value"].get("body", ""):
            return False
        value = {**record["value"], "body": record["value"]["body"].replace(section, block, 1)}
        try:
            await _store(key, value, expected_revision=record["revision"])
        except PageError:
            return False
    return True


def _text_result(title: str, text: str, summary: str, sources: list | None) -> dict:
    limit = generator.MAX_TEXT_CHARACTERS - len(CUT_NOTE)
    body = text if len(text) <= generator.MAX_TEXT_CHARACTERS else text[:limit] + CUT_NOTE
    return _value(Text(title, summary, body), sources)


async def render_task_result(goal: str, text: str, *, title: str, summary: str = "", record_key: str | None = None,
                             exact: bool = False) -> dict:
    """A finished task's text as a page: designed by the model, or shown exactly as written.

    A failed design still gives a readable page, so the result is never lost.
    """
    record = await app_platform.get_record(APP, PAGE, record_key) if record_key else None
    value = record["value"] if record else {}
    draft = None
    if not (exact or "body" in value or len(text) > MODEL_TEXT_LIMIT):
        brief = f"Request:\n{goal}\n\nVerified result to present:\n{text}"
        try:
            if record is None:
                draft = await generator.create(brief)
            else:
                draft = await generator.change(Draft(value["title"], value.get("summary") or "", value["html"]),
                    f"Update the page for this request, using the verified result.\n\n{brief}")
        except PageError:
            log.warning("Task result published as a text page")
    if record is not None:
        await _keep_version(record["key"], record)
    return _value(draft) if draft else _text_result(title, text, summary, value.get("sources"))
