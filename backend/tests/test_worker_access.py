"""Plan 18: workers' own file and shell tools, everywhere except credential stores and system folders."""
from pathlib import Path

import pytest

from app.config import settings
from app.services.harness.claude import ClaudeSession, builtin_tools
from app.services.harness.codex import worker_overrides
from app.services.harness.types import ToolServer, WorkerRequest
from app.services.tasks.worker_access import denied
from app.services.tasks.worker_tool_policy import WorkerPolicy, sandbox_policy

TRUSTED = {"tools": ["native.local", "native.research"], "approved_skills": [], "command_network": True,
           "local_execution_mode": "trusted"}


def request(tmp_path: Path, *, trusted: bool = True) -> WorkerRequest:
    async def started(*_):
        return None
    return WorkerRequest(route="subscription", profile=tmp_path / "profile", workspace=tmp_path / "workspace",
        scratch=tmp_path / "scratch", server=ToolServer("jarvis_task", "python", (), ("task_finish",)),
        resolved=TRUSTED, local_enabled=False, local_trusted=trusted, roots=(tmp_path / "workspace",),
        on_action_started=started)


def test_credential_stores_are_denied_and_everything_else_is_open(tmp_path):
    home = Path.home()
    assert denied(tmp_path / "notes.txt") is None
    assert denied(Path("D:/Photos/2026/trip.jpg")) is None
    assert denied(tmp_path / ".env.example") is None
    for path in (tmp_path / ".env", tmp_path / ".env.local", tmp_path / "server.pem", home / ".ssh" / "config",
                 home / ".aws" / "credentials", home / ".claude" / "settings.json",
                 settings.claude_profiles_path / "task" / ".credentials.json",
                 settings.data_root / "data" / "apps.db"):
        if path.name == "apps.db" and not path.exists():
            continue  # The databases are denied once they exist.
        assert denied(path), path


def test_system_folders_are_readable_but_never_written():
    assert denied(Path("C:/Windows/System32/drivers/etc/hosts")) is None
    assert "system folder" in denied(Path("C:/Windows/System32/drivers/etc/hosts"), write=True)
    assert "system folder" in denied(Path("C:/Program Files/App/config.ini"), write=True)


def test_extra_denied_paths_come_from_the_setting(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "task_deny_paths", str(tmp_path / "private"))
    assert denied(tmp_path / "private" / "diary.md")
    assert denied(tmp_path / "public" / "notes.md") is None


def test_trusted_mode_gives_the_harnesses_their_own_tools(tmp_path):
    assert {"Read", "Grep", "Edit", "Write", "Bash", "PowerShell"} <= set(builtin_tools(TRUSTED, local=True))
    assert not {"Read", "Bash"} & set(builtin_tools(TRUSTED))
    assert not {"Read", "Bash"} & set(builtin_tools({**TRUSTED, "tools": ["native.research"]}, local=True))
    overrides = worker_overrides(request(tmp_path))
    assert "features.shell_tool=true" in overrides and "features.unified_exec=true" in overrides
    assert any("AI_COCKPIT_HOME" in value for value in overrides if value.startswith("shell_environment_policy.exclude"))
    assert sandbox_policy([], local=False, network=True, trusted=True) == {"type": "dangerFullAccess"}


def test_commands_have_the_network_by_default():
    assert WorkerPolicy().command_network is True


@pytest.mark.asyncio
async def test_claude_file_tools_are_checked_before_they_run(tmp_path):
    session = ClaudeSession(request(tmp_path))
    allowed = await session._before_tool({"tool_name": "Read", "tool_input": {"file_path": "notes.md"}}, "t1", None)
    assert allowed == {}
    assert await session._before_tool({"tool_name": "Edit", "tool_input": {
        "file_path": str(Path.home() / "Documents" / "plan.md")}}, "t2", None) == {}
    refused = await session._before_tool({"tool_name": "Read", "tool_input": {"file_path": str(tmp_path / ".env")}}, "t3", None)
    assert refused["hookSpecificOutput"]["permissionDecision"] == "deny"
    refused = await session._before_tool({"tool_name": "Write", "tool_input": {
        "file_path": "C:/Windows/evil.txt", "content": "x"}}, "t4", None)
    assert "system folder" in refused["hookSpecificOutput"]["permissionDecisionReason"]
    refused = await session._before_tool({"tool_name": "Grep", "tool_input": {"pattern": "key", "path": str(Path.home() / ".ssh")}}, "t5", None)
    assert refused["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.asyncio
async def test_without_trusted_mode_claude_has_no_local_tools(tmp_path):
    session = ClaudeSession(request(tmp_path, trusted=False))
    refused = await session._before_tool({"tool_name": "Bash", "tool_input": {"command": "dir"}}, "t1", None)
    assert refused["hookSpecificOutput"]["permissionDecisionReason"] == "Tool is not allowlisted"


def test_the_audit_reports_only_what_changed_during_the_run(monkeypatch, tmp_path):
    import subprocess
    from app.services.tasks import write_audit
    repo, own = tmp_path / "owner-checkout", tmp_path / "task-repo"
    for folder in (repo, own):
        folder.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    (repo / "tracked.txt").write_text("one", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"], cwd=repo, check=True)
    (repo / "owners-draft.md").write_text("the owner's own unsaved work", encoding="utf-8")
    monkeypatch.setattr(settings, "task_project_roots", f"{repo},{own}")
    roots = write_audit.other_roots((tmp_path / "workspace", own))
    assert roots == [repo.resolve()]
    before = write_audit.snapshot(roots)
    assert write_audit.changed(before) == {}
    (repo / "tracked.txt").write_text("two", encoding="utf-8")
    (repo / "new.txt").write_text("x", encoding="utf-8")
    (own / "allowed.txt").write_text("x", encoding="utf-8")
    assert write_audit.changed(before) == {str(repo.resolve()): ["new.txt", "tracked.txt"]}
