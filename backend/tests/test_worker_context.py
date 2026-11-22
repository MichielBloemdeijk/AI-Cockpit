"""What a worker knows about Jarvis and the owner (plan 19, workstream D)."""
from __future__ import annotations

from pathlib import Path

import pytest

from app.config import settings
from app.services.agent_task_runtime import worker_instructions
from app.services.tasks import worker_context


@pytest.fixture
def knowledge(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "knowledge"
    (root / "notes").mkdir(parents=True)
    monkeypatch.setattr(settings, "knowledge_notes_dir", str(root / "notes"))
    (root / "owner.md").write_text("---\ntitle: Owner\n---\n\n- Home: Stein, Limburg.\n", encoding="utf-8")
    (root / "notes" / "README.md").write_text("# Notes\ntitle: library\n", encoding="utf-8")
    (root / "notes" / "library-stein.md").write_text(
        "---\ntitle: Library in Stein\nsummary: Bibliotheek Stein opening hours and phone.\n---\n- hours\n",
        encoding="utf-8")
    (root / "notes" / "nintendo.md").write_text(
        "---\ntitle: Nintendo account\nsummary: eShop purchases arrive from no-reply@accounts.nintendo.com.\n---\n",
        encoding="utf-8")
    return root


def test_a_task_gets_the_owner_profile_and_only_the_notes_that_match(knowledge) -> None:
    text = worker_context.task_context("Find the opening hours of the nearest public library")
    assert "Home: Stein, Limburg." in text
    assert "library-stein.md - Library in Stein: Bibliotheek Stein opening hours and phone." in text
    assert "nintendo" not in text.lower() and "README" not in text
    assert "nintendo.md" in worker_context.task_context("Find my last Nintendo eShop invoice")


def test_without_knowledge_a_task_gets_nothing_extra(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "knowledge_notes_dir", str(tmp_path / "empty" / "notes"))
    assert worker_context.task_context("Find the library") == ""


def test_every_worker_knows_it_is_jarvis_where_things_are_and_how_to_work(knowledge) -> None:
    text = worker_instructions(None, local_trusted=True, roots=(Path("ws"),))
    assert text.startswith("You are a task worker of Jarvis (AI Cockpit)")
    assert "docs/ARCHITECTURE.md" in text and str(settings.apps_path) in text and str(knowledge) in text
    assert "app_change" in text and "two different searches" in text and "owner.md" in text
