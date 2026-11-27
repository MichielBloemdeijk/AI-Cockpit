"""The healer: Jarvis fixes what it notices in itself, without the owner where it can.

docs/jarvis-tasks/17-self-debugging.md, workstream A. Every minute it imports
what the supervisor and the release history recorded, then looks at incidents:

- **classify** each new one: `code` (something in Jarvis is wrong), `setup`
  (only the owner can fix it), `transient` (a provider hiccup that didn't
  repeat) or `owned` (a failed deploy its own task is already handling);
- **start one fix** for the open `code` incidents in the core: a
  `change_core@1` task whose request is the evidence, started without asking
  and silent (it shows in the task list). One runs at a time; incidents seen
  meanwhile wait for its outcome. App errors start `fix_app` repairs through
  `app_repair.py`, which uses the same incidents;
- **follow up**: a fix task that completed resolves its incidents (they reopen
  if they come back); one that gave up, or an incident that came back after two
  fixes, becomes `unfixed` and owner-facing, so Jarvis mentions it once.

Nothing here retries in a loop: an unfixed incident is not tried again until
new evidence opens it again.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from hashlib import sha256
import logging

from sqlalchemy import select

from app.timestamps import utc_now

logger = logging.getLogger(__name__)

TICK_SECONDS = 60
CORE_WORKFLOW = "change_core@1"
# Debugging needs more thought than a routine change; a fix that gives up early costs more than the reasoning.
MAX_FIX_ATTEMPTS = 2
TRANSIENT_REPEATS = 3          # a transient-looking failure that repeats this often is treated as code
QUIET_RESOLVES = timedelta(days=1)
APP_KINDS = {"app_error", "app_setup"}
_TRANSIENT = ("Timeout", "ConnectError", "ConnectTimeout", "ReadError", "RemoteProtocolError", " 502", " 503",
              " 504", " 429", "overloaded", "rate limit", "temporarily")
ACTIVE_TASK = {"queued", "waiting_for_worker", "running", "waiting_for_input", "waiting_until", "paused", "briefing"}


def classify(kind: str, count: int, evidence: dict) -> str:
    if kind == "app_setup":
        return "setup"
    if kind == "deploy_failed" and evidence.get("task"):
        return "owned"  # the task that asked for the deploy reads its outcome and fixes it
    if kind == "core_unmerged":
        return "waiting"
    if kind == "worker_wrote_outside":
        return "owned"  # a record of what a task did, shown with that task; nothing to fix
    if kind == "worker_died":
        return "code" if count > 1 else "transient"  # once: the orchestrator retries it; the same task again: ours
    if kind == "response_lost" and evidence.get("error_type") == "invalid_request_error":
        return "code"  # a request of Jarvis's own was refused: a retry can't help
    if "insufficient_quota" in str(evidence.get("error") or ""):
        return "setup"  # only the owner can add credit
    if kind in {"response_lost", "typed_turn_failed", "voice_turn_failed"} and count < TRANSIENT_REPEATS:
        text = f"{evidence.get('error') or ''} {evidence.get('reason') or ''}"
        if kind == "response_lost" or any(marker in text for marker in _TRANSIENT):
            return "transient"
    return "code"


def fix_goal(rows) -> str:
    lines = "; ".join(f"[{row.id[:8]}] {row.summary} (x{row.count}, last {row.last_seen_at:%Y-%m-%d %H:%M} UTC)"
                      for row in rows)
    return ("Jarvis noticed a problem in itself; find the cause and fix it so it doesn't happen again. "
            f"Incidents: {lines}. Start with debug_findings for their evidence. Nobody asked for this: decide "
            "everything yourself and ask the owner only for a significant subjective decision (architecture or "
            "how Jarvis behaves). If it turns out not to be a real problem, say why and finish.")


class Healer:
    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stop: asyncio.Event | None = None

    async def start(self) -> None:
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="jarvis-healer")

    async def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = self._stop = None

    async def _run(self) -> None:
        while self._stop is not None and not self._stop.is_set():
            try:
                await self.tick()
            except Exception:  # noqa: BLE001 - the healer must outlive any one bad incident
                logger.exception("Healer tick failed")
            try:
                await asyncio.wait_for(self._stop.wait(), TICK_SECONDS)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> None:
        from app.services import incidents
        await incidents.import_host_incidents()
        await incidents.import_deploy_outcomes()
        await self.follow_up()
        await self.classify_new()
        await self.heal_core()
        await incidents.prune()

    # --- steps --------------------------------------------------------------------

    async def classify_new(self) -> None:
        from app.db.session import session_scope
        from app.db.tables import Incident

        now = utc_now()
        async with session_scope() as session:
            rows = (await session.execute(select(Incident).where(Incident.status == "open"))).scalars().all()
            for row in rows:
                if row.classification in (None, "transient"):
                    # A transient one is looked at again as it repeats.
                    row.classification = classify(row.kind, row.count, row.evidence_json or {})
                last = row.last_seen_at if row.last_seen_at.tzinfo else row.last_seen_at.replace(tzinfo=now.tzinfo)
                if row.classification in {"transient", "owned", "setup"} and now - last > QUIET_RESOLVES:
                    row.status, row.resolved_at = "resolved", now

    async def heal_core(self) -> list[str]:
        """Start one fix task for the open code incidents in the core; returns the incidents it covers."""
        from app.db.session import session_scope
        from app.db.tables import Incident
        from app.services.tasks.service import task_service

        async with session_scope() as session:
            fixing = (await session.execute(select(Incident).where(
                Incident.status == "fixing", Incident.kind.not_in(APP_KINDS)))).scalars().first()
            if fixing is not None:
                return []  # one fix at a time; what happens meanwhile waits for its outcome
            rows = (await session.execute(select(Incident).where(
                Incident.status == "open", Incident.classification == "code", Incident.kind.not_in(APP_KINDS))
                .order_by(Incident.last_seen_at.desc()).limit(10))).scalars().all()
            for row in rows:
                if row.fix_attempts >= MAX_FIX_ATTEMPTS:
                    row.status, row.owner_facing = "unfixed", True
                    row.evidence_json = {**(row.evidence_json or {}), "mention": (
                        f"I tried {row.fix_attempts} times to fix this and it keeps happening: {row.summary}")}
            rows = [row for row in rows if row.fix_attempts < MAX_FIX_ATTEMPTS]
            if not rows:
                return []
            ids = [row.id for row in rows]
            key = sha256(",".join(sorted(f"{row.fingerprint}:{row.fix_attempts}" for row in rows)).encode()).hexdigest()
            goal = fix_goal(rows)
        try:
            snapshot = await task_service.dispatch(
                goal=goal, origin_surface="healer", execution_kind="workflow",
                execution_config={"definition": CORE_WORKFLOW},
                presentation_policy="silent",
                idempotency_key=f"heal:{key[:32]}", title="Fix: " + rows[0].summary[:100])
        except ValueError as error:
            logger.info("The healer can't start a core fix: %s", error)  # change_core is not enabled
            return []
        async with session_scope() as session:
            for row in (await session.execute(select(Incident).where(Incident.id.in_(ids)))).scalars():
                row.status, row.task_id = "fixing", snapshot.task.id
                row.fix_attempts += 1
        logger.info("The healer started %s for %d incident(s)", snapshot.task.id, len(ids))
        return ids

    async def follow_up(self) -> None:
        """Resolve incidents whose fix completed; mark the rest unfixed once their fix gave up."""
        from app.db.session import session_scope
        from app.db.tables import Incident, Task

        now = utc_now()
        async with session_scope() as session:
            rows = (await session.execute(select(Incident).where(Incident.status == "fixing"))).scalars().all()
            for row in rows:
                task = None
                if row.task_id:
                    task = (await session.execute(select(Task).where(Task.id == row.task_id))).scalar_one_or_none()
                if task is not None and task.status in ACTIVE_TASK:
                    continue
                if task is not None and task.status == "completed":
                    row.status, row.resolved_at = "resolved", now
                elif task is not None and task.status == "interrupted":
                    # A restart (often a deploy) cut it off, which isn't giving up: start it again; the
                    # attempt still counts, so this can't loop.
                    row.status, row.task_id = "open", None
                else:
                    row.status = "unfixed"
                    background = row.kind not in APP_KINDS or (row.evidence_json or {}).get("background")
                    row.owner_facing = bool(background)
                    reason = (task.status_reason if task is not None else None) or "the fix task is gone"
                    row.evidence_json = {**(row.evidence_json or {}), "mention": (
                        f"I couldn't fix a problem myself: {row.summary} ({reason[:200]})")}


healer = Healer()
