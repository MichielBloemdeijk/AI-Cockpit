"""What a task worker knows about Jarvis and the owner (docs/jarvis-tasks/19-workers-that-keep-going.md, D).

The task carries what it needs: who the worker works for, a map of where Jarvis keeps things, the owner's
short profile and the knowledge notes that match the request. Everything else is a search away.
"""
from __future__ import annotations

from pathlib import Path
import re

from app.config import settings

PROFILE_CHARACTERS = 2000
MAX_NOTES = 5
_WORD = re.compile(r"[^\W\d_]{4,}", re.UNICODE)


def knowledge_root() -> Path:
    return settings.knowledge_notes_path.parent


def identity() -> str:
    """The opening of every worker's instructions."""
    home, knowledge = settings.home_root, knowledge_root()
    return (
        "You are a task worker of Jarvis (AI Cockpit), the owner's personal assistant: one owner, on their own "
        "computer. You do one task Jarvis was asked to do, on the owner's behalf, like a capable assistant who "
        "quietly gets things done: keep going until it is done, and involve the owner only for what is truly "
        "theirs to decide or do. "
        "Where things are, all readable with your tools: Jarvis's source and docs in "
        f"{home} (start with docs/ARCHITECTURE.md; plans in docs/jarvis-tasks/); the running release in "
        f"{home / '.cockpit' / 'releases'}; installed apps with their source in "
        f"{settings.apps_path}\\<slug>\\<version>\\ (functions/, source/); app data, runs and errors in "
        f"{settings.resolved_apps_database_url.split('///')[-1]} and tasks in the task database next to it "
        "(SQLite, read only); facts about the owner and Jarvis in "
        f"{knowledge} (owner.md, and notes/*.md with one topic per note: search them). "
        "Outside your task's own folders, never write to Jarvis's code, apps or databases directly: an "
        "installed app changes through app_change. "
    )


METHOD = (
    "How to work. Keep going: when one route fails, try the others you have before you stop: another search "
    "(by sender, without keywords, in the owner's languages), the browser, an installed app, the web, reading the "
    "code behind a tool. Check before you conclude: 'there is none' needs at least two different searches, and "
    "when sources disagree, open the source itself. An installed app is part of Jarvis: when app_call reports "
    "kind app_bug, or an app lacks a function you need, get it changed with app_change and continue; only kind "
    "setup needs the owner. Before asking the owner a fact, look in the owner profile and the knowledge notes. "
    f"When you learn a lasting fact about the owner or their world (where they live, a preference, an account), "
    f"save it: add a line to {knowledge_root() / 'owner.md'} for the profile, or write or update one note in "
    f"{knowledge_root() / 'notes'} (front matter with title and a one-line summary, then dated facts). "
    "Finish as failed only when you have run out of routes, and say briefly what you tried. "
)


def owner_profile() -> str:
    try:
        text = (knowledge_root() / "owner.md").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text[:PROFILE_CHARACTERS]


def _front(text: str, field: str) -> str:
    match = re.search(rf"(?m)^{field}:\s*(.+)$", text[:600])
    return match.group(1).strip().strip("'\"") if match else ""


def matching_notes(request: str, limit: int = MAX_NOTES) -> list[str]:
    """Notes whose title, summary or name share words with the request: a cheap match, no model call."""
    wanted = {word.casefold() for word in _WORD.findall(request)}
    if not wanted:
        return []
    scored = []
    for path in sorted((knowledge_root() / "notes").glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        try:
            head = path.read_text(encoding="utf-8")[:600]
        except OSError:
            continue
        title, summary = _front(head, "title") or path.stem, _front(head, "summary")
        words = {word.casefold() for word in _WORD.findall(f"{path.stem} {title} {summary}")}
        score = len(wanted & words)
        if score:
            scored.append((-score, f"{path} - {title}" + (f": {summary}" if summary else "")))
    return [line for _, line in sorted(scored)[:limit]]


def task_context(request: str) -> str:
    """The owner profile and matching notes, added to the worker's first prompt."""
    parts = []
    if profile := owner_profile():
        parts.append("Owner profile (knowledge/owner.md):\n" + profile)
    if notes := matching_notes(request):
        parts.append("Knowledge notes that may be relevant (open them to read):\n" + "\n".join(notes))
    return "\n\n".join(parts)
