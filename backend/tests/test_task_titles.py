from __future__ import annotations

from types import SimpleNamespace

import pytest

import app.services.conversations.titles as title_module
from app.services.conversations.chat_settings import chat_settings_service
from app.services.tasks.service import task_service
from app.services.tasks.titles import task_title_service


@pytest.fixture
def named(monkeypatch: pytest.MonkeyPatch) -> list[list]:
    prompts: list[list] = []

    async def model() -> str:
        return "test/model"

    async def structured(messages, *_args, **_kwargs):
        prompts.append(messages)
        return {"title": "  iPhone 18 vs Pixel 11 "}, SimpleNamespace(content="", usage=None)

    monkeypatch.setattr(chat_settings_service, "get_task_agent_model", model)
    monkeypatch.setattr(title_module, "chat_completion_structured", structured)
    return prompts


@pytest.mark.asyncio
async def test_a_task_is_named_after_what_it_is_about(named) -> None:
    created = await task_service.dispatch(goal="Compare the newest standard iPhone with the newest Pixel",
                                          origin_surface="test", idempotency_key="title-generated")
    assert created.task.title is None
    await task_title_service.generate_and_store(created.task.id, created.task.goal)
    assert (await task_service.get_task(created.task.id)).task.title == "iPhone 18 vs Pixel 11"
    assert "Name what the task is about" in named[0][0].content


@pytest.mark.asyncio
async def test_a_given_title_is_kept(named) -> None:
    created = await task_service.dispatch(goal="Find Arsenal's starting eleven", title=" Arsenal  Starting XI ",
                                          origin_surface="test", idempotency_key="title-given")
    assert created.task.title == "Arsenal Starting XI"
    await task_title_service.generate_and_store(created.task.id, created.task.goal)
    assert (await task_service.get_task(created.task.id)).task.title == "Arsenal Starting XI"
