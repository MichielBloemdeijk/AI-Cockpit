"""Read-only debugging tools against a fixture home: the motivating case (plan 17, stage 2)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3

import pytest

from app.services import debug_reads
from app.services.debug_reads import DebugHome

# The motivating case: 14:30:00 local, a typed turn, an 8 s inbox call, the watchdog closes at 14:30:23.
LOCAL = datetime(2026, 11, 8, 14, 30, 0).astimezone()
UTC = LOCAL.astimezone(timezone.utc)


def _db(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


@pytest.fixture
def home(tmp_path: Path) -> DebugHome:
    home = DebugHome.at(tmp_path)
    logs = home.logs
    logs.mkdir(parents=True)
    stamp = lambda seconds: (LOCAL + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S,000")  # noqa: E731
    (logs / "personal-backend.log").write_text("\n".join([
        f"{stamp(-3600)} INFO app.main — an hour earlier",
        f"{stamp(0)} INFO app.services.jarvis.daily — typed turn accepted",
        "INFO:     127.0.0.1:5000 - \"POST /api/jarvis/turns HTTP/1.1\" 200 OK",
        f"{stamp(2)} INFO httpx — HTTP Request: GET https://gmail.googleapis.com/gmail/v1/users/me/messages "
        "Authorization: Bearer ya29.a0AfB_byCsecretsecretsecretsecret",
        f"{stamp(23)} WARNING app.services.incidents — Incident response_watchdog_closed (jarvis_coordinator): "
        "Jarvis gave up on a response",
        "Traceback (most recent call last):",
        "  File \"coordinator.py\", line 1260",
        f"{stamp(600)} INFO app.main — later",
    ]) + "\n", encoding="utf-8")
    (logs / "release-83d050a163d7.log").write_text("$ uv sync\nResolved\n", encoding="utf-8")
    home.database.parent.mkdir(parents=True)
    with sqlite3.connect(home.database) as connection:
        connection.executescript("""
            CREATE TABLE jarvis_live_events (sequence INTEGER PRIMARY KEY, id TEXT, event_type TEXT, source_domain TEXT,
                source_id TEXT, source_sequence INTEGER, target_device_id TEXT, payload_json TEXT, idempotency_key TEXT,
                created_at TEXT);
            CREATE TABLE live_session_events (id TEXT, session_id TEXT, sequence INTEGER, event_type TEXT,
                payload_json TEXT, idempotency_key TEXT, created_at TEXT);
            CREATE TABLE tasks (creation_order INTEGER PRIMARY KEY, id TEXT, title TEXT, goal TEXT, status TEXT,
                status_reason TEXT, origin_surface TEXT, created_at TEXT, updated_at TEXT);
            CREATE TABLE task_events (sequence INTEGER PRIMARY KEY, task_id TEXT, event_type TEXT, payload_json TEXT,
                created_at TEXT);
            CREATE TABLE incidents (id TEXT, kind TEXT, component TEXT, severity TEXT, summary TEXT, evidence_json TEXT,
                count INTEGER, status TEXT, classification TEXT, task_id TEXT, first_seen_at TEXT, last_seen_at TEXT);
        """)
        events = [(0, "conversation.user_message.accepted", {"content": "What's in my inbox?"}),
                  (1, "jarvis.shell_call", {"name": "call_app_function", "arguments": {"app": "mail-calendar"}}),
                  (23, "provider.disconnected", {"reason": "response_watchdog_timeout"})]
        for index, (seconds, kind, payload) in enumerate(events, 1):
            connection.execute("INSERT INTO jarvis_live_events VALUES (?, ?, ?, 'jarvis', 'session-1', ?, NULL, ?, ?, ?)",
                               (index, f"e{index}", kind, index, json.dumps(payload), f"k{index}",
                                _db(LOCAL + timedelta(seconds=seconds))))
        connection.execute("INSERT INTO tasks VALUES (1, 'task-aaaa', 'Inbox app', 'Build the inbox', 'completed', NULL, "
                           "'jarvis', ?, ?)", (_db(LOCAL - timedelta(hours=2)), _db(LOCAL - timedelta(hours=1))))
        connection.execute("INSERT INTO task_events VALUES (1, 'task-aaaa', 'task.completed', ?, ?)",
                           (json.dumps({"summary": "done", "api_key": "sk-abcdefghijklmnopqrstuvwx"}),
                            _db(LOCAL - timedelta(hours=1))))
        connection.execute("INSERT INTO incidents VALUES ('i1', 'response_watchdog_closed', 'jarvis_coordinator', 'high', "
                           "'Jarvis gave up on a response', ?, 1, 'open', NULL, NULL, ?, ?)",
                           (json.dumps({"last_tool": "call_app_function", "silent_seconds": 15.0}),
                            _db(LOCAL + timedelta(seconds=23)), _db(LOCAL + timedelta(seconds=23))))
    with sqlite3.connect(home.apps_database) as connection:
        connection.executescript("""
            CREATE TABLE app_function_runs (id TEXT, app_slug TEXT, version INTEGER, function TEXT, trigger TEXT,
                status TEXT, input_json TEXT, output_json TEXT, error TEXT, logs TEXT, started_at TEXT, duration_ms INTEGER);
            CREATE TABLE app_errors (id TEXT, app_slug TEXT, version INTEGER, fingerprint TEXT, message TEXT, detail TEXT,
                count INTEGER, first_seen_at TEXT, last_seen_at TEXT);
        """)
        connection.execute("INSERT INTO app_function_runs VALUES ('r1', 'mail-calendar', 2, 'inbox', 'call', 'ok', '{}', ?, "
                           "'', '', ?, 8123)", (json.dumps({"count": 15}), _db(LOCAL + timedelta(seconds=1))))
    releases = home.releases
    releases.mkdir(parents=True)
    (releases / "current.json").write_text(json.dumps({"commit": "83d050a163d7" + "0" * 28}), encoding="utf-8")
    (releases / "history.jsonl").write_text(json.dumps({"id": "d1", "action": "deploy", "outcome": "deployed",
                                                        "commit": "83d050a163d7"}) + "\n", encoding="utf-8")
    return home


WINDOW = {"since": (LOCAL - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S"),
          "until": (LOCAL + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S")}


def test_the_evidence_chain_of_the_motivating_case_is_visible(home: DebugHome) -> None:
    """What a worker should find, in the order the instructions describe."""
    findings = debug_reads.findings(home, {"since": "-3650d"})
    [incident] = findings["items"]
    assert incident["evidence"]["last_tool"] == "call_app_function"

    events = debug_reads.live_events(home, dict(WINDOW))
    kinds = [item["type"] for item in events["items"]]
    assert kinds == ["conversation.user_message.accepted", "jarvis.shell_call", "provider.disconnected"]
    assert events["items"][-1]["payload"]["reason"] == "response_watchdog_timeout"

    runs = debug_reads.app_runs(home, {**WINDOW, "app": "mail-calendar"})
    assert runs["items"][0]["duration_ms"] == 8123 and runs["items"][0]["function"] == "inbox"

    found = debug_reads.logs(home, {**WINDOW, "query": "watchdog", "sources": ["backend"]})
    [entry] = found["items"]
    assert "Traceback" in entry["text"] and entry["at"]["local"].endswith("14:30:23")


def test_logs_keep_the_window_page_and_redact(home: DebugHome) -> None:
    everything = debug_reads.logs(home, {**WINDOW, "sources": ["backend"]})
    texts = [item["text"] for item in everything["items"]]
    assert not any("an hour earlier" in text or "later" == text[-5:] for text in texts)
    assert any("POST /api/jarvis/turns" in text for text in texts)  # an access line stays with its entry
    assert all("ya29." not in text for text in texts) and any("Bearer [redacted]" in text for text in texts)

    first = debug_reads.logs(home, {**WINDOW, "sources": ["backend"], "limit": 1})
    assert first["more"] and first["cursor"].startswith("backend:")
    second = debug_reads.logs(home, {**WINDOW, "sources": ["backend"], "limit": 1, "cursor": first["cursor"]})
    assert second["items"][0]["line"] > first["items"][0]["line"]

    with pytest.raises(ValueError):
        debug_reads.logs(home, {"sources": ["nope"]})


def test_tasks_releases_and_secret_values_in_payloads(home: DebugHome) -> None:
    listed = debug_reads.tasks(home, {"since": "-3650d"})
    assert listed["items"][0]["title"] == "Inbox app"
    one = debug_reads.tasks(home, {"task_id": "task-a"})
    assert one["task"]["id"] == "task-aaaa" and one["items"][0]["payload"]["api_key"] == "[redacted]"

    report = debug_reads.releases(home, {"log": "83d050a163d7"})
    assert report["current"]["commit"].startswith("83d050a163d7")
    assert report["history"][0]["outcome"] == "deployed" and report["log"]["tail"][-1] == "Resolved"


def test_relative_and_local_times() -> None:
    now = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
    assert debug_reads.parse_time("-30m", now=now) == now - timedelta(minutes=30)
    assert debug_reads.parse_time("2026-11-15T12:00:00Z") == now
    local = debug_reads.parse_time("2026-11-15T13:00:00")
    assert local == datetime(2026, 11, 15, 13, 0).astimezone().astimezone(timezone.utc)
    with pytest.raises(ValueError):
        debug_reads.parse_time("yesterday")


@pytest.mark.asyncio
async def test_workers_reach_the_tools_only_with_the_capability(tmp_path, monkeypatch) -> None:
    from app.jarvis_tasks import task_mcp
    from app.services.tasks.capabilities import workflow_tools

    assert "debug_logs" in workflow_tools({"capabilities": ["task.context.read@1", "debug.read@1"]})
    catalog = await task_mcp._tool_catalog("text-report.v1", ["task.context.read@1", "task.result.publish@1",
                                                              "debug.read@1"])
    assert {"debug_findings", "debug_logs", "debug_live_events", "debug_tasks", "debug_app_runs",
            "debug_releases"} <= {tool["name"] for tool in catalog}
    catalog = await task_mcp._tool_catalog("text-report.v1", ["task.context.read@1", "task.result.publish@1"])
    assert not any(tool["name"].startswith("debug_") for tool in catalog)
