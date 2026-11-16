"""The folders a task's attempt holds: its workspace and the project targets leased to it.

Workers edit with their own harness tools (plan 18); a lease says where a task
works and keeps two tasks out of one repository, and the write audit compares
the other project roots before and after a run.
"""
from __future__ import annotations

from pathlib import Path

from sqlalchemy import select

from app.config import settings
from app.db.session import session_scope
from app.db.tables import ResourceLease, TaskTarget, TaskAttempt
from app.services.tasks.service import task_service


async def authorized_roots(args) -> dict[str, Path]:
    await task_service.validate_execution_authority(args.task_id, attempt_id=args.attempt_id,
        execution_run_id=args.run_id, claim_token=args.claim_token)
    configured = [Path(value.strip()).resolve() for value in settings.task_project_roots.split(",") if value.strip()]
    async with session_scope() as session:
        attempt = await session.get(TaskAttempt, args.attempt_id)
        if attempt is None or attempt.workspace_path is None:
            raise ValueError("Task attempt has no workspace")
        workspace = Path(attempt.workspace_path).resolve()
        if args.workspace.resolve() != workspace:
            raise ValueError("Workspace does not match the durable attempt")
        roots = {"workspace": workspace}
        rows = (await session.execute(select(TaskTarget, ResourceLease).join(ResourceLease,
            (ResourceLease.task_id == TaskTarget.task_id)
            & (ResourceLease.resource_key == TaskTarget.resource_key)
            & (ResourceLease.resource_type == TaskTarget.resource_type)).where(
                TaskTarget.task_id == args.task_id, TaskTarget.mutable.is_(True),
                ResourceLease.owner_attempt_id == args.attempt_id,
                ResourceLease.claim_token == args.claim_token,
                ResourceLease.execution_run_id == args.run_id))).all()
        for target, lease in rows:
            if target.resource_type not in {"directory", "path", "workspace", "repository"}:
                continue
            raw = Path(target.resource_key)
            path = (raw if raw.is_absolute() else settings.home_root / raw).resolve()
            if not any(path == allowed or path.is_relative_to(allowed) for allowed in configured):
                continue
            if not path.is_dir() or lease.canonical_key != str(path).rstrip("\\/").casefold():
                raise ValueError("Project target changed since lease assignment")
            roots[target.id] = path
    return roots
