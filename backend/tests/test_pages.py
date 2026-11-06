from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from sqlalchemy import select

from app import app_platform
from app.app_platform.builtin import install_builtin_apps
from app.services.pages import generator, service
from app.services.pages.generator import Draft, PageError


PAGE = "<!doctype html><html><head><title>Lineup</title></head><body><h1>4-3-3</h1><p>Raya</p></body></html>"


@pytest_asyncio.fixture
async def installed():
    await install_builtin_apps()


def replies(monkeypatch, *answers):
    """The model, answering each call with the next reply; an exception is raised."""
    queue, calls = list(answers), []
    async def respond(instructions, content, name, schema):
        calls.append((name, content))
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(generator, "_respond", respond)
    return calls


def page(html=PAGE, title="Arsenal lineup"):
    return {"title": title, "summary": "The starting eleven.", "html": html}


def test_edits_apply_only_when_each_matches_one_place() -> None:
    assert generator.apply_edits("a b", [{"find": "a", "replace": "c"}, {"find": "b", "replace": "d"}]) == "c d"
    assert generator.apply_edits("a b", [{"find": "x", "replace": "c"}]) is None
    assert generator.apply_edits("a a", [{"find": "a", "replace": "c"}]) is None
    assert generator.apply_edits("a", [{"find": "", "replace": "c"}]) is None


def test_a_plain_page_escapes_the_text() -> None:
    draft = generator.plain_page("Lineup <b>", "First <script>\n\nSecond")
    assert "<script>" not in draft.html and "&lt;script&gt;" in draft.html and "<p>Second</p>" in draft.html


@pytest.mark.asyncio
async def test_a_page_is_created_changed_and_undone(monkeypatch, installed) -> None:
    calls = replies(monkeypatch, page(),
        {"title": "Arsenal lineup", "summary": "The starting eleven.", "edits": [{"find": "4-3-3", "replace": "4-2-3-1"}]})
    created = await service.create_page("Show the lineup")
    assert created.url == f"/apps/pages?collection=page&key={created.key}"
    assert (await app_platform.get_record("pages", "page", created.key))["value"]["html"] == PAGE
    await service.change_page("It is a 4-2-3-1", created.key)
    record = await app_platform.get_record("pages", "page", created.key)
    assert "4-2-3-1" in record["value"]["html"] and record["revision"] == 2
    assert calls[1][0] == "page_edits" and "It is a 4-2-3-1" in calls[1][1]
    await service.undo_page_change(created.key)
    assert "4-3-3" in (await app_platform.get_record("pages", "page", created.key))["value"]["html"]
    with pytest.raises(PageError, match="no earlier version"):
        await service.undo_page_change(created.key)


@pytest.mark.asyncio
async def test_a_change_that_does_not_apply_rewrites_the_page_once(monkeypatch, installed) -> None:
    rewritten = PAGE.replace("Raya", "Ramsdale")
    calls = replies(monkeypatch, page(), {"title": "Arsenal lineup", "summary": "", "edits": [{"find": "absent", "replace": "x"}]},
                    page(rewritten))
    created = await service.create_page("Show the lineup")
    await service.change_page("Replace the keeper", created.key)
    assert [name for name, _ in calls] == ["page", "page_edits", "page"]
    assert "Ramsdale" in (await app_platform.get_record("pages", "page", created.key))["value"]["html"]


@pytest.mark.asyncio
async def test_this_page_is_the_one_last_opened(monkeypatch, installed) -> None:
    replies(monkeypatch, page(title="First"), page(title="Second"),
            {"title": "First", "summary": "", "edits": [{"find": "Raya", "replace": "Seaman"}]})
    first = await service.create_page("One")
    await service.create_page("Two")
    await app_platform.record_view("pages", "page", first.key)
    assert (await service.change_page("Replace the keeper")).key == first.key
    assert (await service.find_page("second"))["value"]["title"] == "Second"


@pytest.mark.asyncio
async def test_a_stored_script_error_goes_along_with_the_next_change(monkeypatch, installed) -> None:
    calls = replies(monkeypatch, page(), {"title": "Arsenal lineup", "summary": "", "edits": [{"find": "Raya", "replace": "Seaman"}]})
    created = await service.create_page("Show the lineup")
    await app_platform.put_record("pages", "page_issue", created.key, {"revision": 1, "message": "x is not defined"})
    await service.change_page("Replace the keeper", created.key)
    assert "x is not defined" in calls[1][1]
    assert await app_platform.get_record("pages", "page_issue", created.key) is None


@pytest.mark.asyncio
async def test_a_task_result_survives_a_failed_render(monkeypatch, installed) -> None:
    replies(monkeypatch, PageError("no"))
    content = await service.render_task_result("Find the lineup", "Raya in goal.", title="Lineup")
    assert content["title"] == "Lineup" and "Raya in goal." in content["html"]


@pytest.mark.asyncio
async def test_a_model_failure_is_safe_to_say(monkeypatch, installed) -> None:
    async def down(*args, **kwargs):
        raise generator.httpx.ConnectError("secret host")
    monkeypatch.setattr(generator.httpx.AsyncClient, "post", down)
    with pytest.raises(PageError, match="could not be made"):
        await service.create_page("Anything")


def test_drafts_must_be_complete() -> None:
    with pytest.raises(PageError):
        generator._draft({"title": "", "html": PAGE})
    with pytest.raises(PageError):
        generator._draft({"title": "T", "html": "no markup"})
    assert generator._draft(page()) == Draft("Arsenal lineup", "The starting eleven.", PAGE)


@pytest.mark.asyncio
async def test_the_pages_package_passes_its_own_check(installed) -> None:
    from app.app_platform.builtin import builtin_root
    report = await app_platform.check_package(builtin_root() / "pages")
    assert report["ok"], report


@pytest.mark.asyncio
async def test_a_general_result_is_a_page_by_default_and_a_document_on_request(installed) -> None:
    from app.db.session import session_scope
    from app.db.tables import TaskResult
    from app.services.tasks.service import task_service
    from app.services.tasks.worker_coordinator import worker_coordinator
    from test_task_result_contract import claim, finish
    worker = await worker_coordinator.activate(process_identity="page-default")
    page_task = await task_service.dispatch(goal="Compare phones", origin_surface="test",
                                            idempotency_key="page-default", result_request={"mode": "new"})
    await finish(worker, page_task.task.id, await claim(worker, page_task.task.id), "Pixel is cheapest.")
    document = await task_service.dispatch(goal="Write an essay", origin_surface="test", idempotency_key="doc-asked",
                                           result_request={"mode": "new", "format": "document"})
    await finish(worker, document.task.id, await claim(worker, document.task.id), "An essay.")
    async with session_scope() as session:
        apps = {row.task_id: row for row in (await session.execute(select(TaskResult))).scalars().all()}
    assert apps[page_task.task.id].app_slug == "pages" and apps[document.task.id].app_slug == "documents"
    stored = await app_platform.get_record("pages", "page", apps[page_task.task.id].record_key)
    assert "Pixel is cheapest." in stored["value"]["html"]


@pytest.mark.asyncio
async def test_a_page_can_be_sent_as_a_link_without_changing_it(monkeypatch, installed) -> None:
    from contextlib import aclosing
    from httpx import ASGITransport
    from app.main import app
    from app.services.jarvis.brain import restricted_brain_gateway
    from test_phone_display import _paired_live_phone, _phone_reports
    replies(monkeypatch, page())
    created = await service.create_page("Show the lineup")
    device, _, live_session = await _paired_live_phone(ASGITransport(app=app))
    async with aclosing(device):
        reporter = asyncio.create_task(_phone_reports(device, "notified"))
        shown = await restricted_brain_gateway.execute(tool_name="show_page", arguments={"delivery": "link"},
            call_id="call-link", conversation_id="conversation-page", origin_turn_id=None,
            session_id=live_session["id"], generation=live_session["generation"])
        event = await reporter
    assert shown.output["page"] == created.key and shown.output["delivered_as"] == "notification"
    assert event["payload"]["delivery"] == "link"


def test_the_voice_catalog_offers_page_tools_and_the_router_prefers_them() -> None:
    from app.services.jarvis.openai_live_adapter import OpenAILiveAdapter
    from app.services.jarvis.tool_catalog import get_jarvis_tool_definitions
    tools = {tool["name"]: tool for tool in get_jarvis_tool_definitions("openai_live")}
    assert tools["create_page"]["parameters"]["required"] == ["brief"]
    assert tools["change_page"]["parameters"]["required"] == ["instruction"]
    assert "undo_page_change" in tools
    router = OpenAILiveAdapter._router_instructions({})
    assert "create_page" in router and "change_page" in router


@pytest.mark.asyncio
async def test_the_tool_makes_a_page_and_says_when_the_phone_did_not_confirm(monkeypatch, installed) -> None:
    from httpx import ASGITransport
    from contextlib import aclosing
    from app.main import app
    from app.services.jarvis import phone_display
    from app.services.jarvis.brain import restricted_brain_gateway
    from test_phone_display import _paired_live_phone, _phone_reports
    replies(monkeypatch, page(), page(title="Second"))
    device, _, live_session = await _paired_live_phone(ASGITransport(app=app))
    identity = {"conversation_id": "conversation-page", "origin_turn_id": None,
                "session_id": live_session["id"], "generation": live_session["generation"]}
    async with aclosing(device):
        reporter = asyncio.create_task(_phone_reports(device, "opened"))
        made = await restricted_brain_gateway.execute(tool_name="create_page",
            arguments={"brief": "Show the lineup"}, call_id="call-page", **identity)
        assert made.output["opened"] is True and made.output["delivered_as"] == "screen"
        assert (await reporter)["payload"]["path"] == made.output["url"]
        monkeypatch.setattr(phone_display, "CONFIRM_SECONDS", .05)
        unseen = await restricted_brain_gateway.execute(tool_name="create_page",
            arguments={"brief": "Another"}, call_id="call-page-2", **identity)
        assert unseen.output["opened"] is False and "did not confirm" in unseen.output["speak"]


@pytest.mark.asyncio
async def test_a_finished_page_opens_only_in_its_own_conversation(monkeypatch) -> None:
    from app.services.jarvis import phone_display
    shown = []
    async def show(**arguments):
        shown.append(arguments)
    monkeypatch.setattr(phone_display, "show", show)
    from app.db.session import session_scope
    from app.db.tables import Conversation, Task, TaskResult
    from app.services.tasks.service import task_service
    async with session_scope() as session:
        conversation = Conversation(title="Jarvis")
        session.add(conversation)
        await session.flush()
        conversation_id = conversation.id
    created = await task_service.dispatch(goal="Lineup", origin_surface="test", idempotency_key="finished-page")
    async with session_scope() as session:
        (await session.execute(select(Task).where(Task.id == created.task.id))).scalar_one().origin_conversation_id = conversation_id
        session.add(TaskResult(task_id=created.task.id, app_slug="pages", collection="page", record_key="k",
                               title="Lineup", execution_run_id=created.task.current_run_id))
    fact = {"task_id": created.task.id, "commentary": True, "event_type": "task.completed", "source_task_event_id": "e"}
    await phone_display._open_finished_page("session", 1, "conversation-b", fact)
    assert not shown
    await phone_display._open_finished_page("session", 1, conversation_id, fact)
    assert shown[0]["request_identity"] == "finished:e"
