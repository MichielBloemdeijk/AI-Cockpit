"""Network-blocked tests: a failed model call is waited out or told, never hidden.

Also the pieces that made the 2026-11-27 voice session fail: router requests
that resent every screenshot, a task Jarvis could not find by its own title,
and questions of ended tasks that were still read out.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.db.session import session_scope
from app.db.tables import ConversationObservation, TaskContextBlob, TaskPresentation
from app.services.jarvis import model_service
from app.services.jarvis.model_service import ModelServiceError, create_response, describe_failure
from app.services.tasks.service import task_service
from app.services.updates.presentations import task_presentation_service


def provider(*responses):
    """A mock OpenAI that answers the given (status, body, headers) in turn."""
    calls = []

    def respond(request):
        status, body, headers = responses[min(len(calls), len(responses) - 1)]
        calls.append(request)
        return httpx.Response(status, json=body, headers=headers)
    return httpx.MockTransport(respond), calls


def limited(code="rate_limit_exceeded", headers=None):
    return 429, {"error": {"type": "requests", "code": code, "message": "Rate limit reached"}}, headers or {}


async def call(transport, waits):
    async def sleep(seconds):
        waits.append(seconds)
    async with httpx.AsyncClient(transport=transport) as client:
        return await create_response({"model": "m"}, purpose="test", client=client, sleep=sleep)


@pytest.mark.asyncio
async def test_a_rate_limit_is_waited_out_as_openai_asks():
    transport, calls = provider(limited(headers={"retry-after-ms": "1500"}), (200, {"id": "ok"}, {}))
    waits = []
    assert await call(transport, waits) == {"id": "ok"}
    assert len(calls) == 2 and waits == [1.5]


@pytest.mark.asyncio
async def test_a_lasting_rate_limit_says_so_in_plain_words():
    transport, calls = provider(limited())
    waits = []
    with pytest.raises(ModelServiceError) as raised:
        await call(transport, waits)
    assert len(calls) == model_service.MAX_ATTEMPTS
    assert raised.value.transient
    text = describe_failure(raised.value)
    assert "rate-limiting" in text and "HTTP 429" in text and "rate_limit_exceeded" in text
    assert f"{model_service.MAX_ATTEMPTS} attempts" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("status,code,words", [(429, "insufficient_quota", "run out of credit"),
                                               (400, "invalid_value", "rejected the request")])
async def test_a_refusal_that_waiting_cannot_fix_is_not_repeated(status, code, words):
    transport, calls = provider((status, {"error": {"type": "x", "code": code, "message": "No"}}, {}))
    waits = []
    with pytest.raises(ModelServiceError) as raised:
        await call(transport, waits)
    assert len(calls) == 1 and not waits
    assert words in raised.value.describe()


@pytest.mark.asyncio
async def test_a_failed_voice_request_tells_live_why():
    from app.services.jarvis.client_delegation import ClientDelegation
    sent = []

    async def send(_session, payload):
        sent.append(payload)
    delegation = ClientDelegation(SimpleNamespace(_send=send), SimpleNamespace(record=lambda *_a, **_k: None))
    error = ModelServiceError(status=429, error_type="requests", code="rate_limit_exceeded",
                              message="Rate limit reached", attempts=3, waited=12)
    session = SimpleNamespace(closing=False, session_id="s", generation=1)
    await delegation.routing_failed(session, "d", error)
    assert len(sent) == 1 and sent[0]["type"] == "session.commentary.append"
    assert "OpenAI is rate-limiting" in sent[0]["content"] and "couldn't verify" not in sent[0]["content"]


def test_only_the_newest_screenshot_stays_attached():
    from app.services.jarvis.client_delegation import only_newest_screenshot

    def look(identity):
        return {"identity": identity, "messages": [{"role": "user", "content": [
            {"type": "input_text", "text": "[Phone screenshot]"},
            {"type": "input_image", "image_url": "data:image/jpeg;base64,AAAA", "detail": "high"}]}]}
    history = [look("first"), {"identity": "talk", "messages": [{"role": "user", "content": "hello"}]}, look("second")]
    compacted = only_newest_screenshot(history)
    images = [part for item in compacted for message in item["messages"] if isinstance(message["content"], list)
              for part in message["content"] if part["type"] == "input_image"]
    assert len(images) == 1 and compacted[2] == history[2] and compacted[1] == history[1]
    assert "no longer attached" in compacted[0]["messages"][0]["content"][1]["text"]


@pytest.mark.asyncio
async def test_a_task_is_found_by_the_title_jarvis_gave_it():
    from app.services.jarvis.task_resolver import natural_task_resolver
    created = await task_service.dispatch(
        goal="Investigate why the previous screen answer was returned without adequate verification.",
        title="Investigate screen-answer failure", origin_surface="test", idempotency_key="title-lookup")
    found = await natural_task_resolver.resolve("the screen-answer failure investigation")
    assert found.task is not None and found.task.id == created.task.id


@pytest.mark.asyncio
async def test_an_ended_task_asks_nothing_any_more():
    task = await task_service.dispatch(goal="Send a test note", origin_surface="test", idempotency_key="ended-question")
    await task_service.ask_question(task.task.id, question="May I send it?", idempotency_key="ended-question-ask")
    await task_presentation_service.sync_candidates()
    await task_service.cancel(task.task.id, idempotency_key="ended-question-cancel")
    await task_presentation_service.sync_candidates()
    async with session_scope() as session:
        questions = (await session.execute(select(TaskPresentation).where(
            TaskPresentation.task_id == task.task.id, TaskPresentation.candidate_type == "question"))).scalars().all()
    assert questions and all(item.state == "superseded" for item in questions)


@pytest.mark.asyncio
async def test_session_images_go_to_the_worker_as_files(tmp_path: Path):
    from app.services.jarvis.worker_images import images_prompt, save_images
    image = tmp_path / "blob.jpg"
    image.write_bytes(b"\xff\xd8 screen \xff\xd9")
    async with session_scope() as session:
        blob = TaskContextBlob(sha256="a" * 64, storage_path=str(image), byte_length=image.stat().st_size,
                               mime_type="image/jpeg", width=1, height=1)
        session.add(blob)
        await session.flush()
        blob_id = blob.id
    reference = {"number": 3, "blob_id": blob_id, "source": "screen", "captured_at": "2026-11-27T21:04:00+00:00",
                 "app": "Zalando", "said": "I like this blue"}
    task = await task_service.dispatch(goal="Make a wishlist of what I liked", origin_surface="test",
        idempotency_key="images-task", images=(reference,))
    detail = await task_service.get_task(task.task.id)
    images = detail.runs[-1].configuration_json["images"]
    workspace = tmp_path / "workspace"
    saved = await save_images(images, workspace)
    assert saved[0][0] == "images/image-3.jpg"
    assert (workspace / "images/image-3.jpg").read_bytes() == image.read_bytes()
    assert "Zalando" in images_prompt(saved) and "I like this blue" in images_prompt(saved)
    assert "I like this blue" in (workspace / "images/index.md").read_text(encoding="utf-8")
    # Saving again (a resumed run) neither duplicates the file nor the index line.
    await save_images(images, workspace)
    assert (workspace / "images/index.md").read_text(encoding="utf-8").count("image-3.jpg") == 1


@pytest.mark.asyncio
async def test_the_observer_pauses_on_a_refused_call_instead_of_stopping(monkeypatch):
    from app.services.jarvis import observer as module
    from app.services.jarvis.observer import conversation_observer
    from test_conversation_observer import evidence, prepared
    live, _task, item = await prepared(monkeypatch)
    async with session_scope() as db:
        db.add(ConversationObservation(session_id=live.id, generation=live.generation, evidence_hash="limited",
            input_json={**evidence(), "presentations": [{"presentation_id": item["presentation_id"],
                                                          "source_task_event_id": "x"}]}))

    async def refused(_evidence):
        raise ModelServiceError(status=429, error_type="requests", code="rate_limit_exceeded",
                                message="Rate limit reached", attempts=3, waited=12)
    monkeypatch.setattr(module, "infer", refused)
    assert await conversation_observer.process_one()
    assert conversation_observer.backoff and "rate-limiting" in conversation_observer.failure
    async with session_scope() as db:
        job = (await db.execute(select(ConversationObservation))).scalars().one()
        assert job.status == "failed"
    conversation_observer.failure, conversation_observer.backoff = None, False
