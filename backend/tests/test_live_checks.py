"""Live checks for workers: app calls, test turns and the test instance (plan 17, stage 3)."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio

from app import app_platform
from app.config import settings
from app.main import app
from app.services.jarvis.openai_live_adapter import openai_live_adapter
from tests.test_app_functions import clippings


@pytest_asyncio.fixture(autouse=True)
async def without_builtin_apps():
    for slug in ("pages", "recipes"):
        await app_platform.uninstall(slug)


@pytest_asyncio.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as http:
        await http.post("/api/auth/login", json={"password": ""})
        yield http


def _call(name: str, arguments: dict, call_id: str) -> dict:
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": json.dumps(arguments)}


@pytest.fixture
def router(monkeypatch):
    delegation = openai_live_adapter.client_delegation
    monkeypatch.setattr(delegation, "history", [])
    monkeypatch.setattr(delegation, "history_path", None)
    script: list[dict] = []
    seen: list[list] = []

    async def call_backend(config, inputs, previous=None):
        seen.append(inputs)
        return script.pop(0)

    monkeypatch.setattr(delegation, "call_backend", call_backend)
    return script, seen


@pytest.mark.asyncio
async def test_debug_needs_an_owner_session() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as anonymous:
        response = await anonymous.post("/api/debug/app-call", json={"app": "x", "function": "y", "task_id": "t"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_a_worker_runs_an_apps_read_function_but_never_an_external_one(client) -> None:
    def external(manifest, _root):
        manifest["functions"]["fetch_page"]["effect"] = "external"

    await app_platform.install_package(clippings(external))
    ran = (await client.post("/api/debug/app-call", json={
        "app": "clippings", "function": "daily_summary", "task_id": "t1"})).json()
    assert ran["ran"] is True and ran["ok"] is True and ran["seconds"] >= 0
    status = await app_platform.status("clippings")
    assert status["recent_runs"][0]["trigger"] == "worker"
    refused = (await client.post("/api/debug/app-call", json={
        "app": "clippings", "function": "fetch_page", "input": {"url": "https://www.example.org"},
        "task_id": "t1"})).json()
    assert refused["ran"] is False and "never run" in refused["error"]
    missing = (await client.post("/api/debug/app-call", json={"app": "nope", "function": "x", "task_id": "t1"})).json()
    assert missing["found"] is False


@pytest.mark.asyncio
async def test_an_isolated_test_turn_reads_for_real_and_writes_nothing(client, router) -> None:
    script, seen = router
    await app_platform.install_package(clippings())
    script += [
        {"id": "r1", "output": [_call("list_apps", {}, "c1")], "usage": {"input_tokens": 100, "output_tokens": 5}},
        {"id": "r2", "output": [_call("dispatch_task", {"goal": "Research soups", "intent_id": "i1"}, "c2")],
         "usage": {"input_tokens": 120, "output_tokens": 6}},
        {"id": "r3", "output": [_call("finish_delegation", {"kind": "answer", "text": "You have Clippings.",
                                                            "task_ids": []}, "c3")]},
    ]
    response = await client.post("/api/debug/test-turn", json={
        "text": "Which apps do I have? And research soups.", "task_id": "task-1", "idempotency_key": "k1"})
    turn = response.json()
    assert response.status_code == 200 and turn["reply"] == "You have Clippings." and turn["isolated"] is True
    listed, dispatched = turn["tool_calls"]
    assert listed["name"] == "list_apps" and listed["real"] is True
    assert "Clippings" in json.dumps(listed["result"])
    assert dispatched["real"] is False and dispatched["result"]["result"]["would_have"]["tool"] == "dispatch_task"
    assert turn["usage"]["input_tokens"] == 220 and "Not covered: the coordinator" in turn["covers"]
    # Nothing reached the owner: no task, no conversation, no delegation history.
    from sqlalchemy import func, select
    from app.db.session import session_scope
    from app.db.tables import ConversationMessage, Task
    async with session_scope() as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 0
        assert await session.scalar(select(func.count()).select_from(ConversationMessage)) == 0
    assert openai_live_adapter.client_delegation.history == []

    # The test conversation remembers its own turns.
    script.append({"id": "r4", "output": [_call("finish_delegation", {"kind": "answer", "text": "Yes.",
                                                                      "task_ids": []}, "c4")]})
    await client.post("/api/debug/test-turn", json={"text": "Sure?", "task_id": "task-1", "idempotency_key": "k2"})
    assert {"role": "user", "content": "Which apps do I have? And research soups."} in seen[-1]


@pytest.mark.asyncio
async def test_on_a_test_instance_a_test_turn_takes_the_whole_path(client, router, monkeypatch) -> None:
    script, _ = router
    monkeypatch.setattr(settings, "jarvis_instance", "test")
    monkeypatch.setattr(settings, "jarvis_typed_adapter", "jarvis_text")
    script.append({"id": "r1", "output": [_call("finish_delegation", {"kind": "answer", "text": "Inbox is empty.",
                                                                      "task_ids": []}, "c1")]})
    turn = (await client.post("/api/debug/test-turn", json={
        "text": "What's in my inbox?", "task_id": "task-2", "idempotency_key": "k3"})).json()
    assert turn["instance"] == "test" and turn["reply"] == "Inbox is empty." and turn["answered"] is True
    assert turn["late"] is False and turn["incidents"] == [] and turn["events"]


@pytest.mark.asyncio
async def test_a_test_instance_never_runs_external_functions(monkeypatch) -> None:
    def external(manifest, _root):
        manifest["functions"]["daily_summary"]["effect"] = "external"

    await app_platform.install_package(clippings(external))
    monkeypatch.setattr(settings, "jarvis_instance", "test")
    result = await app_platform.run_function("clippings", "daily_summary", None, trigger="call")
    assert not result.ok and "test instance never runs it" in result.error


def test_the_test_instance_copies_data_and_fences_everything(tmp_path: Path, monkeypatch) -> None:
    from app.services import test_instance
    from app.services.test_instance import FENCE, TestInstance

    source = tmp_path / "home/backend/data"
    source.mkdir(parents=True)
    with sqlite3.connect(source / "ai_cockpit_jarvis.db") as connection:
        connection.execute("CREATE TABLE t (x)")
        connection.execute("INSERT INTO t VALUES (1)")
    with sqlite3.connect(source / "apps.db") as connection:
        connection.execute("CREATE TABLE a (x)")
    (source / "apps/notes/1").mkdir(parents=True)
    (source / "apps/notes/1/cockpit-app.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{(source / 'ai_cockpit_jarvis.db').as_posix()}")
    monkeypatch.setattr(settings, "apps_database_url", f"sqlite+aiosqlite:///{(source / 'apps.db').as_posix()}")
    monkeypatch.setattr(settings, "apps_dir", str(source / "apps"))
    monkeypatch.setattr(settings, "app_files_dir", str(source / "app-files"))

    instance = TestInstance(tmp_path / "workspace", "task-3")
    instance._copy_data()
    copied = instance.root / "backend/data"
    with sqlite3.connect(copied / "ai_cockpit_jarvis.db") as connection:
        assert connection.execute("SELECT x FROM t").fetchall() == [(1,)]
    assert (copied / "apps.db").exists() and (copied / "apps/notes/1/cockpit-app.json").exists()
    assert instance.debug_home().database == copied / "ai_cockpit_jarvis.db"
    assert not instance.running() and instance.status()["data_copied"]
    with pytest.raises(ValueError, match="core_checkout"):
        instance.start()
    # What reaches the owner or the outside world is off.
    assert FENCE["JARVIS_INSTANCE"] == "test" and FENCE["TASK_POOL_ENABLED"] == "false"
    assert {"APP_RUNTIME_ENABLED", "HEALER_ENABLED", "WEB_PUSH_ENABLED", "TASK_ORCHESTRATION_ENABLED"} <= set(FENCE)
    assert test_instance.RUNNING_URL == "http://127.0.0.1:8000"
