from __future__ import annotations

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.services.conversations.store import conversation_store
from app.services.updates.presentations import task_presentation_service
from app.services.tasks.service import task_service
from app.services.tasks.worker_coordinator import worker_coordinator


@pytest.mark.asyncio
async def test_dispatch_is_idempotent_under_contention() -> None:
    snapshots = await asyncio.gather(
        *(
            task_service.dispatch(
                goal="Inspect the repository",
                origin_surface="test",
                idempotency_key="same-dispatch",
                targets=(("repository", "AI-Cockpit", True),),
            )
            for _ in range(6)
        )
    )

    assert len({snapshot.task.id for snapshot in snapshots}) == 1
    detail = await task_service.get_task(snapshots[0].task.id)
    assert detail is not None
    assert len(detail.attempts) == 1
    assert detail.task.status == "waiting_for_worker"
    assert detail.task.status_reason == "No live worker is available; this task has not started."
    assert [event.event_type for event in detail.events] == [
        "task.queued",
        "task.waiting_for_worker",
    ]
    assert [(target.resource_type, target.resource_key) for target in detail.targets] == [
        ("repository", "AI-Cockpit")
    ]


@pytest.mark.asyncio
async def test_global_event_cursor_is_ordered_replayable_and_deduplicated() -> None:
    assert await worker_coordinator.activate(process_identity="cursor-worker") is not None
    first = await task_service.dispatch(
        goal="First",
        origin_surface="test",
        idempotency_key="cursor-first",
    )
    second = await task_service.dispatch(
        goal="Second",
        origin_surface="test",
        idempotency_key="cursor-second",
    )
    await task_service.publish_progress(
        first.task.id,
        summary="Working",
        idempotency_key="progress-once",
    )
    await task_service.publish_progress(
        first.task.id,
        summary="Working",
        idempotency_key="progress-once",
    )

    latest, events = await task_service.replay_events(after_sequence=0)
    assert [event.sequence for event in events] == sorted(event.sequence for event in events)
    assert len({event.sequence for event in events}) == len(events)
    assert latest == events[-1].sequence
    assert sum(event.event_type == "task.progress" for event in events) == 1

    _, replay = await task_service.replay_events(after_sequence=events[0].sequence)
    assert [event.id for event in replay] == [event.id for event in events[1:]]
    assert {event.task_id for event in events} == {first.task.id, second.task.id}


@pytest.mark.asyncio
async def test_task_detail_can_return_only_newer_events() -> None:
    assert await worker_coordinator.activate(process_identity="events-after-worker") is not None
    created = await task_service.dispatch(goal="Poll", origin_surface="test", idempotency_key="events-after")
    full = await task_service.get_task(created.task.id)
    await task_service.publish_progress(created.task.id, summary="Next step", idempotency_key="events-after-progress")
    newer = await task_service.get_task(created.task.id, events_after=full.events[-1].sequence)
    assert [event.event_type for event in newer.events] == ["task.progress"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.post("/api/auth/login", json={"password": ""})
        response = await client.get(f"/api/tasks/{created.task.id}", params={"events_after": full.events[-1].sequence})
    assert [event["event_type"] for event in response.json()["events"]] == ["task.progress"]


@pytest.mark.asyncio
async def test_question_answer_is_once_and_creates_new_attempt() -> None:
    created = await task_service.dispatch(
        goal="Need a choice",
        origin_surface="test",
        idempotency_key="question-task",
    )
    question = await task_service.ask_question(
        created.task.id,
        question="Which branch?",
        idempotency_key="ask-branch",
    )
    answered = await task_service.answer_question(
        created.task.id,
        question.id,
        answer="main",
        idempotency_key="answer-branch",
    )
    retried_request = await task_service.answer_question(
        created.task.id,
        question.id,
        answer="main",
        idempotency_key="answer-branch",
    )

    assert answered.task.id == retried_request.task.id == created.task.id
    assert answered.task.status == "waiting_for_worker"
    detail = await task_service.get_task(created.task.id)
    assert detail is not None
    assert [attempt.attempt_number for attempt in detail.attempts] == [1, 2]
    assert detail.questions[0].answer == "main"
    assert detail.questions[0].answered_attempt_id == detail.attempts[1].id
    with pytest.raises(ValueError, match="already been answered"):
        await task_service.answer_question(
            created.task.id,
            question.id,
            answer="develop",
            idempotency_key="answer-again",
        )


@pytest.mark.asyncio
async def test_cancellation_state_machine_and_explicit_retry() -> None:
    queued = await task_service.dispatch(
        goal="Cancel before claim",
        origin_surface="test",
        idempotency_key="queued-cancel-task",
    )
    cancelled = await task_service.cancel(queued.task.id, idempotency_key="cancel-queued")
    assert cancelled.task.status == "cancelled"
    again = await task_service.cancel(queued.task.id, idempotency_key="cancel-queued")
    assert again.task.status == "cancelled"

    retried = await task_service.retry(queued.task.id, idempotency_key="retry-cancelled")
    assert retried.task.id == queued.task.id
    assert retried.task.status == "waiting_for_worker"
    detail = await task_service.get_task(queued.task.id)
    assert detail is not None
    assert [attempt.attempt_number for attempt in detail.attempts] == [1, 2]

    worker = await worker_coordinator.activate(process_identity="cancellation-worker")
    assert worker is not None
    running = await task_service.dispatch(
        goal="Cancel while running",
        origin_surface="test",
        idempotency_key="running-cancel-task",
    )
    await task_service.publish_progress(
        running.task.id,
        summary="Started",
        idempotency_key="running-started",
    )
    requested = await task_service.cancel(running.task.id, idempotency_key="request-running-cancel")
    assert requested.task.status == "running"
    assert requested.task.cancellation_requested_at is not None
    finished = await task_service.finish_cancellation(
        running.task.id,
        idempotency_key="worker-observed-cancel",
    )
    assert finished.task.status == "cancelled"


@pytest.mark.asyncio
async def test_task_trace_is_exposed_without_polluting_conversation_history() -> None:
    worker_registration = await worker_coordinator.activate(process_identity="trace-worker")
    assert worker_registration is not None
    conversation = await conversation_store.create_conversation(title="Keep history clean")
    created = await task_service.dispatch(
        goal="Produce a report",
        origin_surface="standard_chat",
        origin_conversation_id=conversation.id,
        idempotency_key="trace-task",
        targets=(("repository", "AI-Cockpit", False),),
    )
    await task_service.publish_progress(
        created.task.id,
        summary="Reviewed the code",
        idempotency_key="trace-progress",
    )
    await task_service.add_artifact(
        created.task.id,
        artifact_type="result",
        mime_type="text/markdown",
        title="Review report",
        content_text="Everything is traceable.",
        idempotency_key="trace-artifact",
    )
    await task_service.complete(
        created.task.id,
        summary="Report complete",
        idempotency_key="trace-complete",
    )
    await task_presentation_service.sync_candidates()
    await worker_coordinator.stop(worker_registration.worker_id)

    assert await conversation_store.list_messages(conversation.id) == []

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post("/api/auth/login", json={"password": ""})
        listing = await client.get("/api/tasks")
        detail = await client.get(f"/api/tasks/{created.task.id}")
        replay = await client.get("/api/tasks/events", params={"after": 0})
        worker = await client.get("/api/tasks/worker")

    assert listing.status_code == 200
    assert listing.json()[0]["id"] == created.task.id
    assert detail.status_code == 200
    body = detail.json()
    assert body["terminal_summary"] == "Report complete"
    assert body["worker_health"]["status"] == "offline"
    assert body["attempts"][0]["terminal_reason"] == "completed"
    assert body["artifacts"][0]["content_text"] == "Everything is traceable."
    assert body["targets"][0]["resource_key"] == "AI-Cockpit"
    assert body["presentations"][0]["candidate_type"] == "terminal_result"
    assert replay.status_code == 200
    assert replay.json()["latest_sequence"] == body["events"][-1]["sequence"]
    assert worker.status_code == 200
    assert worker.json()["status"] == "offline"


@pytest.mark.asyncio
async def test_a_retry_next_to_another_queued_task_gets_its_queue_position() -> None:
    """The retried task holds an aware time, the other a naive one from SQLite (plan 19 final test)."""
    await worker_coordinator.activate(process_identity="queue-position-worker")
    waiting = await task_service.dispatch(goal="Already queued", origin_surface="test", idempotency_key="qp-waiting")
    assert waiting.task.status == "queued"
    failed = await task_service.dispatch(goal="Fails, then retried", origin_surface="test", idempotency_key="qp-failed")
    await task_service.cancel(failed.task.id, idempotency_key="qp-cancel")
    retried = await task_service.retry(failed.task.id, idempotency_key="qp-retry")
    assert retried.task.status == "queued" and retried.queue_position == 2
