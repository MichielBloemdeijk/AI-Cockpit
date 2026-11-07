from datetime import datetime, timedelta, timezone
import json
from typing import Any

import pytest
from sqlalchemy import select

from app.config import settings
from app.db.session import session_scope
from app.db.tables import AssistantPromise, ConversationObservation, LiveSession, LiveSessionEvent, TaskPresentation
from app.db.repositories.jarvis import JarvisDomainRepository
from app.services.jarvis import notes as assistant_notes
from app.services.jarvis.observer import conversation_observer
from app.services.jarvis.coordinator import jarvis_coordinator
from app.services.jarvis.task_updates import NATURAL_UPDATE_PROMPT, announcement_text
from app.services.jarvis.openai_live_adapter import OpenAILiveAdapter
from app.services.updates.presentations import task_presentation_service
from app.services.tasks.service import task_service
from tests.test_openai_live_adapter import FakeLiveSocket, wait_for_sideband


def utc_now():
    return datetime.now(timezone.utc)


async def requested_outcome(monkeypatch, *, assessment=None):
    await jarvis_coordinator.accept_text_turn("Begin", idempotency_key="notes-start")
    live = await jarvis_coordinator.get_active_session()
    async with session_scope() as db:
        (await db.get(LiveSession, live.id)).provider_adapter = "openai_live"
    task = (await task_service.dispatch(goal="Write a Hello World page", origin_surface="test", idempotency_key="notes-task",
        notification_intent="requested", notification_reason="Tell me when it is ready")).task
    await task_service.complete(task.id, summary="The Hello World page is ready.", idempotency_key="notes-done")
    await task_presentation_service.sync_candidates()
    async with session_scope() as db:
        row = (await db.execute(select(TaskPresentation).where(TaskPresentation.task_id == task.id))).scalar_one()
        if assessment:
            row.required_facts_json = {**row.required_facts_json, "communication_assessment": {"classification": assessment}}
    return live, task, row.id


@pytest.mark.asyncio
async def test_notes_are_readable_and_carry_the_users_wish(monkeypatch):
    live, task, _ = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        notes = await assistant_notes.render(db, session_id=live.id)
    assert '"Write a Hello World page" finished' in notes["text"]
    assert "The Hello World page is ready." in notes["text"] and "They asked to be told." in notes["text"]
    assert task.id not in notes["text"]  # no internal identifiers for Live to read aloud
    assert "re-offer" not in notes["text"]


@pytest.mark.asyncio
async def test_possibly_unheard_adds_a_single_reoffer_hint_and_changes_the_signature(monkeypatch):
    live, task, pid = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        before = await assistant_notes.render(db, session_id=live.id)
        row = await db.get(TaskPresentation, pid)
        row.required_facts_json = {**row.required_facts_json, "communication_assessment": {"classification": "possibly_unheard"}}
    async with session_scope() as db:
        after = await assistant_notes.render(db, session_id=live.id)
    assert "asked to hear it again or later" in after["text"] and "once" in after["text"]
    assert before["signature"] != after["signature"]


@pytest.mark.asyncio
async def test_handled_outcomes_move_to_already_told(monkeypatch):
    live, task, pid = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        row = await db.get(TaskPresentation, pid)
        row.state, row.handled_at, row.handled_by = "handled", datetime.now(timezone.utc), "conversation_observer"
    async with session_scope() as db:
        notes = await assistant_notes.render(db, session_id=live.id)
    assert "Already told them" in notes["text"] and "Waiting for the user:\n- Nothing." in notes["text"]


@pytest.mark.asyncio
async def test_promises_are_listed_and_expire_after_the_next_conversation(monkeypatch):
    live, task, _ = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        db.add(AssistantPromise(session_id=live.id, generation=live.generation, text="I'll remind you to stretch after this.",
            source_key="k1", source_fragment_ids=["f"], status="open"))
    async with session_scope() as db:
        notes = await assistant_notes.render(db, session_id=live.id)
    assert "You promised:" in notes["text"] and "remind you to stretch" in notes["text"]
    # Two newer conversations later, an unkept promise is dropped.
    async with session_scope() as db:
        for index in range(2):
            current = await db.get(LiveSession, live.id)
            db.add(LiveSession(id=f"later-{index}", conversation_id=current.conversation_id, generation=1,
                lifecycle_state="closed", provider_adapter="openai_live",
                created_at=datetime.now(timezone.utc) + timedelta(minutes=index + 1)))
    async with session_scope() as db:
        notes = await assistant_notes.render(db, session_id="later-1")
        promise = (await db.execute(select(AssistantPromise))).scalar_one()
    assert promise.status == "dropped" and "You promised" not in notes["text"]


@pytest.mark.asyncio
async def test_observer_records_and_resolves_promises(monkeypatch):
    live, task, pid = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        repo = JarvisDomainRepository(db)
        promise_event = await repo.append_session_event_once(session_id=live.id, event_type="provider.assistant_transcript_delta",
            payload_json={"delta": "I'll wait until you're done and then give you the result.", "start_ms": 0, "end_ms": 900},
            idempotency_key="promise")
        fragment = {"id": promise_event.event.id, "speaker": "assistant", "text": promise_event.event.payload_json["delta"],
            "start_ms": 0, "end_ms": 900, "sequence": promise_event.event.sequence}
        job = ConversationObservation(session_id=live.id, generation=live.generation, evidence_hash="promise-job",
            input_json={"fragments": [fragment], "presentations": [], "playback": [], "promises": []})
        db.add(job); await db.flush(); job_id = job.id
    flag = {"kind": "unrecorded_promise", "fragment_ids": [fragment["id"]], "reason": "Commitment to give the result later"}
    await conversation_observer.apply(job_id, {"outcomes": [], "flags": [flag, flag], "promises": []}, {})
    async with session_scope() as db:
        promise = (await db.execute(select(AssistantPromise))).scalar_one()
        assert promise.status == "open" and "wait until you're done" in promise.text
        job = ConversationObservation(session_id=live.id, generation=live.generation, evidence_hash="kept-job",
            input_json={"fragments": [], "presentations": [], "playback": [],
                "promises": [{"promise_id": promise.id, "text": promise.text}]})
        db.add(job); await db.flush(); kept_id = job.id
    await conversation_observer.apply(kept_id, {"outcomes": [], "flags": [],
        "promises": [{"id": promise.id, "status": "kept", "reason": "Gave the result after the user finished"}]}, {})
    async with session_scope() as db:
        assert (await db.execute(select(AssistantPromise))).scalar_one().status == "kept"


@pytest.mark.asyncio
@pytest.mark.parametrize("assessment,reoffered,speaks", [("possibly_unheard", False, True), ("partial", False, True),
    ("possibly_unheard", True, False), (None, False, False), ("complete", False, False)])
async def test_a_raised_outcome_only_comes_back_once_and_only_when_owed(monkeypatch, assessment, reoffered, speaks):
    live, task, pid = await requested_outcome(monkeypatch, assessment=assessment)
    async with session_scope() as db:
        row = await db.get(TaskPresentation, pid)
        row.commentary_attempted_at = utc_now()
        row.reoffered_at = utc_now() if reoffered else None
    async with session_scope() as db:
        result = await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=False, commentary=True)
        assert result.facts[0]["commentary"] is speaks
    async with session_scope() as db:
        assert ((await db.get(TaskPresentation, pid)).reoffered_at is not None) is (speaks or reoffered)


@pytest.mark.asyncio
async def test_a_prompted_outcome_is_not_prompted_again_in_a_new_session(monkeypatch):
    live, task, pid = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        assert (await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=False, commentary=True)).facts[0]["commentary"] is True
    async with session_scope() as db:
        row = await db.get(TaskPresentation, pid)
        row.lease_token = row.reserved_session_id = row.reserved_generation = row.reserved_at = None
        (await db.get(LiveSession, live.id)).generation += 1
    async with session_scope() as db:
        result = await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation + 1,
            user_owns_floor=False, commentary=True)
        assert result.facts[0]["commentary"] is False
        notes = await assistant_notes.render(db, session_id=live.id)
    assert "Waiting for the user:\n- Nothing." in notes["text"] and "do not bring it up again" in notes["text"]


async def carried_over(monkeypatch, *, intent="requested", importance="normal", event_type=None):
    """A result from before this conversation."""
    live, task, pid = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        row = await db.get(TaskPresentation, pid)
        row.created_at = utc_now() - timedelta(hours=3)
        row.importance = importance
        row.required_facts_json = {**row.required_facts_json, "notification": {"intent": intent, "revision": 1},
            "completed_at": row.created_at.isoformat(), **({"event_type": event_type} if event_type else {})}
    return live, pid


@pytest.mark.asyncio
async def test_old_news_waits_until_the_user_has_had_their_say(monkeypatch):
    live, pid = await carried_over(monkeypatch)
    async with session_scope() as db:
        assert await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=False, commentary=True, conversation_opening=False) is None
        notes = await assistant_notes.render(db, session_id=live.id)
    assert "Let them say what they came for first" in notes["text"]
    async with session_scope() as db:
        assert (await db.get(TaskPresentation, pid)).commentary_attempted_at is None
        result = await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=False, commentary=True, conversation_opening=True)
        assert result.facts[0]["commentary"] is True


@pytest.mark.asyncio
async def test_an_urgent_failure_does_not_wait_for_an_opening(monkeypatch):
    live, pid = await carried_over(monkeypatch, importance="high", event_type="task.failed")
    async with session_scope() as db:
        result = await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=False, commentary=True, conversation_opening=False)
        assert result.facts[0]["commentary"] is True


@pytest.mark.asyncio
async def test_an_urgent_outcome_is_repeated_once_only_while_unacknowledged(monkeypatch):
    live, pid = await carried_over(monkeypatch, importance="high", event_type="task.failed")
    async with session_scope() as db:
        row = await db.get(TaskPresentation, pid)
        row.commentary_attempted_at = row.said_at = utc_now()
        assert task_presentation_service.reoffer_due(row)
        row.acknowledged_at = utc_now()
        assert not task_presentation_service.reoffer_due(row)


@pytest.mark.asyncio
async def test_unrequested_old_news_stays_in_the_notes_until_it_is_relevant(monkeypatch):
    live, pid = await carried_over(monkeypatch, intent="discretionary")
    async with session_scope() as db:
        result = await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=False, commentary=True, conversation_idle=True, conversation_opening=True)
        assert result.facts[0]["commentary"] is False
        notes = await assistant_notes.render(db, session_id=live.id)
    assert "bring it up only if it bears on what they are doing now" in notes["text"]


def test_jarvis_is_told_to_listen_first_and_say_things_once():
    assert "the user speaks first" in NATURAL_UPDATE_PROMPT
    assert "Once you have said something it is said" in NATURAL_UPDATE_PROMPT


def test_announcement_text_names_task_and_result_without_identifiers():
    fact = {"goal": "Write a Hello World page", "summary": "The page is ready.", "event_type": "task.completed",
        "presentation_id": "p-123", "task_id": "t-456", "communication_assessment": {"classification": "possibly_unheard"}}
    text = announcement_text(fact)
    assert '"Write a Hello World page" finished' in text and "The page is ready." in text
    assert "p-123" not in text and "t-456" not in text and "asked to hear it again or later" in text


@pytest.mark.asyncio
async def test_adapter_speaks_requested_outcomes_and_refreshes_notes_quietly(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    socket = FakeLiveSocket()

    async def create(**_: Any) -> dict[str, Any]:
        return {"session": {"id": "live_notes"}, "transport": {"sdp": "answer"}}

    async def connect(*_: Any, **__: Any) -> FakeLiveSocket:
        return socket

    async def on_event(*_: Any) -> None:
        return None

    notes = {"text": "JARVIS NOTES\nWaiting for the user:\n- Nothing.", "signature": "s1"}
    adapter = OpenAILiveAdapter(session_creator=create, websocket_connector=connect)
    config = OpenAILiveAdapter._session_config({"assistant_notes": notes})
    assert "JARVIS NOTES" in config["instructions"] and "CURRENT_ATTENTION_CHECKLIST" not in config["instructions"]
    await adapter.connect(session_id="s", generation=1, context={"assistant_notes": notes}, on_event=on_event, sdp_offer="offer")
    await wait_for_sideband(adapter, ("s", 1))
    # Unchanged notes and no facts: nothing is injected.
    await adapter.create_response(session_id="s", generation=1, request_id="u0", response_kind="task_update",
        presentation_ids=(), facts=(), context={"attention_context": {"items": [], "deltas": []}, "assistant_notes": notes})
    assert [m["type"] for m in socket.sent] == ["session.update"]
    fact = {"goal": "Write a Hello World page", "summary": "The page is ready.", "event_type": "task.completed",
        "presentation_id": "p1", "commentary": True, "notification": {"intent": "requested"}}
    changed = {"text": notes["text"].replace("- Nothing.", '- "Write a Hello World page" finished.'), "signature": "s2"}
    await adapter.create_response(session_id="s", generation=1, request_id="u1", response_kind="task_update",
        presentation_ids=("p1",), facts=(fact,), context={"attention_context": {"items": [], "deltas": []}, "assistant_notes": changed})
    commentary, thinking = socket.sent[-2], socket.sent[-1]
    assert commentary["type"] == "session.commentary.append" and "The page is ready." in commentary["content"]
    assert "p1" not in commentary["content"]
    assert thinking["type"] == "session.thinking.append" and "finished." in thinking["content"]
    session = adapter._sessions[("s", 1)]
    assert session.pending_commentary[commentary["event_id"]][1] == ("p1",)
    assert json.loads(session.pending_commentary[commentary["event_id"]][2])["notification"]["intent"] == "requested"
    await adapter.close(session_id="s", generation=1, reason="test", emit_event=False)


@pytest.mark.asyncio
async def test_spoken_update_waits_while_the_user_is_speaking(monkeypatch):
    live, task, pid = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        held = await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=True, commentary=True, terminal_only=True, quiet_context=True)
        assert held is None
        ready = await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=False, commentary=True)
        assert ready.facts[0]["commentary"] is True


@pytest.mark.asyncio
async def test_bookkeeper_assesses_delivered_reminders(monkeypatch):
    from app.services.jarvis import observer as module
    from datetime import timedelta
    live, task, _ = await requested_outcome(monkeypatch)
    reminder = (await task_service.dispatch(goal="Remind me: Stretch", origin_surface="jarvis_reminder",
        idempotency_key="stretch")).task
    async with session_scope() as db:
        db.add(TaskPresentation(task_id=reminder.id, candidate_type="reminder", state="pending", importance="normal",
            coalescing_key=f"task:{reminder.id}:reminder", source_task_event_id=None, idempotency_key="stretch-reminder",
            required_facts_json={"goal": "Remind me: Stretch", "summary": "Stretch", "event_type": "task.reminder.due"}))
    async with session_scope() as db:
        row = (await db.execute(select(TaskPresentation).where(TaskPresentation.candidate_type == "reminder"))).scalar_one()
        await JarvisDomainRepository(db).append_session_event_once(session_id=live.id, event_type="attention.context_exposed",
            payload_json={"presentation_id": row.id, "generation": live.generation}, idempotency_key="reminder-exposed")
        await JarvisDomainRepository(db).append_session_event_once(session_id=live.id, event_type="provider.assistant_transcript_delta",
            payload_json={"delta": "Time to stretch!", "start_ms": 500, "end_ms": 1500}, idempotency_key="reminder-said")
        (await db.get(LiveSession, live.id)).controller_id = "owner"
    from tests.test_conversation_observer import evidence
    await conversation_observer.ingest(session_id=live.id, generation=live.generation, controller_id="owner",
        sequence=1, reports=evidence()["playback"])
    real_now = module.now
    monkeypatch.setattr(module, "now", lambda: real_now() + timedelta(seconds=8))
    await conversation_observer.collect()
    async with session_scope() as db:
        job = (await db.execute(select(ConversationObservation))).scalars().one()
        assert row.id in {p["presentation_id"] for p in job.input_json["presentations"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("importance,event_type,held", [("normal", "task.failed", True), ("high", "task.failed", False),
    ("high", "task.completed", True)])
async def test_only_important_failures_may_interrupt_a_speaking_user(monkeypatch, importance, event_type, held):
    live, task, pid = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        row = await db.get(TaskPresentation, pid)
        row.importance = importance
        row.required_facts_json = {**row.required_facts_json, "event_type": event_type}
    async with session_scope() as db:
        result = await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=True, commentary=True, terminal_only=True, quiet_context=True)
        assert (result is None) is held


@pytest.mark.asyncio
async def test_notes_mention_a_running_retry_of_a_failed_task(monkeypatch):
    from app.db.tables import Task
    live, task, pid = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        row = await db.get(TaskPresentation, pid)
        row.required_facts_json = {**row.required_facts_json, "event_type": "task.failed"}
        stored = (await db.execute(select(Task).where(Task.id == row.task_id))).scalar_one()
        stored.status = "queued"
    async with session_scope() as db:
        notes = await assistant_notes.render(db, session_id=live.id)
    assert "A retry is already running" in notes["text"]


@pytest.mark.asyncio
async def test_notes_list_background_follow_up_tasks(monkeypatch):
    live, task, _ = await requested_outcome(monkeypatch)
    await task_service.dispatch(goal="Write a desk checklist using only the user's request", origin_surface="orchestration",
        idempotency_key="follow-up")
    async with session_scope() as db:
        notes = await assistant_notes.render(db, session_id=live.id)
    assert "Started in the background" in notes["text"] and "desk checklist" in notes["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("idle", [True, False])
async def test_optional_result_is_offered_once_when_the_conversation_is_idle(monkeypatch, idle):
    live, task, pid = await requested_outcome(monkeypatch)
    async with session_scope() as db:
        row = await db.get(TaskPresentation, pid)
        row.required_facts_json = {**row.required_facts_json, "notification": {"intent": "discretionary", "revision": 1}}
    async with session_scope() as db:
        result = await task_presentation_service.reserve_in_session(db, session_id=live.id, generation=live.generation,
            user_owns_floor=False, commentary=True, conversation_idle=idle)
        assert result.facts[0]["commentary"] is idle
        if idle:
            assert "No update was requested" in announcement_text(result.facts[0])


def test_spoken_prompts_match_the_kind_of_update():
    question = announcement_text({"event_type": "task.requires_input", "goal": "Write a page", "question": "Blue or green?"})
    assert "needs a decision" in question and "not finished" in question and "Blue or green?" in question
    reminder = announcement_text({"event_type": "task.reminder.due", "goal": "Remind me: Stretch", "summary": "Stretch"})
    assert reminder.startswith("A reminder is due now: Stretch")
    assert "finished" not in reminder


@pytest.mark.asyncio
async def test_unchanged_notes_are_not_sent_to_live_again():
    adapter, sent = OpenAILiveAdapter(), []
    class Provider:
        notes_signature = "same"
        pending_commentary: dict = {}
    provider, emitted = Provider(), []
    async def send(_, event): sent.append(event)
    async def emit(_, kind, payload, event_id=None): emitted.append((kind, payload))
    adapter._send, adapter._emit = send, emit
    await adapter._send_notes_update(provider, request_id="r", facts=({"presentation_id": "p1"},),
        notes={"text": "notes", "signature": "same"})
    assert sent == [] and emitted[0][1]["presentation_ids"] == ["p1"]
    await adapter._send_notes_update(provider, request_id="r2", facts=(), notes={"text": "new", "signature": "other"})
    assert [event["type"] for event in sent] == ["session.thinking.append"]


@pytest.mark.asyncio
async def test_an_opening_needs_the_user_to_have_spoken_and_a_real_pause():
    await jarvis_coordinator.accept_text_turn("Begin", idempotency_key="opening-start")
    live = await jarvis_coordinator.get_active_session()
    long_ago = utc_now() - timedelta(seconds=30)
    moments = jarvis_coordinator._conversation_moments
    async with session_scope() as db:
        await JarvisDomainRepository(db).append_session_event_once(session_id=live.id,
            event_type="provider.assistant_transcript_delta", payload_json={"delta": "Hello"}, idempotency_key="said")
        for row in (await db.execute(select(LiveSessionEvent).where(LiveSessionEvent.session_id == live.id))).scalars().all():
            row.created_at = long_ago
    async with session_scope() as db:
        assert (await moments(db, live.id, "listening"))[2] is False  # Jarvis alone never opens the floor
        await JarvisDomainRepository(db).append_session_event_once(session_id=live.id,
            event_type="provider.user_transcript_delta", payload_json={"delta": "Do something"}, idempotency_key="asked")
        assert (await moments(db, live.id, "listening"))[2] is False  # they just finished speaking
        for row in (await db.execute(select(LiveSessionEvent).where(LiveSessionEvent.session_id == live.id))).scalars().all():
            row.created_at = long_ago
    async with session_scope() as db:
        assert (await moments(db, live.id, "listening"))[2] is True
        assert (await moments(db, live.id, "thinking"))[2] is False
