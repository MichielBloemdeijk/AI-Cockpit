"""Opt-in live acceptance of the Claude harness on the dedicated subscription profile."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import time

from dotenv import dotenv_values
import pytest
from sqlalchemy import select

from app.config import settings
from app.db.repositories.tasks import TaskRepository
from app.db.session import session_scope
from app.db.tables import OrchestrationDecision, OrchestrationMetric
from app.jarvis_tasks.orchestration_mcp import catalog
from app.services.harness import harness
from app.services.orchestration.runtime import OrchestrationRuntime
from app.services.orchestration.service import TaskOrchestrationService
from app.services.runtime_auth_routes import profile_revision
from app.services.tasks.pool_supervisor import TaskPoolSupervisor
from app.services.tasks.service import task_service

pytestmark = [pytest.mark.provider,
              pytest.mark.skipif(os.getenv("JARVIS_LIVE_CLAUDE") != "1", reason="uses the Claude subscription")]

DATA = Path(__file__).resolve().parents[1] / "data"


@pytest.fixture
def live(monkeypatch, tmp_path):
    personal = dotenv_values(Path(__file__).resolve().parents[2] / ".env")
    values = {"task_harness_order": "claude", "claude_subscription_enabled": True,
        "claude_oauth_token": personal.get("CLAUDE_OAUTH_TOKEN") or "",
        "claude_subscription_profile": str(DATA / "claude-subscription-profile"),
        "codex_subscription_enabled": False, "task_command_mode": "trusted", "task_windows_sandbox": "unelevated",
        "claude_profiles_dir": str(tmp_path / "claude-profiles"), "codex_profiles_dir": str(tmp_path / "codex-profiles")}
    for key in ("task_workspaces_dir", "task_context_blobs_dir", "conversation_workspaces_dir",
                "apps_database_url", "apps_dir", "app_files_dir", "database_url"):
        values[key] = getattr(settings, key)
    def apply(extra=None):
        for key, value in (values | (extra or {})).items():
            monkeypatch.setattr(settings, key, value)
            monkeypatch.setenv(key.upper(), str(value).lower() if isinstance(value, bool) else str(value))
    apply()
    monkeypatch.setenv("ALEMBIC_INI_PATH", str(settings.alembic_config_path))
    if not harness("claude").subscription_ready():
        pytest.skip("Sign in with: python -m app.jarvis_tasks subscription-login --harness claude")
    return apply


@asynccontextmanager
async def pool():
    stop = asyncio.Event()
    running = asyncio.create_task(TaskPoolSupervisor().run(stop))
    try:
        yield running
    finally:
        stop.set()
        await asyncio.wait_for(running, 30)


async def settled(running, task_id, *, runs=1, statuses=("completed",)):
    async with asyncio.timeout(170):
        while True:
            if running.done():
                await running
            detail = await task_service.get_task(task_id)
            if len(detail.runs) == runs and detail.task.status in statuses:
                return detail
            assert detail.task.status not in {"failed", "interrupted"}, detail.task.terminal_summary
            await asyncio.sleep(.2)


def routes(detail):
    return [event.payload_json for event in detail.events if event.event_type == "task.auth.selected"]


def tool_calls(detail, tool):
    return [event.payload_json["item"] for event in detail.events if event.event_type == "agent.native.item"
            and event.payload_json["item"].get("tool") == tool]


@pytest.mark.asyncio
async def test_subscription_task_runs_supervised_and_resumes_its_own_session(live):
    async with pool() as running:
        task = await task_service.dispatch(origin_surface="test", idempotency_key="live-claude",
            goal=("Use project_write with target_id workspace, path proof.txt, content READY and operation_key proof. "
                  "Privately remember the codeword PEREGRINE-42; do not write it anywhere yet. Then report completion."))
        first = await settled(running, task.task.id)
        assert routes(first)[-1] == {"route": "subscription", "reason": "eligible_subscription_owner", "harness": "claude"}
        binding = await task_service.latest_native_binding(task.task.id)
        assert binding.compatibility_json["harness"] == "claude"
        assert any(event.event_type == "task.auth.quota" for event in first.events)
        await task_service.continue_task(task.task.id, origin="test", idempotency_key="live-claude-2",
            content="Use project_write with target_id workspace, path word.txt, content set to the codeword I gave you, operation_key word.")
        second = await settled(running, task.task.id, runs=2)
    assert tool_calls(second, "project_write")[-1]["arguments"]["content"] == "PEREGRINE-42"
    assert (await task_service.latest_native_binding(task.task.id)).native_thread_id == binding.native_thread_id


@pytest.mark.asyncio
async def test_token_lets_workers_share_the_subscription_at_the_same_time(live, tmp_path):
    if not settings.claude_oauth_token:
        pytest.skip("Needs CLAUDE_OAUTH_TOKEN in the personal .env")
    live({"worker_max_busy": 2, "worker_standby_count": 1})
    marks = [tmp_path / "first.txt", tmp_path / "second.txt"]
    def goal(own, other):
        code = (f"import pathlib,time\npathlib.Path(r'{own}').write_text('x')\nfor n in range(60):\n"
                f"    if pathlib.Path(r'{other}').exists():\n        print('TOGETHER')\n        break\n    time.sleep(1)\n")
        return (f"Call project_command once with operation_key meet and argv {json.dumps(['python', '-c', code])}. "
                "Then report exactly what it printed.")
    async with pool() as running:
        tasks = [await task_service.dispatch(goal=goal(*pair), origin_surface="test", idempotency_key=f"parallel-{index}")
                 for index, pair in enumerate((marks, marks[::-1]))]
        details = [await settled(running, task.task.id) for task in tasks]
    for detail in details:
        assert routes(detail)[-1]["route"] == "subscription" and routes(detail)[-1]["harness"] == "claude"
        assert "TOGETHER" in tool_calls(detail, "project_command")[-1]["result"]


@pytest.mark.asyncio
async def test_supervised_cancel_stops_a_running_command(live, tmp_path):
    tick = tmp_path / "tick.txt"
    code = f"import time,pathlib\nfor n in range(120):\n    pathlib.Path(r'{tick}').write_text(str(n))\n    time.sleep(1)\n"
    goal = f"Immediately call project_command once with operation_key tick and argv {json.dumps(['python', '-c', code])}. Do nothing else."
    async with pool() as running:
        task = await task_service.dispatch(goal=goal, origin_surface="test", idempotency_key="live-cancel")
        async with asyncio.timeout(90):
            while not tick.exists():
                await asyncio.sleep(.2)
        requested = time.monotonic()
        await task_service.cancel(task.task.id, idempotency_key="live-cancel-control")
        await settled(running, task.task.id, statuses=("cancelled",))
        assert time.monotonic() - requested < 30
        await asyncio.sleep(3)
        seen = tick.read_text()
        await asyncio.sleep(3)
        assert tick.read_text() == seen


@pytest.mark.asyncio
async def test_exhausted_claude_quota_moves_the_next_run_to_codex(live):
    codex_profile = DATA / "codex-subscription-profile"
    if not (codex_profile / "auth.json").is_file():
        pytest.skip("No dedicated Codex subscription sign-in")
    live({"task_harness_order": "claude,codex", "codex_subscription_enabled": True,
          "codex_subscription_profile": str(codex_profile)})
    async with pool() as running:
        task = await task_service.dispatch(goal="Reply with the single word READY.", origin_surface="test", idempotency_key="live-handoff")
        first = await settled(running, task.task.id)
        assert routes(first)[-1]["harness"] == "claude"
        claude_thread = (await task_service.latest_native_binding(task.task.id)).native_thread_id
        async with session_scope() as session:
            await TaskRepository(session).append_event(task_id=task.task.id, event_type="task.auth.unavailable",
                payload_json={"reason": "subscription_quota_exhausted", "harness": "claude", "resets_at": int(time.time()) + 3600,
                              "profile_revision": profile_revision(harness("claude")), "next_boundary_only": True, "automatic_replay": False},
                idempotency_key="simulated-claude-exhaustion")
        await task_service.continue_task(task.task.id, origin="test", idempotency_key="live-handoff-2",
            content="What single word did you reply with before? Reply with only that word.")
        final = await settled(running, task.task.id, runs=2)
    assert routes(final)[-1]["harness"] == "codex" and routes(final)[-1]["route"] == "subscription"
    binding = await task_service.latest_native_binding(task.task.id)
    assert binding.compatibility_json["harness"] == "codex" and binding.native_thread_id != claude_thread
    assert "READY" in (final.runs[-1].terminal_summary or "")


@pytest.mark.asyncio
async def test_real_background_host_decides_and_inspects_on_claude(live, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "task_orchestration_enabled", True)
    monkeypatch.setattr(settings, "task_orchestration_profile", str(tmp_path / "codex-background"))
    monkeypatch.setattr(settings, "task_orchestration_context_dir", str(tmp_path / "context"))
    task = (await task_service.dispatch(goal="Use the staging environment for the deployment report. It is explicitly staging, not production.",
                                        origin_surface="test", idempotency_key="live-background")).task
    await task_service.ask_question(task.id, question="What environment should I use for this deployment report?", idempotency_key="environment")
    runtime = OrchestrationRuntime(permitted=True)
    service = TaskOrchestrationService(runtime)
    assert await service.acquire()
    await service.intake()
    assert await asyncio.wait_for(service.run_one(), 150)
    detail = await task_service.get_task(task.id)
    async with session_scope() as session:
        decision = (await session.execute(select(OrchestrationDecision).where(OrchestrationDecision.task_id == task.id))).scalar_one()
        usage = (await session.execute(select(OrchestrationMetric).where(
            OrchestrationMetric.decision_id == decision.id, OrchestrationMetric.kind == "native_usage"))).scalar_one()
    assert decision.status == "completed", decision.last_error
    assert "staging" in detail.questions[0].answer.casefold()
    binding = decision.native_binding_json
    assert binding["harness"] == "claude" and binding["auth_route"] == "subscription"
    assert binding["tools"] == [f"jarvis_orchestration.{name}" for name in sorted(row["name"] for row in catalog())]
    assert usage.values_json["total"]["totalTokens"] > 0
    inspected = await runtime.inspect(binding, binding["auth_profile"])
    assert inspected["status"] == "terminal" and inspected["thread_id"] == binding["thread_id"]
