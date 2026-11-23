"""Incidents: failures that happen once and leave nothing else behind.

A dropped reply, a watchdog close, a failed typed turn, a service that dies at
start or a deploy that rolled back. Each becomes a durable row (repeats of one
fingerprint count up) and a WARNING log line with the same summary, so the log
and the table agree. `diagnose` shows them as findings, and the healer turns
them into fixes (`services/healer.py`).

Recording never raises: diagnostics must never make things worse.

The supervisor and `jarvis.ps1` can't count on the database (the backend may be
what's broken), so they append JSON lines to `.cockpit/jarvis/incidents.jsonl`;
the backend imports new lines. Deploy outcomes come from the release history
the same way.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from hashlib import sha256
import json
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, select

from app.config import HOME_ROOT
from app.timestamps import utc_now

logger = logging.getLogger(__name__)

HOST_INCIDENTS = HOME_ROOT / ".cockpit/jarvis/incidents.jsonl"
DEPLOY_HISTORY = HOME_ROOT / ".cockpit/releases/history.jsonl"
KEPT_DAYS = 30
SHOWN_DAYS = 7
SEVERITIES = ("low", "medium", "high", "critical")
# Statuses a finding is still "open" in, for Jarvis and the healer.
ACTIVE = ("open", "fixing", "unfixed", "waiting")


def fingerprint(kind: str, component: str, key: str) -> str:
    return sha256(f"{kind}\n{component}\n{key}".encode("utf-8")).hexdigest()


async def record(kind: str, component: str, summary: str, *, key: str | None = None, severity: str = "medium",
                 evidence: dict[str, Any] | None = None, owner_facing: bool = False,
                 seen_at: datetime | None = None) -> str | None:
    """Record or count up one incident; returns its id, or None when even recording failed."""
    logger.warning("Incident %s (%s): %s", kind, component, summary)
    try:
        from app.db.session import session_scope
        from app.db.tables import Incident

        mark = fingerprint(kind, component, key if key is not None else summary)
        now = seen_at or utc_now()
        async with session_scope() as session:
            row = (await session.execute(select(Incident).where(Incident.fingerprint == mark))).scalar_one_or_none()
            if row is None:
                row = Incident(id=str(uuid4()), fingerprint=mark, kind=kind, component=component,
                               severity=severity if severity in SEVERITIES else "medium", summary=summary[:2000],
                               evidence_json=_bounded(evidence or {}), count=1, status="open",
                               owner_facing=owner_facing, first_seen_at=now, last_seen_at=now)
                session.add(row)
            else:
                row.count += 1
                row.last_seen_at = now
                row.summary = summary[:2000]
                row.evidence_json = _bounded(evidence or {})
                row.owner_facing = row.owner_facing or owner_facing
                if row.status == "resolved":
                    # It came back: a fix that didn't hold, or a new cause with the same face.
                    row.status, row.resolved_at, row.mentioned_at = "open", None, None
                    row.task_id = None
            await session.flush()
            return row.id
    except Exception:  # noqa: BLE001 - recording must never break the caller
        logger.exception("Could not record incident %s", kind)
        return None


def _bounded(evidence: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(evidence, default=str, ensure_ascii=False)
    if len(text) <= 16_000:
        return json.loads(text)
    return {"truncated": True, "evidence": text[:16_000]}


def append_host_incident(kind: str, component: str, summary: str, *, key: str | None = None,
                         severity: str = "medium", evidence: dict[str, Any] | None = None,
                         path: Path = HOST_INCIDENTS) -> None:
    """For the supervisor and scripts, which can't rely on the database: one JSON line."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = {"kind": kind, "component": component, "summary": summary, "key": key, "severity": severity,
                "evidence": evidence or {}, "at": utc_now().isoformat()}
        with path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(line, default=str) + "\n")
    except OSError:
        logger.exception("Could not append host incident %s", kind)


def _new_lines(path: Path, *, skip_existing: bool) -> list[str]:
    """Lines added since the last import; the byte offset lives next to the file."""
    marker = path.with_name(path.name + ".imported")
    try:
        size = path.stat().st_size
    except OSError:
        return []
    try:
        offset = int(marker.read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        offset = size if skip_existing else 0
        marker.write_text(str(offset), encoding="utf-8")
    if offset > size:  # replaced or truncated
        offset = 0
    if offset == size:
        return []
    with path.open("rb") as source:
        source.seek(offset)
        data = source.read()
    complete = data.rfind(b"\n") + 1  # a half-written last line waits for the next import
    marker.write_text(str(offset + complete), encoding="utf-8")
    return data[:complete].decode("utf-8", errors="replace").splitlines()


async def import_host_incidents(path: Path = HOST_INCIDENTS) -> int:
    imported = 0
    for line in _new_lines(path, skip_existing=False):
        try:
            item = json.loads(line)
            seen = datetime.fromisoformat(item["at"]) if item.get("at") else None
            await record(str(item["kind"]), str(item["component"]), str(item["summary"]), key=item.get("key"),
                         severity=str(item.get("severity") or "medium"), evidence=item.get("evidence") or {},
                         seen_at=seen)
            imported += 1
        except (ValueError, KeyError, TypeError):
            logger.warning("Skipped an unreadable host incident line: %s", line[:200])
    return imported


async def import_deploy_outcomes(path: Path = DEPLOY_HISTORY) -> int:
    """A rolled-back or failed deploy is an incident; the history before the first import is old news."""
    imported = 0
    for line in _new_lines(path, skip_existing=True):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("action") != "deploy" or entry.get("outcome") not in {"rolled_back", "failed"}:
            continue
        commit = str(entry.get("commit") or "")[:12]
        verb = "was rolled back" if entry["outcome"] == "rolled_back" else "failed"
        await record("deploy_failed", "releases", f"The deploy of {commit or 'a release'} {verb}: "
                     f"{entry.get('reason') or 'no reason recorded'}", key=str(entry.get("id") or commit),
                     severity="high", evidence=entry)
        imported += 1
    return imported


def as_finding(row) -> dict[str, Any]:
    return {"id": row.id, "severity": row.severity, "component": row.component, "symptom": row.summary,
            "kind": row.kind, "count": row.count, "status": row.status, "classification": row.classification,
            "task_id": row.task_id, "first_seen_at": row.first_seen_at.isoformat(),
            "last_seen_at": row.last_seen_at.isoformat(), "evidence": row.evidence_json or {},
            "proposed_fix": PROPOSED_FIXES.get(row.kind, "Read the evidence and the logs around last_seen_at.")}


PROPOSED_FIXES = {
    "typed_reply_dropped": "The typed session closed before the reply arrived; check the live events for why it closed.",
    "typed_turn_failed": "Read the exception in the backend log at that time and reproduce the typed turn.",
    "response_watchdog_closed": ("The response watchdog closed the session; check what the response was doing "
                                 "(the tool in flight, the last event) and whether that should count as silence."),
    "live_update_rejected": "OpenAI refused one of Jarvis's own live updates; fix its size or shape where it is built.",
    "worker_died": "A task worker was stopped or died mid-run; the cause is in the evidence and the backend log.",
    "response_lost": "A provider disconnect dropped a response in flight; check the live events and provider logs.",
    "service_start_failed": "Read the service log and personal-host.err.log around that time; reproduce the start.",
    "service_crash_loop": "Read the service log; the last release may be broken (see debug_releases).",
    "host_start_failed": "Read jarvis-run.log and personal-host.err.log; the host stopped before it served.",
    "deploy_failed": "Read the release log the history names; fix the cause and deploy again.",
    "app_error": "Read the app's recent runs and errors; reproduce the function call.",
}


async def active(*, since_days: int = SHOWN_DAYS, include_resolved: bool = False, limit: int = 50) -> list[dict[str, Any]]:
    from app.db.session import session_scope
    from app.db.tables import Incident

    since = utc_now() - timedelta(days=since_days)
    query = select(Incident).where(Incident.last_seen_at >= since)
    if not include_resolved:
        query = query.where(Incident.status.in_(ACTIVE))
    async with session_scope() as session:
        rows = (await session.execute(query.order_by(Incident.last_seen_at.desc()).limit(limit))).scalars().all()
        return [as_finding(row) for row in rows]


async def prune(now: datetime | None = None) -> None:
    from app.db.session import session_scope
    from app.db.tables import Incident

    cutoff = (now or utc_now()) - timedelta(days=KEPT_DAYS)
    async with session_scope() as session:
        await session.execute(delete(Incident).where(Incident.last_seen_at < cutoff))


def needs_owner(finding: dict[str, Any]) -> bool:
    """Only what the owner must do or decide reaches them: setup, a fix that gave up, or a decision."""
    return finding.get("classification") == "setup" or finding.get("status") in {"unfixed", "waiting"}


async def health_report(*, limit: int = 10) -> dict[str, Any]:
    """Jarvis's check_health: open problems in one plain sentence each, and the fixes running for them."""
    from app.db.session import session_scope
    from app.db.tables import Incident, Task

    findings = (await active(limit=limit))
    problems = []
    async with session_scope() as session:
        for finding in findings:
            item = {"what": finding["symptom"], "since": finding["first_seen_at"], "times": finding["count"],
                    "status": finding["status"], "needs_you": needs_owner(finding)}
            if finding.get("task_id"):
                task = (await session.execute(select(Task).where(Task.id == finding["task_id"]))).scalar_one_or_none()
                if task is not None:
                    item["fix"] = {"task": task.title or task.goal[:80], "status": task.status}
            if finding.get("classification") == "setup":
                item["what_to_do"] = (finding.get("evidence") or {}).get("fix")
            problems.append(item)
        owner_facing = [finding["id"] for finding in findings if needs_owner(finding)]
        if owner_facing:
            for row in (await session.execute(select(Incident).where(Incident.id.in_(owner_facing)))).scalars():
                row.mentioned_at = row.mentioned_at or utc_now()
    return {"problems": problems, "all_clear": not problems,
            "speak": ("Say briefly that everything is fine." if not problems else
                      "Mention only problems with needs_you true, in a sentence each; say others are being "
                      "handled only if the user asked what Jarvis is fixing.")}


async def due_mentions(limit: int = 3) -> list[dict[str, Any]]:
    """Owner-facing incidents not yet mentioned: Jarvis says each once, at the next natural moment."""
    from app.db.session import session_scope
    from app.db.tables import Incident

    since = utc_now() - timedelta(days=SHOWN_DAYS)
    async with session_scope() as session:
        rows = (await session.execute(select(Incident).where(
            Incident.owner_facing.is_(True), Incident.mentioned_at.is_(None), Incident.last_seen_at >= since,
            Incident.status != "resolved").order_by(Incident.last_seen_at.desc()).limit(limit))).scalars().all()
        return [{"id": row.id, "what": row.summary, "kind": row.kind,
                 "mention": (row.evidence_json or {}).get("mention") or row.summary} for row in rows]


async def mark_mentioned(ids: list[str]) -> None:
    if not ids:
        return
    from app.db.session import session_scope
    from app.db.tables import Incident

    async with session_scope() as session:
        for row in (await session.execute(select(Incident).where(Incident.id.in_(ids)))).scalars():
            row.mentioned_at = row.mentioned_at or utc_now()


async def link_fix(incident_id: str, task_id: str) -> None:
    """A fix task now works on this incident; the healer follows it up."""
    from app.db.session import session_scope
    from app.db.tables import Incident

    async with session_scope() as session:
        row = await session.get(Incident, incident_id)
        if row is not None:
            row.status, row.task_id, row.classification = "fixing", task_id, row.classification or "code"
            row.fix_attempts += 1
