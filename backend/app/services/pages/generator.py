"""One direct model call per page or change; no queued task, so it stays conversational."""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
from time import monotonic

import httpx

from app.config import settings

log = logging.getLogger(__name__)
MAX_OUTPUT_TOKENS = 16_000
MAX_HTML_CHARACTERS = 200_000
MAX_TEXT_CHARACTERS = 200_000
# About 30 seconds of writing: the most a conversation should wait for a whole new design.
VOICE_DESIGN_CHARACTERS = 16_000
# Sections past this stay as text: the model would be slow and would retype every value.
MAX_SECTION_CHARACTERS = 12_000
MIN_SECTION_BUDGET = 1_500
REQUEST_TIMEOUT_SECONDS = 80

STYLE_KIT = """Design rules:
- Mobile first: it must read well at 390 px wide and scale up. Never scroll sideways.
- Dark by default: background #0b0d12, cards #151922, text #e8eaf0, muted #9aa3b2, accent #5b9dff.
  Use the subject's own colours when it has them, such as a club's or brand's.
- System font stack. Clear hierarchy, generous spacing, rounded cards, touch targets of at least 44 px.
- Show, don't describe: use inline SVG or CSS for diagrams, charts, maps and pitches. Never ASCII art.
- Make it feel finished: a real layout with a title, a short context line and the visual as the main thing."""

CONSTRAINTS = """Technical rules:
- One complete HTML document with a viewport meta tag; all CSS and JavaScript inline.
- No network: no external scripts, fonts, images, fetch or links to assets. Draw what you need as SVG.
- No localStorage, cookies or other storage: scripts keep state in memory. Interactive pages are welcome.
- Use only facts given in the request. Do not invent current facts; leave out or mark as unknown what you were not given."""

VISUAL_BLOCK = """For a chart, diagram, map or anything interactive, add a fenced code block with the language page-html.
It holds an HTML or SVG fragment with its CSS and JavaScript inline, on a dark background, at most 100% wide and readable
at 390 px, with no network access or storage. Wrap its script in a function so that it keeps its names to itself.
To change a block, edit it like any other text."""

CREATE_INSTRUCTIONS = f"""You make one visual web page for one person, shown on their phone.
{STYLE_KIT}
{CONSTRAINTS}
Return the page's title, a one or two sentence plain-text summary of what it shows, and the HTML."""

EDIT_INSTRUCTIONS = f"""You change an existing web page exactly as asked and keep everything else as it is.
Return search-and-replace edits. Each find must be text copied exactly from the page, long enough to be unique;
set all to true only to change every place a repeated text appears.
Use as few and as small edits as possible. Leave title and summary empty unless the change makes them wrong.
{CONSTRAINTS}"""

TEXT_EDIT_INSTRUCTIONS = f"""You change a Markdown document exactly as asked and keep everything else as it is.
Return search-and-replace edits. Each find must be text copied exactly from the document, long enough to be unique;
set all to true only to change every place a repeated text appears. To replace a whole section without copying it,
use its heading line as find, set section to true and give the whole new section as replace.
Use as few and as small edits as possible. Leave title and summary empty unless the change makes them wrong.
{VISUAL_BLOCK}
If the request is to redesign the whole document rather than change a part of it, return no edits."""

REWRITE_INSTRUCTIONS = f"""You change an existing web page as asked and return the whole new page.
Keep everything the request does not change.
{STYLE_KIT}
{CONSTRAINTS}
Return the page's title, a one or two sentence plain-text summary of what it shows, and the HTML."""

SECTION_INSTRUCTIONS = f"""You turn one section of a long document into a visual fragment of a page, as the owner asks.
{STYLE_KIT}
{CONSTRAINTS}
Return one HTML fragment, not a document, with its CSS and JavaScript inline. Keep every fact from the section and its heading.
It sits between other sections on one page: put a wrapper with a class unique to this section around it, start every
CSS rule with that class, and wrap any script in a function so that it keeps its names to itself.
Be compact: reuse a few short CSS rules, and prefer one simple chart to many small shapes."""

PAGE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["title", "summary", "html"], "properties": {
    "title": {"type": "string"}, "summary": {"type": "string"}, "html": {"type": "string"}}}
EDIT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["title", "summary", "edits"], "properties": {
    "title": {"type": "string"}, "summary": {"type": "string"},
    "edits": {"type": "array", "items": {"type": "object", "additionalProperties": False,
        "required": ["find", "replace", "all"],
        "properties": {"find": {"type": "string"}, "replace": {"type": "string"}, "all": {"type": "boolean"}}}}}}


SECTION_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["html"], "properties": {"html": {"type": "string"}}}
TEXT_EDIT_SCHEMA = {**EDIT_SCHEMA, "properties": {**EDIT_SCHEMA["properties"], "edits": {"type": "array", "items": {
    "type": "object", "additionalProperties": False, "required": ["find", "replace", "all", "section"],
    "properties": {"find": {"type": "string"}, "replace": {"type": "string"}, "all": {"type": "boolean"},
                   "section": {"type": "boolean"}}}}}}


class PageError(ValueError):
    """A page could not be made; the message is safe to say to the owner."""


class TooLongToWaitFor(PageError):
    """A new design of this page takes too long for a conversation; it belongs in the background."""


@dataclass(frozen=True)
class Draft:
    title: str
    summary: str
    html: str


@dataclass(frozen=True)
class Text:
    """A text page: Markdown shown exactly as written."""
    title: str
    summary: str
    body: str


async def _respond(instructions: str, content: str, name: str, schema: dict) -> dict:
    effort = settings.pages_edit_reasoning_effort if name == "page_edits" else settings.pages_reasoning_effort
    body = {"model": settings.pages_model, "reasoning": {"effort": effort},
        "service_tier": "priority", "store": False, "max_output_tokens": MAX_OUTPUT_TOKENS,
        "instructions": instructions, "input": [{"role": "user", "content": content}],
        "text": {"format": {"type": "json_schema", "name": name, "strict": True, "schema": schema}}}
    started = monotonic()
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS, trust_env=False) as client:
            response = await client.post(settings.openai_live_base_url.rstrip("/") + "/responses",
                headers={"Authorization": "Bearer " + settings.openai_api_key}, json=body)
            response.raise_for_status()
            raw = response.json()
        text = "".join(part.get("text", "") for item in raw.get("output", []) if item.get("type") == "message"
                       for part in item.get("content", []) if part.get("type") == "output_text")
        result = json.loads(text)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Page model call failed: %s", type(exc).__name__)
        raise PageError("The page could not be made just now.") from exc
    usage = raw.get("usage") or {}
    log.info("page_model_call name=%s model=%s ms=%d input_tokens=%s output_tokens=%s", name, settings.pages_model,
             (monotonic() - started) * 1000, usage.get("input_tokens"), usage.get("output_tokens"))
    return result


def _draft(result: dict) -> Draft:
    html = str(result.get("html") or "").strip()
    title = " ".join(str(result.get("title") or "").split())[:200]
    if not title or "<" not in html or len(html) > MAX_HTML_CHARACTERS:
        raise PageError("The page could not be made just now.")
    return Draft(title, " ".join(str(result.get("summary") or "").split())[:500], html)


async def create(brief: str) -> Draft:
    return _draft(await _respond(CREATE_INSTRUCTIONS, brief, "page", PAGE_SCHEMA))


def _matches(html: str, find: str) -> list[re.Match]:
    """Where a find appears, exactly or else apart from differences in whitespace."""
    words = find.split()
    if not words:
        return []
    return (list(re.finditer(re.escape(find), html))
            or list(re.finditer(r"\s+".join(re.escape(word) for word in words), html)))


def apply_edits(html: str, edits: list[dict]) -> str | None:
    """The changed page, or None unless every edit matches one place, or several when it says all."""
    for edit in edits:
        found = _matches(html, edit["find"])
        if not found or (len(found) > 1 and not edit.get("all")):
            return None
        for match in reversed(found):
            html = html[:match.start()] + edit["replace"] + html[match.end():]
    return html


def _section(body: str, heading: str) -> tuple[int, int] | None:
    """The span of a heading's section: up to the next heading at its level or above."""
    wanted = heading.strip()
    level = len(wanted) - len(wanted.lstrip("#"))
    start = None
    for match in re.finditer(r"^(#{1,6})\s.*$", body, re.MULTILINE):
        if start is None and match[0].strip() == wanted:
            start = match.start()
        elif start is not None and len(match[1]) <= level:
            return start, match.start()
    return None if start is None else (start, len(body))


def apply_text_edits(body: str, edits: list[dict]) -> str | None:
    """The changed Markdown, or None unless every edit found its place."""
    for edit in edits:
        if edit.get("section"):
            span = _section(body, edit["find"])
            if span is None:
                return None
            body = f"{body[:span[0]]}{edit['replace'].rstrip()}\n\n{body[span[1]:]}".rstrip() + "\n"
        else:
            changed = apply_edits(body, [edit])
            if changed is None:
                return None
            body = changed
    return body


async def change_text(current: Text, instruction: str) -> Text | Draft:
    """Small edits to the Markdown; a request for a new design becomes a visual page."""
    content = f"Document:\n{current.body}\n\nTitle: {current.title}\nSummary: {current.summary}\n\nChange requested:\n{instruction}"
    result = await _respond(TEXT_EDIT_INSTRUCTIONS, content, "page_edits", TEXT_EDIT_SCHEMA)
    if not result.get("edits"):
        if len(current.body) > VOICE_DESIGN_CHARACTERS:
            raise TooLongToWaitFor("That page is too long to redesign in one go.")
        return _draft(await _respond(REWRITE_INSTRUCTIONS, content, "page", PAGE_SCHEMA))
    edited = apply_text_edits(current.body, result["edits"])
    if edited is None:
        log.info("page_edits_did_not_apply")
        missing = "\n".join(edit["find"] for edit in result["edits"] if apply_text_edits(current.body, [edit]) is None)
        retry = f"{content}\n\nThese finds did not match exactly once, so copy them exactly or use longer ones:\n{missing}"
        result = await _respond(TEXT_EDIT_INSTRUCTIONS, retry, "page_edits", TEXT_EDIT_SCHEMA)
        edited = apply_text_edits(current.body, result.get("edits") or [])
    if edited is None or not result.get("edits") or len(edited) > MAX_TEXT_CHARACTERS:
        raise PageError("That change could not be applied to the page.")
    return Text(result.get("title") or current.title, result.get("summary") or current.summary, edited)


async def change(current: Draft, instruction: str) -> Draft:
    """Small edits first for speed; a whole new page once if they don't apply."""
    # The page comes first so that a run of changes to it can reuse the provider's prompt cache.
    content = f"Page:\n{current.html}\n\nTitle: {current.title}\nSummary: {current.summary}\n\nChange requested:\n{instruction}"
    result = await _respond(EDIT_INSTRUCTIONS, content, "page_edits", EDIT_SCHEMA)
    edited = apply_edits(current.html, result.get("edits") or [])
    if edited is not None and result.get("edits"):
        return _draft({"title": result.get("title") or current.title, "summary": result.get("summary") or current.summary,
                       "html": edited})
    log.info("page_edits_did_not_apply")
    if len(current.html) > VOICE_DESIGN_CHARACTERS:
        raise TooLongToWaitFor("That page is too long to redesign in one go.")
    return await rewrite(current, instruction)


async def rewrite(current: Draft, instruction: str) -> Draft:
    content = f"Page:\n{current.html}\n\nTitle: {current.title}\nSummary: {current.summary}\n\nChange requested:\n{instruction}"
    return _draft(await _respond(REWRITE_INSTRUCTIONS, content, "page", PAGE_SCHEMA))


def sections(body: str) -> list[str]:
    """The Markdown in pieces that can be redesigned alone, each ending where the next begins."""
    starts = [match.start() for match in re.finditer(r"^#{1,2}\s", body, re.MULTILINE)]
    edges = sorted({0, *starts, len(body)})
    return [body[start:end] for start, end in zip(edges, edges[1:])]


def worth_designing(section: str) -> bool:
    """The opening under the page's title stays as text: as a design it only repeats the title."""
    lines = [line for line in section.splitlines() if line.strip()]
    return (len(lines) > 1 and len(section) <= MAX_SECTION_CHARACTERS and "```page-html" not in section
            and not section.startswith("# "))


def section_budget(body: str, count: int) -> int:
    """Characters each section may use so that the whole page still fits."""
    return max(MIN_SECTION_BUDGET, (MAX_TEXT_CHARACTERS - len(body)) // max(1, count))


async def design_section(section: str, instruction: str, budget: int) -> str:
    """The section as a visual block of Markdown."""
    content = f"Request:\n{instruction}\n\nThe fragment must stay under {budget} characters.\n\nSection:\n{section}"
    result = await _respond(SECTION_INSTRUCTIONS, content, "page_section", SECTION_SCHEMA)
    html = str(result.get("html") or "").strip()
    if "<" not in html or "```" in html:
        raise PageError("The page could not be made just now.")
    return f"```page-html\n{html}\n```\n\n"
