"""One direct model call per page or change; no queued task, so it stays conversational."""
from __future__ import annotations

from dataclasses import dataclass
import html as html_text
import json
import logging
from time import monotonic

import httpx

from app.config import settings

log = logging.getLogger(__name__)
MAX_OUTPUT_TOKENS = 16_000
MAX_HTML_CHARACTERS = 200_000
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

CREATE_INSTRUCTIONS = f"""You make one visual web page for one person, shown on their phone.
{STYLE_KIT}
{CONSTRAINTS}
Return the page's title, a one or two sentence plain-text summary of what it shows, and the HTML."""

EDIT_INSTRUCTIONS = f"""You change an existing web page exactly as asked and keep everything else as it is.
Return search-and-replace edits. Each find must be text copied exactly from the page, long enough to be unique.
Use as few and as small edits as possible. Update the title or summary only if the change makes them wrong.
{CONSTRAINTS}"""

REWRITE_INSTRUCTIONS = f"""You change an existing web page as asked and return the whole new page.
Keep everything the request does not change.
{STYLE_KIT}
{CONSTRAINTS}
Return the page's title, a one or two sentence plain-text summary of what it shows, and the HTML."""

PAGE_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["title", "summary", "html"], "properties": {
    "title": {"type": "string"}, "summary": {"type": "string"}, "html": {"type": "string"}}}
EDIT_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["title", "summary", "edits"], "properties": {
    "title": {"type": "string"}, "summary": {"type": "string"},
    "edits": {"type": "array", "items": {"type": "object", "additionalProperties": False,
        "required": ["find", "replace"],
        "properties": {"find": {"type": "string"}, "replace": {"type": "string"}}}}}}


class PageError(ValueError):
    """A page could not be made; the message is safe to say to the owner."""


@dataclass(frozen=True)
class Draft:
    title: str
    summary: str
    html: str


async def _respond(instructions: str, content: str, name: str, schema: dict) -> dict:
    body = {"model": settings.pages_model, "reasoning": {"effort": settings.pages_reasoning_effort},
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


def apply_edits(html: str, edits: list[dict]) -> str | None:
    """The changed page, or None unless every edit matches exactly one place."""
    for edit in edits:
        if not edit["find"] or html.count(edit["find"]) != 1:
            return None
        html = html.replace(edit["find"], edit["replace"])
    return html


async def change(current: Draft, instruction: str) -> Draft:
    """Small edits first for speed; a whole new page once if they don't apply."""
    content = f"Change requested:\n{instruction}\n\nTitle: {current.title}\nSummary: {current.summary}\n\nPage:\n{current.html}"
    result = await _respond(EDIT_INSTRUCTIONS, content, "page_edits", EDIT_SCHEMA)
    edited = apply_edits(current.html, result.get("edits") or [])
    if edited is not None and result.get("edits"):
        return _draft({**result, "html": edited})
    log.info("page_edits_did_not_apply")
    return _draft(await _respond(REWRITE_INSTRUCTIONS, content, "page", PAGE_SCHEMA))


def plain_page(title: str, text: str) -> Draft:
    """A result that could not be rendered is still shown, as readable text."""
    body = "".join(f"<p>{html_text.escape(block)}</p>" for block in text.split("\n\n") if block.strip())
    page = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html_text.escape(title)}</title><style>body{{margin:0;padding:20px;background:#0b0d12;color:#e8eaf0;"
        "font-family:system-ui,sans-serif;line-height:1.6}p{white-space:pre-wrap;overflow-wrap:anywhere}</style></head>"
        f"<body><h1>{html_text.escape(title)}</h1>{body}</body></html>")
    return Draft(title[:200], "", page[:MAX_HTML_CHARACTERS])
