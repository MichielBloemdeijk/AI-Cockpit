from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.db.session import session_scope
from app.db.tables import TaskEvent, TaskQuestion
from app.main import app
from app.services.tasks.questions import match_text_answer, normalize_questions, render_questions, resolve_answers
from app.services.tasks.service import task_service
from app.services.tasks.worker_coordinator import worker_coordinator
from app.services.updates.notifications import quick_answers

GROUP = [
    {"question": "Which account should it read?", "header": "Account",
     "options": [{"label": "Personal", "description": "sanderod…"}, {"label": "Work"}]},
    {"question": "Which folders?", "header": "Folders", "options": [{"label": "Inbox"}, {"label": "Sent"}], "multi_select": True},
]


def test_a_group_reads_as_one_paragraph_and_answers_become_text_and_choices() -> None:
    group = normalize_questions(GROUP)
    assert render_questions(group) == ("Which account should it read? (options: Personal or Work) "
                                       "Which folders? (any of: Inbox or Sent)")
    text, choices = resolve_answers(group, [{"selected": ["personal"]}, {"selected": ["Inbox", "Sent"], "other": "and Archive"}])
    assert text == "Account: Personal\nFolders: Inbox, Sent, and Archive"
    assert choices == [{"selected": ["Personal"]}, {"selected": ["Inbox", "Sent"], "other": "and Archive"}]
    assert match_text_answer(group[:1], "work.") == [{"selected": ["Work"]}]
    assert match_text_answer(group[:1], "the other one") == [{"selected": [], "other": "the other one"}]


@pytest.mark.parametrize("bad", [
    [], [{"question": "One option?", "options": [{"label": "Only"}]}],
    [{"question": "Same?", "options": [{"label": "A"}, {"label": "a"}]}],
    [{"question": "Many?", "multi_select": True}], [{"question": " "}],
])
def test_malformed_groups_are_refused(bad) -> None:
    with pytest.raises(ValueError):
        normalize_questions(bad)


def test_answers_must_fit_the_questions() -> None:
    group = normalize_questions(GROUP)
    for answers in ([{"selected": ["Personal"]}], [{"selected": ["Personal", "Work"]}, {"selected": ["Inbox"]}],
                    [{"selected": ["Gmail"]}, {"selected": ["Inbox"]}], [{"selected": []}, {"selected": ["Inbox"]}]):
        with pytest.raises(ValueError):
            resolve_answers(group, answers)


async def _ask(key: str, questions: list[dict], *, blocking: bool = True, claimed: list | None = None):
    """A running task whose worker asks `questions`."""
    created = await task_service.dispatch(goal="Summarize my mail", origin_surface="test", idempotency_key=key)
    worker = await worker_coordinator.activate(process_identity=f"{key}-worker")
    claim = (await worker_coordinator.claim_next(worker.worker_id)).task
    question = await task_service.ask_question(created.task.id, questions=questions, idempotency_key=f"{key}-ask",
        blocking=blocking, attempt_id=claim.attempt_id, execution_run_id=claim.execution_run_id,
        claim_token=claim.claim_token)
    if claimed is not None:
        claimed.append(claim)
    return created.task.id, question


def _fence(claim) -> dict:
    return dict(attempt_id=claim.attempt_id, execution_run_id=claim.execution_run_id, claim_token=claim.claim_token)


@pytest.mark.asyncio
async def test_a_non_blocking_answer_reaches_the_running_worker_as_a_message() -> None:
    from app.db.tables import TaskTurn
    claimed: list = []
    task_id, question = await _ask("question-later", GROUP[:1], blocking=False, claimed=claimed)
    fence = _fence(claimed[0])
    assert not question.blocking
    assert (await task_service.get_task(task_id)).task.status == "running"
    await task_service.answer_question(task_id, question.id, idempotency_key="later-answer",
                                       answers=[{"selected": ["Work"]}])
    # Replaying the answer admits the message once.
    await task_service.answer_question(task_id, question.id, idempotency_key="later-answer",
                                       answers=[{"selected": ["Work"]}])
    [turn] = await task_service.steerable_turns(task_id, **fence)
    assert turn.origin == "question_answer" and turn.content.endswith(": Work")
    await task_service.record_steered(task_id, turn.id, harness="claude", **fence)
    assert await task_service.steerable_turns(task_id, **fence) == []
    detail = await task_service.get_task(task_id)
    assert detail.task.status == "running"
    steered = next(event for event in detail.events if event.event_type == "task.turn.steered")
    assert steered.payload_json["question_id"] == question.id
    async with session_scope() as session:
        assert (await session.get(TaskTurn, turn.id)).execution_run_id == claimed[0].execution_run_id
        saved = await session.get(TaskQuestion, question.id)
        assert saved.state == "answered" and saved.answer_json == [{"selected": ["Work"]}]


@pytest.mark.asyncio
async def test_a_non_blocking_answer_after_the_run_ended_starts_the_next_run() -> None:
    claimed: list = []
    task_id, question = await _ask("question-after", GROUP[:1], blocking=False, claimed=claimed)
    await task_service.complete(task_id, summary="Done on Personal", idempotency_key="after-done",
                                final_text="Done on Personal", **_fence(claimed[0]))
    await task_service.answer_question(task_id, question.id, idempotency_key="after-answer", answer="Work")
    detail = await task_service.get_task(task_id)
    assert detail.task.status == "queued" and "Work" in detail.task.goal


@pytest.mark.asyncio
async def test_a_permission_request_always_blocks() -> None:
    created = await task_service.dispatch(goal="Delete files", origin_surface="test", idempotency_key="permission-block")
    with pytest.raises(ValueError, match="permission"):
        await task_service.ask_question(created.task.id, question="May I?", idempotency_key="perm",
                                        permission={"kind": "command"}, blocking=False)


@pytest.mark.asyncio
async def test_an_option_group_waits_for_the_owner_and_is_answered_by_choice() -> None:
    task_id, question = await _ask("question-group", GROUP)
    assert question.owner_only and question.questions_json[1]["multi_select"]
    assert quick_answers(question) == []  # two questions need the page
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.post("/api/auth/login", json={"password": ""})
        detail = (await client.get(f"/api/tasks/{task_id}")).json()
        assert detail["questions"][0]["questions"][0]["options"][0]["label"] == "Personal"
        response = await client.post(f"/api/tasks/{task_id}/questions/{question.id}/answer", json={
            "idempotency_key": "answer-group", "answers": [{"selected": ["Work"]}, {"selected": ["Inbox"]}]})
        assert response.status_code == 200, response.text
    async with session_scope() as session:
        saved = await session.get(TaskQuestion, question.id)
        assert saved.answer == "Account: Work\nFolders: Inbox"
        assert saved.answer_json == [{"selected": ["Work"]}, {"selected": ["Inbox"]}]


@pytest.mark.asyncio
async def test_one_choice_question_offers_quick_answers_and_takes_a_spoken_label() -> None:
    task_id, question = await _ask("quick", GROUP[:1])
    assert quick_answers(question) == ["Personal", "Work"]
    await task_service.answer_question(task_id, question.id, answer="Personal", idempotency_key="quick-answer")
    async with session_scope() as session:
        assert (await session.get(TaskQuestion, question.id)).answer_json == [{"selected": ["Personal"]}]
        answered = (await session.execute(select(TaskEvent).where(
            TaskEvent.task_id == task_id, TaskEvent.event_type == "task.question.answered"))).scalar_one()
    assert answered.payload_json["answers"] == [{"selected": ["Personal"]}]


@pytest.mark.asyncio
async def test_a_free_text_question_stays_open_to_background_decisions() -> None:
    _task_id, question = await _ask("free", [{"question": "Metric or imperial?"}])
    assert not question.owner_only and question.question == "Metric or imperial?"
