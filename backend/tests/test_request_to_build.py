"""Plan 21 stage 4: a request to build, in one go."""
from __future__ import annotations

from pathlib import Path

import pytest

from app import app_platform
from app.services.jarvis import file_reader
from app.services.jarvis.brain import restricted_brain_gateway
from app.services.tasks.service import task_service
from tests.test_app_builder import _app_tool, _build_workflow_enabled
from tests.test_app_platform import build


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: folder))
    return folder


@pytest.mark.asyncio
async def test_a_pasted_path_is_read_start_and_outline(home) -> None:
    short = home / "note.txt"
    short.write_text("café", encoding="utf-8")
    result = await _app_tool("read_file", {"path": f'"{short}"'})
    assert result["start"] == "café" and result["complete"] is True and "outline" not in result

    guide = home / "Food&Health" / "Build guide.md"
    guide.parent.mkdir()
    guide.write_text("# Guide\n```\n# not a heading\n```\n" + "x" * 5_000 + "\n## Data\n", encoding="utf-8")
    result = await _app_tool("read_file", {"path": str(guide)})
    assert result["complete"] is False and len(result["start"]) == file_reader.START_CHARACTERS
    assert result["outline"] == ["# Guide", "## Data"] and result["path"] == str(guide)
    assert (await _app_tool("read_file", {"path": guide.as_uri()}))["path"] == str(guide)

    (home / ".ssh").mkdir()
    (home / "secret.pem").write_text("x")
    listing = await _app_tool("read_file", {"path": str(home)})
    assert listing["entries"] == ["Food&Health/", "note.txt"]


@pytest.mark.asyncio
async def test_what_jarvis_never_reads(home, tmp_path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    for name in (".env", ".ssh/config", ".config/tool/hosts.yml", "AppData/Roaming/tool/token.json", "a.pem"):
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("secret-value")
        result = await _app_tool("read_file", {"path": str(path)})
        assert "error" in result and "start" not in result, name
    binary = home / "photo.bin"
    binary.write_bytes(b"\x89PNG\x00\x01")
    assert "not a text file" in (await _app_tool("read_file", {"path": str(binary)}))["error"]
    assert "outside" in (await _app_tool("read_file", {"path": str(outside)}))["error"]
    assert "outside" in (await _app_tool("read_file", {"path": str(home / "x" / ".." / ".." / "outside.txt")}))["error"]
    assert "no file" in (await _app_tool("read_file", {"path": str(home / "gone.md")}))["error"]
    for path in (r"\\server\share\a.md", "file://server/share/a.md", "notes.md", "", "//server/a"):
        assert "error" in await _app_tool("read_file", {"path": path}), path
    link = home / "link.txt"
    try:
        link.symlink_to(outside)
    except OSError:
        return  # this Windows account may not make links
    assert "outside" in (await _app_tool("read_file", {"path": str(link)}))["error"]


@pytest.mark.asyncio
async def test_a_build_that_names_its_document_starts_at_once(home, monkeypatch) -> None:
    _build_workflow_enabled(monkeypatch)
    guide = home / "Build guide.md"
    guide.write_text("# Guide")
    # A draft brief the router wrote anyway doesn't hold it up.
    started = await _app_tool("build_app", {"request": "A food tracker", "brief": "- Tracks food",
                                            "specification": f'"{guide}"'})
    assert started["state"] == "started" and started["started"] is True
    task = (await task_service.get_task(started["task_id"])).task
    assert task.status != "briefing"
    assert task.goal.startswith("Build a new app: A food tracker") and f'"{guide}"' in task.goal

    asking = await _app_tool("build_app", {"request": "A food tracker", "specification": str(guide),
                                           "brief": "- Which units?", "ask_first": True})
    assert asking["state"] == "briefed"
    await _app_tool("update_brief", {"task_reference": "this task", "brief": "- Grams"})
    task = (await task_service.get_task(asking["task_id"])).task
    assert str(guide) in task.goal and task.goal.endswith("\n- Grams")

    missing = await _app_tool("build_app", {"request": "A food tracker", "specification": str(home / "gone.md")})
    assert missing["state"] == "not_started" and "no file" in missing["error"]
    secret = home / ".env"
    secret.write_text("x")
    denied = await _app_tool("build_app", {"request": "A food tracker", "specification": str(secret)})
    assert denied["state"] == "not_started" and "task_id" not in denied


@pytest.mark.asyncio
async def test_a_repair_that_names_a_document_is_a_build_from_it(home, monkeypatch) -> None:
    _build_workflow_enabled(monkeypatch)
    await app_platform.install_package(build())
    guide = home / "Build guide.md"
    guide.write_text("# Guide")
    started = await _app_tool("fix_app", {"app": "notes", "problem": "Backups stop at 200", "specification": str(guide)})
    assert started["state"] == "started"
    goal = (await task_service.get_task(started["task_id"])).task.goal
    assert goal.startswith("Change the installed app Notes") and "Backups stop at 200" in goal
    assert f'(Specification: "{guide}"' in goal

    # Named only in the problem's words, as the router wrote it.
    worded = await _app_tool("fix_app", {"app": "notes", "problem": f"Complete it to match the guide at {guide}. Backups stop."})
    goal = (await task_service.get_task(worded["task_id"])).task.goal
    assert f'(Specification: "{guide}"' in goal
    other = home / "Other.md"
    other.write_text("x")
    two = await _app_tool("fix_app", {"app": "notes", "problem": f"Compare {guide} with {other}"})
    assert "Specification" not in (await task_service.get_task(two["task_id"])).task.goal
    assert file_reader.named_document(f"see {home / 'gone.md'} please") is None
    assert file_reader.named_document(f'the file "{guide}"') == str(guide)


@pytest.mark.asyncio
async def test_building_my_installed_app_changes_it(home, monkeypatch) -> None:
    _build_workflow_enabled(monkeypatch)
    await app_platform.install_package(build())
    guide = home / "Build guide.md"
    guide.write_text("# Guide")
    for request in ("Build the notes app from my guide", "Finish my Notes so it follows the guide"):
        started = await _app_tool("build_app", {"request": request, "specification": str(guide)})
        assert (await task_service.get_task(started["task_id"])).task.goal.startswith("Change the installed app Notes")
    other = await _app_tool("build_app", {"request": "Build a notes app for my mother"})
    assert (await task_service.get_task(other["task_id"])).task.goal.startswith("Build a new app")


@pytest.mark.asyncio
async def test_a_follow_up_while_briefing_edits_the_brief(monkeypatch) -> None:
    _build_workflow_enabled(monkeypatch)
    opened = await _app_tool("build_app", {"request": "A plant tracker", "brief": "- Watering", "ask_first": True})
    task_id = opened["task_id"]
    for _ in range(2):  # a repeated delivery adds nothing
        admission = await task_service.continue_task(task_id, content="Also photos", origin="test", idempotency_key="f")
        assert admission.task.status == "briefing"
    detail = await task_service.get_task(task_id)
    assert detail.task.goal == "Build a new app: A plant tracker\n- Watering\n- Also photos"
    assert len(detail.turns) == 1 and detail.turns[0].content == detail.task.goal

    said = await _app_tool("continue_task", {"task_reference": "this task", "content": "And a map", "intent_id": "map"})
    assert said["state"] == "briefed" and said["started"] is False
    assert (await _app_tool("update_brief", {"task_reference": "this task", "start": True}))["state"] == "started"
    # The same delivery after the start is still a replay, not a new message for the worker.
    await task_service.continue_task(task_id, content="Also photos", origin="test", idempotency_key="f")
    assert len((await task_service.get_task(task_id)).turns) == 1


@pytest.mark.asyncio
async def test_a_build_says_how_far_it_really_is(monkeypatch) -> None:
    from types import SimpleNamespace
    _build_workflow_enabled(monkeypatch)
    opened = await _app_tool("build_app", {"request": "Notes", "ask_first": True})
    assert (await _app_tool("get_task", {"task_reference": "this task"}))["state"] == "briefed"
    await _app_tool("update_brief", {"task_reference": "this task", "start": True})
    assert (await _app_tool("get_task", {"task_reference": "this task"}))["state"] == "started"

    detail = await task_service.get_task(opened["task_id"])
    done = SimpleNamespace(task=SimpleNamespace(status="completed"), runs=detail.runs, artifacts=[SimpleNamespace(
        content_json={"schema": "app-build.v1", "content": {"slug": "notes"}})])
    await app_platform.install_package(build())
    assert await restricted_brain_gateway._build_state(done) == "installed"
    await app_platform.uninstall("notes")
    assert await restricted_brain_gateway._build_state(done) == "uninstalled"
    done.task.status = "failed"
    assert await restricted_brain_gateway._build_state(done) == "failed"
    plain = SimpleNamespace(task=SimpleNamespace(status="completed"), runs=[], artifacts=[])
    assert await restricted_brain_gateway._build_state(plain) is None
