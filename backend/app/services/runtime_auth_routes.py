"""Subscription-first selection at a safe execution boundary, never voice admission."""
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import socket

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from app.db.session import session_scope
from app.db.tables import RuntimeCredentialLease, TaskAttempt, WorkerInstance, TaskEvent
from app.services.harness import harness, harness_order, route_harnesses
from app.services.harness.types import Harness
from app.services.windows_job import process_has_exited


@dataclass(frozen=True)
class AuthRoute:
    route: str
    reason: str
    profile: Path
    profile_key: str | None = None
    harness: str = "codex"


async def _claim_subscription(selected: Harness, *, owner_kind: str, owner_id: str, pid: int, stamp: int | str) -> str | None:
    """The credential lease key when this owner holds the subscription, else None."""
    subscription = selected.subscription_profile()
    key = sha256(str(subscription).casefold().encode()).hexdigest()
    async with session_scope() as session:
        # Recover an abandoned credential owner only after exact exit
        # proof. No TTL, heartbeat, or PID-only inference is sufficient.
        from sqlalchemy import update
        await session.execute(update(RuntimeCredentialLease).where(RuntimeCredentialLease.profile_key == key)
            .values(acquired_at=RuntimeCredentialLease.acquired_at))
        previous = await session.get(RuntimeCredentialLease, key)
        if (previous is not None and previous.host == socket.gethostname()
                and process_has_exited(previous.pid, int(previous.creation_stamp)) is True):
            await session.delete(previous)
            await session.flush()
        await session.execute(insert(RuntimeCredentialLease).values(profile_key=key,
            owner_kind=owner_kind, owner_id=owner_id, pid=pid, creation_stamp=str(stamp),
            host=socket.gethostname()).on_conflict_do_nothing(index_elements=["profile_key"]))
        lease = await session.get(RuntimeCredentialLease, key)
        if (lease.host == socket.gethostname() and lease.owner_kind == owner_kind
                and lease.owner_id == owner_id and lease.pid == pid and lease.creation_stamp == str(stamp)):
            return key
    return None


async def select_route(*, owner_kind: str, owner_id: str, pid: int, stamp: int | str,
                       api_profile: Callable[[Harness], Path], contained: bool,
                       unavailable: dict[str, str] | None = None,
                       harnesses: Iterable[Harness] | None = None) -> AuthRoute:
    """Every subscription in preference order, then every authorized API key."""
    candidates = list(harness_order() if harnesses is None else harnesses)
    unavailable = unavailable or {}
    reasons: dict[str, str] = {}
    for selected in candidates:
        subscription, desktop = selected.subscription_profile(), selected.desktop_profile()
        if subscription == desktop or subscription.is_relative_to(desktop) or desktop.is_relative_to(subscription):
            raise ValueError("Jarvis subscription profile must be separate from the desktop profile")
        if subscription == api_profile(selected).resolve():
            raise ValueError("Subscription and API profiles must be separate")
        reason = "subscription_disabled"
        if selected.id in unavailable:
            reason = unavailable[selected.id]
        elif selected.subscription_enabled():
            reason = "subscription_profile_unavailable"
            if contained and pid > 0 and stamp and selected.subscription_ready():
                if not selected.subscription_exclusive():
                    return AuthRoute("subscription", "eligible_subscription_owner", subscription, harness=selected.id)
                key = await _claim_subscription(selected, owner_kind=owner_kind, owner_id=owner_id, pid=pid, stamp=stamp)
                if key is not None:
                    return AuthRoute("subscription", "eligible_subscription_owner", subscription, key, selected.id)
                reason = "subscription_busy"
        reasons[selected.id] = reason
    for selected in candidates:
        profile = api_profile(selected)
        if selected.api_key() or (profile / selected.credential_file).is_file():
            return AuthRoute("api", reasons[selected.id], profile, harness=selected.id)
    raise RuntimeError(f"No authorized API fallback ({', '.join(reasons.values())})")


def profile_revision(selected: Harness) -> int | None:
    try:
        return selected.credential_path().stat().st_mtime_ns
    except OSError:
        return None


async def task_subscription_denials(task_id: str) -> dict[str, str]:
    # A terminal denial changes the NEXT explicit retry/continuation boundary.
    # The failed turn is never replayed here. Account refresh changes the private
    # profile revision; no credentials or token hashes are stored in task history.
    # A quota window that has reset no longer denies its subscription.
    async with session_scope() as session:
        events = (await session.execute(select(TaskEvent).where(TaskEvent.task_id == task_id,
            TaskEvent.event_type == "task.auth.unavailable").order_by(TaskEvent.sequence.desc()))).scalars().all()
    denials: dict[str, str] = {}
    now = datetime.now(timezone.utc).timestamp()
    for event in events:
        payload = event.payload_json
        identifier = payload["harness"]
        resets_at = payload.get("resets_at")
        if (identifier not in denials and payload.get("profile_revision") == profile_revision(harness(identifier))
                and not (resets_at and resets_at <= now)):
            denials[identifier] = payload.get("reason")
    return denials


async def release_stopped_owner(*, owner_kind: str, owner_id: str, pid: int | None = None) -> bool:
    """Exact Windows process exit is required; stale timestamps cannot release."""
    async with session_scope() as session:
        leases = (await session.execute(select(RuntimeCredentialLease).where(
            RuntimeCredentialLease.owner_kind == owner_kind, RuntimeCredentialLease.owner_id == owner_id))).scalars().all()
        for lease in leases:
            if (lease.host != socket.gethostname() or (pid is not None and lease.pid != pid)
                    or process_has_exited(lease.pid, int(lease.creation_stamp)) is not True):
                return False
        for lease in leases:
            await session.delete(lease)
        return True


async def worker_route(context, *, exclude: frozenset[str] = frozenset(),
                       unavailable: dict[str, str] | None = None) -> AuthRoute:
    async with session_scope() as session:
        attempt = await session.get(TaskAttempt, context.attempt_id)
        worker = await session.get(WorkerInstance, attempt.worker_id) if attempt and attempt.worker_id else None
        metadata = (worker.metadata_json or {}) if worker else {}
    return await select_route(owner_kind="worker", owner_id=worker.id if worker else context.attempt_id,
        pid=int(metadata.get("pid") or 0), stamp=metadata.get("process_creation_stamp") or 0,
        contained=bool(metadata.get("supervised")),
        unavailable=await task_subscription_denials(context.task_id) | (unavailable or {}),
        harnesses=[item for item in route_harnesses(context.execution_config) if item.id not in exclude],
        api_profile=lambda selected: selected.worker_api_profile(context.task_id))
