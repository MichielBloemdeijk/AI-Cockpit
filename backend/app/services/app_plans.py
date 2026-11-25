"""An app's plan: a text page with numbered requirements that a build follows (plan 21, stage 8).

`plan_app@1` writes the page; the owner changes it by voice like any page. A
build gets a file with the page as it was when the build started, so it is a
build from a document like any other (`app_reviews`). When the app is installed
each requirement's line on the page gets its status, and the page's `plan` field
names the app, so a later change to that app finds its plan.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any

from app import app_platform
from app.config import settings
from app.services.pages import service as pages
from app.services.pages.generator import PageError

logger = logging.getLogger(__name__)

PLAN_WORKFLOW = "plan_app@1"
PLAN_FILE = "plan.md"
BASE_FILE = ".app-plan.json"
EVIDENCE_LIMIT = 200
_REQUIREMENT = re.compile(r"^([ \t]*[-*][ \t]+\*\*)(R\d+)(\*\*:?[ \t]+)(\S.*?)[ \t]*$", re.MULTILINE)
_STATUS = re.compile(r"[ \t]+—[ \t]+\*(?:Done|Partly|Not done|Open after the check)\*(?::.*)?$")
_LABELS = {"done": "Done", "partly": "Partly", "not_done": "Not done"}
EDIT_NOTE = (
    "\n\nThis page is an app's plan. Every requirement is a line '- **R12** One checkable point.' Keep that form, never "
    "renumber, and give a new requirement the next free number. Take the status (' — *Done*: …') off a requirement you change.")


def requirements(body: str) -> dict[str, str]:
    """Each requirement's number and text, without its status."""
    return {match[2]: _STATUS.sub("", match[4]) for match in _REQUIREMENT.finditer(body)}


def is_plan(value: dict[str, Any]) -> bool:
    return bool(requirements(value.get("body") or ""))


def check(content: dict[str, Any]) -> None:
    """What a plan has to have before it is published."""
    numbers = [match[2] for match in _REQUIREMENT.finditer(content.get("body") or "")]
    if not numbers:
        raise ValueError("A plan lists its requirements, each on its own line: - **R1** One checkable point.")
    twice = sorted({number for number in numbers if numbers.count(number) > 1})
    if twice:
        raise ValueError(f"A requirement number is used twice: {', '.join(twice)}")


def _with_status(body: str, built_from: dict[str, str], status: dict[str, str]) -> str:
    def line(match: re.Match) -> str:
        text = _STATUS.sub("", match[4])
        # What the owner changed since the build started wasn't built that way.
        known = status.get(match[2]) if built_from.get(match[2]) == text else None
        return f"{match[1]}{match[2]}{match[3]}{text}" + (f" — {known}" if known else "")
    return _REQUIREMENT.sub(line, body)


def _statuses(listed: list[dict[str, Any]], open_points: list[dict[str, Any]]) -> dict[str, str]:
    opened = {item["requirement"]: item["problem"] for item in open_points}
    found = {}
    for item in listed:
        text = opened.get(item["id"]) or item["evidence"]
        label = "Open after the check" if item["id"] in opened else _LABELS[item["status"]]
        text = " ".join(text.split())
        found[item["id"]] = f"*{label}*: " + (text if len(text) <= EVIDENCE_LIMIT else text[:EVIDENCE_LIMIT - 1] + "…")
    return found


def plans_path() -> Path:
    return settings.apps_path.parent / "app-plans"


async def snapshot(reference: str) -> tuple[Path, str | None]:
    """The plan page as a file for a build, and the installed app it is the plan of, if any."""
    record = await pages.find_page(reference)
    value = record["value"]
    if not is_plan(value):
        raise PageError(f"{value['title']} is not an app plan: it lists no numbered requirements.")
    check(value)
    name = " ".join(re.sub(r"[^\w .-]+", " ", value["title"]).split())[:80] or "Plan"
    path = plans_path() / record["key"] / f"r{record['revision']}" / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {value['title']}\n\n{value['body']}", encoding="utf-8")
    app = value.get("plan")
    if app:
        try:
            await app_platform.get_active(app)
        except app_platform.AppNotFound:
            app = None
    return path, app or None


def page_of(document: str | None) -> str | None:
    """The plan page a build's document was made from."""
    path = Path(document) if document else None
    return path.parent.parent.name if path is not None and path.parent.parent.parent == plans_path() else None


def unlisted(document: str, listed: list[dict[str, Any]]) -> list[str]:
    """The plan's requirements that the builder's list left out."""
    if page_of(document) is None:
        return []
    ids = {item["id"] for item in listed}
    return [number for number in requirements(Path(document).read_text(encoding="utf-8")) if number not in ids]


async def _plan_page(slug: str) -> dict[str, Any] | None:
    found = await app_platform.query_records(pages.APP, pages.PAGE, where={"plan": slug}, order="-updated_at", limit=1)
    return found[0] if found else None


async def check_out(slug: str, workspace: Path) -> dict[str, Any]:
    """The app's plan next to the package, for a change to keep it true."""
    if (workspace / BASE_FILE).is_file():
        return {"plan": PLAN_FILE}
    record = await _plan_page(slug) if await _pages_installed() else None
    if record is None or not is_plan(record["value"]):
        return {}
    (workspace / PLAN_FILE).write_text(record["value"]["body"], encoding="utf-8")
    (workspace / BASE_FILE).write_text(json.dumps({"key": record["key"], "revision": record["revision"]}), encoding="utf-8")
    return {"plan": PLAN_FILE}


async def _pages_installed() -> bool:
    try:
        await app_platform.get_active(pages.APP)
    except app_platform.AppNotFound:
        return False
    return True


def problems(workspace: Path) -> list[str]:
    """What is wrong with a changed ./plan.md, for the builder to fix before installing."""
    if not (workspace / BASE_FILE).is_file():
        return []
    try:
        check({"body": (workspace / PLAN_FILE).read_text(encoding="utf-8")})
    except (OSError, ValueError) as exc:
        return [f"{PLAN_FILE}: {exc}"]
    return []


async def record_build(slug: str, document: str | None, workspace: Path, listed: list[dict[str, Any]],
                       open_points: list[dict[str, Any]]) -> list[str]:
    """After an install: the plan page says what is built. Never stops or undoes the install."""
    try:
        if (key := page_of(document)) is not None:
            return await _record_status(slug, key, Path(str(document)), listed, open_points)
        if (workspace / BASE_FILE).is_file():
            return await _record_change(workspace)
    except Exception:  # noqa: BLE001 - the app is installed; only its plan page is behind
        logger.warning("The plan page of %s was not updated", slug, exc_info=True)
        return ["The plan page could not be updated."]
    return []


async def _record_status(slug: str, key: str, document: Path, listed, open_points) -> list[str]:
    record = await app_platform.get_record(pages.APP, pages.PAGE, key)
    if record is None or not is_plan(record["value"]):
        return ["The plan page is gone or no longer a plan, so it doesn't show what is built."]
    value = record["value"]
    body = _with_status(value["body"], requirements(document.read_text(encoding="utf-8")), _statuses(listed, open_points))
    # An app has one plan: a new one takes over from the last.
    earlier = await _plan_page(slug)
    if earlier is not None and earlier["key"] != key:
        await app_platform.put_record(pages.APP, pages.PAGE, earlier["key"], {
            name: content for name, content in earlier["value"].items() if name != "plan"},
            expected_revision=earlier["revision"])
    changed = {**value, "body": body, "plan": slug}
    if changed != value:
        await pages.replace_page(record, changed)
    return ["The plan page shows what is built."]


async def _record_change(workspace: Path) -> list[str]:
    base = json.loads((workspace / BASE_FILE).read_text(encoding="utf-8"))
    body = (workspace / PLAN_FILE).read_text(encoding="utf-8")
    record = await app_platform.get_record(pages.APP, pages.PAGE, base["key"])
    if record is None or record["value"].get("body") == body:
        return []
    if record["revision"] != base["revision"]:
        return ["The app's plan was changed meanwhile, so this change isn't in it."]
    await pages.replace_page(record, {**record["value"], "body": body})
    return ["The app's plan page is updated."]
