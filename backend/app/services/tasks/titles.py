"""A short, stable name for a task, generated once from its first request."""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import update

from app.db.session import session_scope
from app.db.tables import Task

logger = logging.getLogger(__name__)


class TaskTitleService:
    def __init__(self) -> None:
        self._pending: dict[str, asyncio.Task[None]] = {}

    async def generate_and_store(self, task_id: str, goal: str) -> None:
        from app.services.conversations.titles import conversation_title_service
        try:
            title = await conversation_title_service.generate_title(goal, subject="task")
            if not title:
                return
            async with session_scope() as session:
                # A title given at dispatch (or by an earlier attempt) is never replaced.
                await session.execute(update(Task).where(Task.id == task_id, Task.title.is_(None)).values(title=title))
        except Exception:
            logger.exception("Failed to generate a title for task %s", task_id)

    def schedule(self, task_id: str, goal: str) -> None:
        existing = self._pending.get(task_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(self.generate_and_store(task_id, goal))
        self._pending[task_id] = task
        task.add_done_callback(lambda _task: self._pending.pop(task_id, None))


task_title_service = TaskTitleService()
