"""Plan 22: screens the owner talks about are kept with their words, looked at on request and handed to workers."""
from __future__ import annotations

import asyncio
import base64
from contextlib import aclosing
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw
import pytest
from sqlalchemy import select

from app.db.session import session_scope
from app.db.tables import ConversationImage, LiveSession
from app.main import app
from app.services.jarvis.brain import restricted_brain_gateway
from app.services.jarvis.session_images import app_name, same_screen, session_images
from app.services.tasks.capture import task_capture_service
from app.services.tasks.service import task_service
from test_task_capture import _paired_live_phone, _phone_uploads


def screen(colour=(240, 240, 240), stripe=None, size=(360, 800)) -> bytes:
    image = Image.new("RGB", size, colour)
    if stripe:
        ImageDraw.Draw(image).rectangle((0, 0, size[0], size[1] // 2), fill=stripe)
    out = BytesIO()
    image.save(out, format="JPEG")
    return out.getvalue()


def test_only_a_practically_unchanged_screen_counts_as_the_same() -> None:
    assert same_screen(screen(), screen(size=(720, 1600)))
    assert not same_screen(screen(), screen(stripe=(20, 20, 200)))
    assert not same_screen(screen(stripe=(20, 20, 200)), screen(stripe=(200, 20, 20)))
    assert app_name("com.zalando.android") == "Zalando" and app_name(None) is None


async def _conversation(live_session) -> str:
    async with session_scope() as session:
        return (await session.get(LiveSession, live_session["id"])).conversation_id


async def _turn(device, activation_id, live_session, jpeg, *, app="com.zalando.android", said=None):
    """One spoken turn: speech starts, the phone captures and uploads, the words arrive."""
    sid, generation = live_session["id"], live_session["generation"]
    session_images._last_speech.pop((sid, generation), None)
    session_images.on_user_speech(sid, generation)
    turn = session_images._turns[(sid, generation)]
    fresh = await task_capture_service.request_fresh(session_id=sid, generation=generation,
                                                     request_identity=turn.identity)
    now = datetime.now(timezone.utc)
    expires = fresh.expires_at if fresh.expires_at.tzinfo else fresh.expires_at.replace(tzinfo=timezone.utc)
    report = await device.put(f"/api/jarvis/captures/{fresh.capture_id}/status", json={
        "activation_id": activation_id, "capture_mode": "fresh", "status": "captured", "revision": 2,
        "captured_at": now.isoformat(), "expires_at": expires.isoformat(), "foreground_app": app,
        "session_id": sid, "generation": generation})
    assert report.status_code == 200, report.text
    await _phone_uploads(device, activation_id, live_session, fresh.capture_id, now, jpeg)
    if said:
        session_images.on_user_said(sid, generation, said)
    for _ in range(100):
        if not [task for task in session_images._tasks if not task.done()]:
            break
        await asyncio.sleep(.02)
    return fresh.capture_id


async def _album(conversation_id) -> list[ConversationImage]:
    async with session_scope() as session:
        return list((await session.execute(select(ConversationImage).where(
            ConversationImage.conversation_id == conversation_id).order_by(ConversationImage.number))).scalars())


@pytest.mark.asyncio
async def test_each_turn_keeps_its_screen_with_the_owners_words() -> None:
    device, activation_id, live_session = await _paired_live_phone(ASGITransport(app=app))
    async with aclosing(device):
        conversation = await _conversation(live_session)
        await _turn(device, activation_id, live_session, screen(stripe=(20, 20, 200)), said="I like this blue")
        # The owner says more about the same screen: no second image, the words join.
        await _turn(device, activation_id, live_session, screen(stripe=(20, 20, 200)), said="but in a")
        # A fuller transcript of the same words replaces the partial one.
        session_images.on_user_said(live_session["id"], live_session["generation"], "but in a size M")
        for _ in range(50):
            if not [task for task in session_images._tasks if not task.done()]:
                break
            await asyncio.sleep(.02)
        await _turn(device, activation_id, live_session, screen(stripe=(200, 20, 20)), said="this one is too expensive")
        # Jarvis's own screen is not something the owner shows it.
        await _turn(device, activation_id, live_session, screen(stripe=(20, 200, 20)),
                    app="nl.sander.aicockpit.jarvis", said="open my tasks")
    album = await _album(conversation)
    assert [(image.number, image.foreground_app, image.seen) for image in album] == [
        (1, "com.zalando.android", False), (2, "com.zalando.android", False)]
    assert album[0].said == "I like this blue / but in a size M"
    assert album[1].said == "this one is too expensive"
    context = await session_images.router_context(conversation)
    assert "Phone now: Zalando, as in #2 (not seen by you yet" in context
    assert '#1 · ' in context and 'the owner said: "I like this blue / but in a size M"' in context


@pytest.mark.asyncio
async def test_a_delegation_reuses_its_turns_capture() -> None:
    device, activation_id, live_session = await _paired_live_phone(ASGITransport(app=app))
    async with aclosing(device):
        sid, generation = live_session["id"], live_session["generation"]
        capture_id = await _turn(device, activation_id, live_session, screen(stripe=(20, 20, 200)))
        identity = session_images.turn_identity(sid, generation)
        task_capture_service.alias(session_id=sid, generation=generation, identity="delegation-9", target=identity)
        again = await task_capture_service.request_fresh(session_id=sid, generation=generation,
                                                         request_identity="delegation-9")
        assert again.capture_id == capture_id
        # The look waits for nothing: the capture is uploaded and kept already.
        looked = await asyncio.wait_for(restricted_brain_gateway.execute(
            tool_name="look_at_screen", arguments={"question": "Which colour is this?"}, call_id="look-9",
            conversation_id="unused", origin_turn_id=None, session_id=sid, generation=generation,
            capture_request_identity="delegation-9"), 5)
    assert looked.output["session_image"] == 1
    album = await _album(await _conversation(live_session))
    assert len(album) == 1 and album[0].seen


@pytest.mark.asyncio
async def test_earlier_images_are_looked_at_and_handed_to_workers_by_number() -> None:
    from app.services.jarvis.screen_look import split_screenshot
    device, activation_id, live_session = await _paired_live_phone(ASGITransport(app=app))
    async with aclosing(device):
        sid, generation = live_session["id"], live_session["generation"]
        conversation = await _conversation(live_session)
        await _turn(device, activation_id, live_session, screen(stripe=(20, 20, 200)), said="I like this blue")
        await _turn(device, activation_id, live_session, screen(stripe=(200, 20, 20)), said="and this red one")
        looked = await restricted_brain_gateway.execute(
            tool_name="look_at_screen", arguments={"question": "Compare the two I liked", "images": [1, 2]},
            call_id="look-old", conversation_id=conversation, origin_turn_id=None, session_id=sid,
            generation=generation)
        visible, references = split_screenshot(looked.output)
        assert visible["images_attached"] == [1, 2] and len(references) == 2
        assert "I like this blue" in references[0]["note"]
        with pytest.raises(ValueError, match="#7"):
            await restricted_brain_gateway.execute(
                tool_name="dispatch_task", arguments={"goal": "Make a wishlist", "intent_id": "w",
                                                      "images": [1, 7]},
                call_id="dispatch-bad", conversation_id=conversation, origin_turn_id=None,
                session_id=sid, generation=generation, turn_scope="images-turn")
        admitted = await restricted_brain_gateway.execute(
            tool_name="dispatch_task", arguments={"goal": "Make a wishlist of what I liked", "intent_id": "w",
                                                  "images": [2, 1]},
            call_id="dispatch-good", conversation_id=conversation, origin_turn_id=None,
            session_id=sid, generation=generation, turn_scope="images-turn-2")
    detail = await task_service.get_task(admitted.output["internal_task_id"])
    images = detail.runs[-1].configuration_json["images"]
    assert [item["number"] for item in images] == [2, 1]
    assert images[1]["said"] == "I like this blue" and images[1]["app"] == "Zalando"


@pytest.mark.asyncio
async def test_a_follow_up_brings_its_images_and_a_running_worker_still_takes_it_in() -> None:
    from app.services.tasks.service import _steerable
    conversation = (await _seed_album()).conversation_id
    task = await task_service.dispatch(goal="Make a wishlist", origin_surface="test", idempotency_key="wish")
    [reference] = await session_images.resolve(conversation, [1])
    follow = await task_service.continue_task(task.task.id, content="Add this one too", origin="jarvis",
                                              idempotency_key="wish-more", images=(reference,))
    assert follow.run.configuration_json["images"][0]["number"] == 1
    assert await task_service.turn_images(follow.turn) == [reference]
    current = SimpleNamespace(execution_kind="agent", configuration_json={})
    assert _steerable(current, follow.run)


async def _seed_album() -> ConversationImage:
    from app.services.jarvis.daily import jarvis_daily_service
    accepted = await jarvis_daily_service.accept_text_turn("hello", idempotency_key="album-seed")
    data = base64.b64encode(screen(stripe=(20, 20, 200))).decode()
    return await session_images.add_pasted(conversation_id=accepted.conversation.id, data=data,
                                           said="a jacket I found")


@pytest.mark.asyncio
async def test_pasted_images_join_the_album_and_reach_the_router(monkeypatch) -> None:
    from app.services.jarvis.voice_session_adapter import fake_voice_session_adapter
    png = BytesIO()
    Image.new("RGB", (40, 30), (10, 120, 10)).save(png, format="PNG")
    data = "data:image/png;base64," + base64.b64encode(png.getvalue()).decode()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.post("/api/auth/login", json={"password": ""})
        empty = await client.post("/api/jarvis/turns/text", json={"content": " ", "idempotency_key": "nothing"})
        assert empty.status_code == 400
        broken = await client.post("/api/jarvis/turns/text", json={
            "content": "look", "idempotency_key": "broken", "images": [{"data": "bm90IGFuIGltYWdlIGF0IGFsbA=="}]})
        assert broken.status_code == 400
        accepted = await client.post("/api/jarvis/turns/text", json={
            "content": "Is this jacket any good?", "idempotency_key": "pasted", "images": [{"data": data}]})
        assert accepted.status_code == 202, accepted.text
    body = accepted.json()
    assert body["message"]["content"] == "Is this jacket any good? [1 pasted image]"
    album = await _album(body["conversation"]["id"])
    assert [(image.source, image.said) for image in album] == [("pasted", "Is this jacket any good? [1 pasted image]")]
    assert fake_voice_session_adapter.sent_images == (album[0].number,)


@pytest.mark.asyncio
async def test_a_message_typed_during_voice_is_part_of_the_next_delegated_request() -> None:
    from app.services.jarvis.client_delegation import ClientDelegation, user_message

    class Recorder:
        def record(self, *_args, **_kwargs):
            pass

    delegation = ClientDelegation(object(), Recorder())
    session = SimpleNamespace(session_id="s", generation=1, delegations={
        "first": SimpleNamespace(offset_ms=500), "second": SimpleNamespace(offset_ms=1500)})
    key = ("s", 1)
    delegation.fragments[key] = [{"role": "user", "text": "Find me a jacket.", "start_ms": 0, "end_ms": 400}]
    delegation.delegation_arrival[(*key, "first")] = 1
    delegation.typed(session, "https://shop.example/jacket-42", images=(3,))
    delegation.fragments[key].append({"role": "user", "text": " Like this one.", "start_ms": 1000, "end_ms": 1400})
    delegation.delegation_arrival[(*key, "second")] = 3
    scope = delegation.request_context(session, "second")
    assert scope["text"] == "Like this one. https://shop.example/jacket-42"
    assert scope["pasted_images"] == [3]
    assert "jacket-42" not in delegation.request_context(session, "first")["text"]
    assert await user_message("plain", None, []) == {"role": "user", "content": "plain"}


@pytest.mark.asyncio
async def test_images_added_to_a_brief_reach_the_build() -> None:
    conversation = (await _seed_album()).conversation_id
    task = await task_service.dispatch(goal="Build a wardrobe app", origin_surface="test",
                                       idempotency_key="brief-images", briefing=True)
    [reference] = await session_images.resolve(conversation, [1])
    added = await task_service.continue_task(task.task.id, content="It should look like this", origin="jarvis",
                                             idempotency_key="brief-images-more", images=(reference,))
    assert added.run.configuration_json["images"] == [reference]


@pytest.mark.asyncio
async def test_a_follow_up_on_a_built_app_hands_its_images_to_the_builder(monkeypatch) -> None:
    # 2026-11-28: "make the food app look like this" on a finished build was refused.
    from app.config import settings
    from app.services.tasks.workflows import load_workflow
    definition = load_workflow("build_app@1")
    monkeypatch.setattr(settings, "task_workflow_allowlist", f"build_app@1:{definition.digest}")
    conversation = (await _seed_album()).conversation_id
    [reference] = await session_images.resolve(conversation, [1])
    task = await task_service.dispatch(goal="Build a food tracker", origin_surface="test", idempotency_key="food",
                                       execution_kind="workflow", execution_config={"definition": "build_app@1"},
                                       images=(reference,))
    assert task.task.execution_kind == "workflow"
    follow = await task_service.continue_task(task.task.id, content="Make it look like this", origin="jarvis",
                                              idempotency_key="food-look", images=(reference,))
    assert follow.run.configuration_json["images"] == [reference]
    assert follow.run.configuration_json["definition"] == "build_app@1"
    plain = await task_service.continue_task(task.task.id, content="And a dark theme", origin="jarvis",
                                             idempotency_key="food-dark")
    assert "images" not in plain.run.configuration_json  # a run's images are its own
