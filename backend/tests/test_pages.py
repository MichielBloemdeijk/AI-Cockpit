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
    service._locks.clear()  # a lock belongs to one event loop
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


def test_edits_can_change_every_match_and_tolerate_whitespace() -> None:
    assert generator.apply_edits("a b a", [{"find": "a", "replace": "c", "all": True}]) == "c b c"
    assert generator.apply_edits("<p>one\n  two</p>", [{"find": "one two", "replace": "three"}]) == "<p>three</p>"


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
async def test_an_edit_keeps_the_title_unless_it_names_a_new_one(monkeypatch, installed) -> None:
    replies(monkeypatch, {"title": "", "summary": "", "edits": [{"find": "Raya", "replace": "Seaman"}]})
    draft = await generator.change(Draft("Lineup", "The eleven.", PAGE), "Replace the keeper")
    assert (draft.title, draft.summary) == ("Lineup", "The eleven.") and "Seaman" in draft.html


@pytest.mark.asyncio
async def test_the_open_page_shows_a_change_is_under_way(monkeypatch, installed) -> None:
    seen = []
    async def respond(instructions, content, name, schema):
        if name == "page_edits":
            seen.append(await app_platform.get_record("pages", "page_status", created.key))
            return {"title": "", "summary": "", "edits": [{"find": "Raya", "replace": "Seaman"}]}
        return page()
    monkeypatch.setattr(generator, "_respond", respond)
    created = await service.create_page("Show the lineup")
    await service.change_page("Replace the keeper", created.key)
    assert seen[0]["value"]["message"] == "Changing…"
    assert await app_platform.get_record("pages", "page_status", created.key) is None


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
    assert content == {"title": "Lineup", "body": "Raya in goal."}


@pytest.mark.asyncio
async def test_exact_and_long_results_become_text_pages_without_the_model(monkeypatch, installed) -> None:
    calls = replies(monkeypatch)
    assert (await service.render_task_result("Goal", "Short.", title="T", exact=True))["body"] == "Short."
    long = "| a | b |\n" + "| 1 | 2 |\n" * 2000
    assert (await service.render_task_result("Goal", long, title="T", summary="Numbers."))["body"] == long
    tall = await service.render_task_result("Goal", "x" * 250_000, title="T")
    assert len(tall["body"]) == 200_000 and tall["body"].endswith(service.CUT_NOTE)
    assert not calls


@pytest.mark.asyncio
async def test_a_task_update_to_a_text_page_keeps_it_exact(monkeypatch, installed) -> None:
    calls = replies(monkeypatch)
    source = [{"url": "https://example.com", "label": "Example"}]
    await app_platform.put_record("pages", "page", "doc", {"title": "Doc", "body": "Old.", "sources": source})
    content = await service.render_task_result("Goal", "New.", title="Doc", record_key="doc")
    assert content == {"title": "Doc", "body": "New.", "sources": source} and not calls
    assert (await app_platform.get_record("pages", "page_version", "doc.1"))["value"]["body"] == "Old."


TEXT = "# Report\n\n## Prices\n\n| Item | Price |\n|---|---|\n| Tea | 3 |\n\n## Notes\n\nKeep this.\n"


def edits(*items):
    return {"title": "", "summary": "", "edits": [{"all": False, "section": False, **item} for item in items]}


@pytest.mark.asyncio
async def test_a_text_page_is_changed_in_its_markdown_and_undone(monkeypatch, installed) -> None:
    source = [{"url": "https://example.com", "label": "Example"}]
    await app_platform.put_record("pages", "page", "doc", {"title": "Report", "body": TEXT, "sources": source})
    calls = replies(monkeypatch, edits({"find": "| Tea | 3 |", "replace": "| Tea | 4 |"}))
    await service.change_page("Tea is 4", "doc")
    record = await app_platform.get_record("pages", "page", "doc")
    assert "| Tea | 4 |" in record["value"]["body"] and record["value"]["sources"] == source
    assert [name for name, _ in calls] == ["page_edits"] and "Tea is 4" in calls[0][1]
    await service.undo_page_change("doc")
    assert (await app_platform.get_record("pages", "page", "doc"))["value"] == {"title": "Report", "body": TEXT, "sources": source}


def test_a_whole_section_is_replaced_without_copying_it() -> None:
    changed = generator.apply_text_edits(TEXT, [{"find": "## Prices", "replace": "## Prices\n\nGone.", "section": True}])
    assert changed == "# Report\n\n## Prices\n\nGone.\n\n## Notes\n\nKeep this.\n"
    assert generator.apply_text_edits(TEXT, [{"find": "## Absent", "replace": "x", "section": True}]) is None
    assert generator.apply_text_edits(TEXT, [{"find": "## Notes", "replace": "## Notes\n\nNew.", "section": True}]).endswith("New.\n")


@pytest.mark.asyncio
async def test_a_text_edit_that_misses_is_tried_again_then_refused(monkeypatch, installed) -> None:
    await app_platform.put_record("pages", "page", "doc", {"title": "Report", "body": TEXT})
    calls = replies(monkeypatch, edits({"find": "absent", "replace": "x"}), edits({"find": "Keep this", "replace": "Changed"}))
    await service.change_page("Change the note", "doc")
    assert "absent" in calls[1][1] and "Changed" in (await app_platform.get_record("pages", "page", "doc"))["value"]["body"]
    replies(monkeypatch, edits({"find": "absent", "replace": "x"}), edits({"find": "absent", "replace": "x"}))
    with pytest.raises(PageError, match="could not be applied"):
        await service.change_page("Change the note", "doc")


@pytest.mark.asyncio
async def test_a_short_text_page_can_become_a_visual_page(monkeypatch, installed) -> None:
    await app_platform.put_record("pages", "page", "doc", {"title": "Report", "body": TEXT})
    calls = replies(monkeypatch, edits(), page(title="Report"))
    await service.change_page("Make this a visual page", "doc")
    value = (await app_platform.get_record("pages", "page", "doc"))["value"]
    assert [name for name, _ in calls] == ["page_edits", "page"] and "html" in value and "body" not in value
    await service.undo_page_change("doc")
    assert (await app_platform.get_record("pages", "page", "doc"))["value"]["body"] == TEXT


@pytest.mark.asyncio
async def test_a_page_holds_exactly_one_kind_of_content(installed) -> None:
    for value in ({"title": "T"}, {"title": "T", "html": "<p>", "body": "x"}):
        with pytest.raises(app_platform.RecordError):
            await app_platform.put_record("pages", "page", "bad", value)


LONG = "# Report\n\nOpening words.\n\n" + "".join(f"## Part {n}\n\n" + "Some text here. " * 300 + "\n\n" for n in range(1, 5))


async def finished_redesign(key: str) -> None:
    await asyncio.gather(*[task for name, task in service._redesigns.items() if name == key])


@pytest.mark.asyncio
async def test_a_long_page_is_redesigned_in_the_background_and_undone(monkeypatch, installed) -> None:
    await app_platform.put_record("pages", "page", "doc", {"title": "Report", "body": LONG})
    release = asyncio.Event()
    async def respond(instructions, content, name, schema):
        if name == "page_edits":
            return edits()
        await release.wait()
        part = content.split("## Part ")[1][0] if "## Part " in content else "opening"
        return {"html": f"<div class='p{part}'>Designed {part}</div>"}
    monkeypatch.setattr(generator, "_respond", respond)
    changed = await service.change_page("Make it visual", "doc")
    assert changed.note == service.BACKGROUND_NOTE and "doc" in service._redesigns
    with pytest.raises(PageError, match="still being redesigned"):
        await service.change_page("Make it visual again", "doc")
    await asyncio.sleep(0)
    assert (await app_platform.get_record("pages", "page", "doc"))["value"]["body"] == LONG
    release.set()
    await finished_redesign("doc")
    body = (await app_platform.get_record("pages", "page", "doc"))["value"]["body"]
    assert body.startswith("# Report\n\nOpening words.") and body.count("```page-html") == 4 and "Designed 3" in body and "Some text here" not in body
    assert await app_platform.get_record("pages", "page_status", "doc") is None
    await service.undo_page_change("doc")
    assert (await app_platform.get_record("pages", "page", "doc"))["value"]["body"] == LONG


@pytest.mark.asyncio
async def test_a_section_that_fails_or_changed_stays_as_it_is(monkeypatch, installed) -> None:
    monkeypatch.setattr(service, "FAILURE_SHOWN_SECONDS", 0)
    await app_platform.put_record("pages", "page", "doc", {"title": "Report", "body": LONG})
    async def respond(instructions, content, name, schema):
        if name == "page_edits":
            return edits()
        if "## Part 2" in content:
            raise PageError("no")
        if "## Part 3" in content:
            async with service._locks["doc"]:  # as a change_page said meanwhile would
                record = await app_platform.get_record("pages", "page", "doc")
                await app_platform.put_record("pages", "page", "doc", {**record["value"],
                    "body": record["value"]["body"].replace("## Part 3", "## Part three")})
        return {"html": "<div>Designed</div>"}
    monkeypatch.setattr(generator, "_respond", respond)
    await service.change_page("Make it visual", "doc")
    await finished_redesign("doc")
    body = (await app_platform.get_record("pages", "page", "doc"))["value"]["body"]
    assert "## Part 2" in body and "## Part three" in body and "## Part 1" not in body


def test_sections_share_the_room_left_on_the_page() -> None:
    assert generator.section_budget("x" * 100_000, 10) == 10_000
    assert generator.section_budget("x" * 199_000, 10) == generator.MIN_SECTION_BUDGET


@pytest.mark.asyncio
async def test_undo_stops_a_redesign_under_way(monkeypatch, installed) -> None:
    await app_platform.put_record("pages", "page", "doc", {"title": "Report", "body": LONG})
    async def respond(instructions, content, name, schema):
        if name == "page_edits":
            return edits()
        await asyncio.sleep(30)
    monkeypatch.setattr(generator, "_respond", respond)
    await service.change_page("Make it visual", "doc")
    await asyncio.sleep(.05)
    await service.undo_page_change("doc")
    await asyncio.sleep(.05)
    assert not service._redesigns
    assert (await app_platform.get_record("pages", "page", "doc"))["value"]["body"] == LONG
    assert await app_platform.get_record("pages", "page_status", "doc") is None


@pytest.mark.asyncio
async def test_a_failed_redesign_is_shown_on_the_page(monkeypatch, installed) -> None:
    monkeypatch.setattr(service, "FAILURE_SHOWN_SECONDS", 0)
    shown = []
    set_status = service._set_status
    async def record_status(key, message):
        shown.append(message)
        await set_status(key, message)
    monkeypatch.setattr(service, "_set_status", record_status)
    await app_platform.put_record("pages", "page", "doc", {"title": "Report", "body": LONG})
    async def respond(instructions, content, name, schema):
        if name == "page_edits":
            return edits()
        raise PageError("no")
    monkeypatch.setattr(generator, "_respond", respond)
    await service.change_page("Make it visual", "doc")
    await finished_redesign("doc")
    assert shown[-1] == "The redesign failed."
    assert (await app_platform.get_record("pages", "page", "doc"))["value"]["body"] == LONG
    assert await app_platform.get_record("pages", "page_status", "doc") is None


@pytest.mark.asyncio
async def test_a_long_visual_page_is_rewritten_in_the_background(monkeypatch, installed) -> None:
    tall = PAGE + "<!--" + "x" * 20_000 + "-->"
    await app_platform.put_record("pages", "page", "wide", {"title": "Wide", "html": tall})
    replies(monkeypatch, {"title": "", "summary": "", "edits": [{"find": "absent", "replace": "x"}]}, page(PAGE.replace("Raya", "Seaman")))
    assert (await service.change_page("Redo it", "wide")).note == service.BACKGROUND_NOTE
    await finished_redesign("wide")
    assert "Seaman" in (await app_platform.get_record("pages", "page", "wide"))["value"]["html"]


def test_sections_rebuild_the_document_and_skip_what_should_stay() -> None:
    assert "".join(generator.sections(LONG)) == LONG
    assert generator.sections(LONG)[1].startswith("## Part 1")
    assert not generator.worth_designing("## Only a heading\n")
    assert not generator.worth_designing("## Big\n\n" + "x" * 13_000)
    assert not generator.worth_designing("## Chart\n\n```page-html\n<svg></svg>\n```\n")


@pytest.mark.asyncio
async def test_a_model_failure_is_safe_to_say(monkeypatch, installed) -> None:
    async def down(*args, **kwargs):
        raise generator.httpx.ConnectError("secret host")
    monkeypatch.setattr(generator.httpx.AsyncClient, "post", down)
    with pytest.raises(PageError, match="could not be made"):
        await service.create_page("Anything")


@pytest.mark.asyncio
async def test_workers_get_a_flat_publish_schema(installed) -> None:
    from app.services.results.types import PAGE_OUTPUT, publish_schema
    schema = await publish_schema(PAGE_OUTPUT)
    assert "oneOf" not in schema and "body" in schema["properties"]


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
    assert apps[page_task.task.id].app_slug == "pages" and apps[document.task.id].app_slug == "pages"
    stored = await app_platform.get_record("pages", "page", apps[document.task.id].record_key)
    assert stored["value"]["body"] == "An essay."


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
