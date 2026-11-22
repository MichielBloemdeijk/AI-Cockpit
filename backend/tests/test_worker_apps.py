"""Plan 18, workstream 4: workers use the owner's installed apps, asking first where the owner said so."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio

from app import app_platform
from app.app_platform.effects import set_mode
from app.jarvis_tasks import task_mcp
from app.main import app
from app.services.tasks.service import task_service
from app.services.tasks.worker_coordinator import worker_coordinator
from app.services.updates.notifications import quick_answers
from tests.test_app_functions import clippings


@pytest_asyncio.fixture(autouse=True)
async def external_clippings():
    for slug in ("pages", "recipes"):
        await app_platform.uninstall(slug)

    def external(manifest, _root):
        manifest["functions"]["fetch_page"]["effect"] = "external"

    await app_platform.install_package(clippings(external))


@pytest.fixture
def backend(monkeypatch):
    """The running Jarvis the task MCP server calls; here it records the calls."""
    calls: list[dict] = []

    def request(method, url, body=None, *, timeout=60):
        calls.append({"method": method, "url": url, "body": body})
        return {"apps": []} if method == "GET" else {"found": True, "ran": True, "ok": True}

    monkeypatch.setattr("app.services.test_instance.request", request)
    return calls


async def claimed(key: str):
    created = await task_service.dispatch(goal="Use my apps", origin_surface="test", idempotency_key=key)
    worker = await worker_coordinator.activate(process_identity=key)
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    return SimpleNamespace(task_id=created.task.id, run_id=claim.execution_run_id, attempt_id=claim.attempt_id,
                           claim_token=claim.claim_token, workspace=Path(claim.workspace_path)), worker


SEND = {"app": "clippings", "function": "fetch_page", "input": {"url": "https://www.example.org"},
        "operation_key": "fetch"}


@pytest.mark.asyncio
async def test_a_read_function_runs_at_once(backend) -> None:
    args, _ = await claimed("apps-read")
    result = await task_mcp._call("app_call", {"app": "clippings", "function": "daily_summary",
                                               "operation_key": "read"}, args)
    assert result["ran"] is True and backend[-1]["url"].endswith("/api/worker-apps/call")
    assert backend[-1]["body"]["function"] == "daily_summary"
    listed = await task_mcp._call("app_list", {}, args)
    assert listed == {"apps": []} and backend[-1]["method"] == "GET"


@pytest.mark.asyncio
async def test_an_ask_first_call_waits_for_the_owners_approval_of_that_exact_call(backend) -> None:
    args, worker = await claimed("apps-ask")
    waiting = await task_mcp._call("app_call", dict(SEND), args)
    assert waiting["status"] == "waiting_for_input" and backend == []
    detail = await task_service.get_task(args.task_id)
    question = detail.questions[0]
    assert question.permission_json["arguments"] == SEND["input"] and "Clippings" in question.question
    assert quick_answers(question) == ["Approve", "Deny"]

    await worker_coordinator.release_claim(worker.worker_id, args.attempt_id)
    await task_service.answer_question(args.task_id, waiting["question_id"], answer="Approve",
                                       idempotency_key="approve")
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    args.attempt_id, args.claim_token = claim.attempt_id, claim.claim_token
    assert (await task_mcp._call("app_call", dict(SEND), args))["ran"] is True
    assert len(backend) == 1
    # Once per operation key: the receipt comes back, the page isn't fetched again.
    assert (await task_mcp._call("app_call", dict(SEND), args))["ran"] is True
    assert len(backend) == 1
    # A different input is a different action: asked again.
    other = {**SEND, "input": {"url": "https://www.example.com"}, "operation_key": "fetch-2"}
    assert (await task_mcp._call("app_call", other, args))["status"] == "waiting_for_input"
    assert len(backend) == 1


@pytest.mark.asyncio
async def test_a_denied_or_disabled_call_never_runs(backend) -> None:
    args, worker = await claimed("apps-deny")
    waiting = await task_mcp._call("app_call", dict(SEND), args)
    await worker_coordinator.release_claim(worker.worker_id, args.attempt_id)
    await task_service.answer_question(args.task_id, waiting["question_id"], answer="Deny", idempotency_key="deny")
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    args.attempt_id, args.claim_token = claim.attempt_id, claim.claim_token
    assert "said no" in (await task_mcp._call("app_call", dict(SEND), args))["error"]
    await set_mode(await app_platform.find_app("clippings"), "fetch_page", "disabled")
    assert "disabled" in (await task_mcp._call("app_call", {**SEND, "operation_key": "x"}, args))["error"]
    await set_mode(await app_platform.find_app("clippings"), "fetch_page", "allow")
    assert (await task_mcp._call("app_call", {**SEND, "operation_key": "y"}, args))["ran"] is True
    assert len(backend) == 1


@pytest.mark.asyncio
async def test_the_backend_runs_a_function_for_a_worker_and_reports_setup_needs() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        assert (await client.get("/api/worker-apps")).status_code == 401
        await client.post("/api/auth/login", json={"password": ""})
        listed = (await client.get("/api/worker-apps")).json()["apps"]
        clipping = next(item for item in listed if item["app"] == "clippings")
        assert clipping["functions"]["fetch_page"]["changes_something_outside"] is True
        assert clipping["functions"]["fetch_page"]["permission"] == "ask_first"
        ran = (await client.post("/api/worker-apps/call", json={
            "app": "clippings", "function": "daily_summary", "task_id": "t1"})).json()
        assert ran["ran"] is True
    status = await app_platform.status("clippings")
    assert status["recent_runs"][0]["trigger"] == "task"


@pytest.mark.asyncio
async def test_a_failing_task_call_is_recorded_and_labelled_as_jarvis_own_bug() -> None:
    def broken(manifest, root):
        manifest["version"] = 2
        (root / "functions" / "daily_summary.py").write_text(
            "def handle(input, cockpit):\n    raise RuntimeError('Google API error 500: boom')\n", encoding="utf-8")

    await app_platform.install_package(clippings(broken))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.post("/api/auth/login", json={"password": ""})
        failed = (await client.post("/api/worker-apps/call", json={
            "app": "clippings", "function": "daily_summary", "task_id": "t1"})).json()
    assert failed["ok"] is False and failed["kind"] == "app_bug" and "app_change" in failed["next"]
    errors = await app_platform.recent_errors("clippings")
    assert errors and errors[0]["message"].startswith("Function daily_summary failed (task)")


@pytest.mark.asyncio
async def test_a_scope_error_is_setup_only_when_the_owner_did_not_grant_the_scope(monkeypatch) -> None:
    from app.api import worker_apps

    app_ = SimpleNamespace(slug="mail", manifest={"oauth": {"scopes": ["calendar.events"]}})
    error = "RuntimeError: Google API error 403: Request had insufficient authentication scopes."

    async def granted(slug):
        return {"scopes": ["openid", "calendar.events"]}

    monkeypatch.setattr("app.app_platform.oauth.connection", granted)
    assert (await worker_apps.failure_kind(app_, error))["kind"] == "app_bug"

    async def partial(slug):
        return {"scopes": ["openid"]}

    monkeypatch.setattr("app.app_platform.oauth.connection", partial)
    setup = await worker_apps.failure_kind(app_, error)
    assert setup["kind"] == "setup" and "connect" in setup["needs_you"]["what_to_do"].lower()
