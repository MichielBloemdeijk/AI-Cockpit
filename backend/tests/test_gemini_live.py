"""Gemini Live behind the Live adapter (plan 24): translation, provider switch and a local WebRTC call.

Nothing reaches Gemini: its WebSocket is a fake. The call test runs aiortc peers over loopback.
"""
import asyncio
import base64
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.jarvis import gemini_live
from app.services.jarvis.client_delegation import ClientDelegation
from app.services.jarvis.openai_live_adapter import OpenAILiveAdapter, SCREEN_DELEGATION

CONFIG = {"provider": "gemini", "model": "gemini-4-live", "voice": "Kore", "instructions": "Be Jarvis."}


class FakeGemini:
    def __init__(self):
        self.sent = []
        self.inbox: asyncio.Queue = asyncio.Queue()

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def recv(self):
        return await self.inbox.get()

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.inbox.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self):
        self.inbox.put_nowait(None)


class FakeSpeaker:
    def __init__(self):
        self.audio = bytearray()
        self.cleared = 0

    def push(self, pcm):
        self.audio += pcm

    def clear(self):
        self.cleared += 1

    @property
    def buffered_ms(self):
        return len(self.audio) / 48

    def stop(self):
        pass


def bridge():
    item = gemini_live.GeminiBridge(CONFIG)
    item.gemini = FakeGemini()
    item.gemini_ready.set()
    item.speaker = FakeSpeaker()
    return item


def drain(item):
    events = []
    while not item.events.empty():
        raw = item.events.get_nowait()
        events.append(None if raw is None else json.loads(raw))
    return events


@pytest.mark.asyncio
async def test_gemini_speech_becomes_gpt_live_events():
    item = bridge()
    item.clock_start = time.monotonic() - 10.0  # ten seconds into the call
    item.input_ms = 1200
    await item._on_gemini({"serverContent": {"inputTranscription": {"text": "Remind me"}}})
    item.input_ms = 1800
    await item._on_gemini({"serverContent": {"inputTranscription": {"text": " at six."}}})
    await item._on_gemini({"toolCall": {"functionCalls": [{"id": "call-1", "name": "delegate", "args": {}}]}})
    pcm = b"\x01\x02" * 24000  # one second of 24 kHz audio, still queued for the caller
    await item._on_gemini({"serverContent": {"modelTurn": {"parts": [
        {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(pcm).decode()}}]},
        "outputTranscription": {"text": "Reminder set."}}})
    await item._on_gemini({"serverContent": {"interrupted": True}})
    events = drain(item)
    assert events[0] == {"type": "session.input_transcript.delta", "delta": "Remind me", "start_ms": 1200, "end_ms": 1200}
    # The turn keeps its start, so words that arrive after the delegation still belong to its request.
    assert events[1] == {"type": "session.input_transcript.delta", "delta": " at six.", "start_ms": 1200, "end_ms": 1800}
    assert events[2] == {"type": "session.delegation.created", "offset_ms": 1800,
                         "delegation": {"id": "call-1", "target": "client"}}
    # Jarvis's words carry when the caller hears them (the queued second), so playback can prove they were said.
    said = next(e for e in events if e["type"] == "session.output_transcript.delta")
    assert said["delta"] == "Reminder set."
    assert 10_000 <= said["start_ms"] <= 10_100 and 11_000 <= said["end_ms"] <= 11_100
    assert said["end_ms"] - said["start_ms"] in (999, 1000, 1001)
    assert bytes(item.speaker.audio) == pcm and item.speaker.cleared == 1


@pytest.mark.asyncio
async def test_a_new_turn_starts_after_jarvis_spoke():
    item = bridge()
    item.input_ms = 1000
    await item._on_gemini({"serverContent": {"inputTranscription": {"text": "Hello."}}})
    await item._on_gemini({"serverContent": {"modelTurn": {"parts": [
        {"inlineData": {"data": base64.b64encode(b"\0\1").decode()}}]}}})
    item.input_ms = 5000
    await item._on_gemini({"serverContent": {"inputTranscription": {"text": "Next."}}})
    events = [event for event in drain(item) if event["type"] == "session.input_transcript.delta"]
    assert events[-1]["start_ms"] == 5000


@pytest.mark.asyncio
async def test_router_receipts_and_updates_become_gemini_messages():
    item = bridge()
    await item._on_gemini({"toolCall": {"functionCalls": [{"id": "call-1", "name": "delegate"}]}})
    drain(item)
    await item.send(json.dumps({"type": "session.commentary.append", "event_id": "client-result:1",
                                "delegation_id": "call-1", "content": "Reminder set for six."}))
    # A second answer to the same call (it was already answered) is not sent.
    await item.send(json.dumps({"type": "session.commentary.append", "delegation_id": "call-1", "content": "x"}))
    await item.send(json.dumps({"type": "session.commentary.append", "event_id": "jarvis-live-update:r:0",
                                "delegation_id": None, "content": "The report is ready."}))
    await item.send(json.dumps({"type": "session.thinking.append", "event_id": "jarvis-live-update:r:1",
                                "content": "(Private context.)"}))
    await item.send(json.dumps({"type": "response.item.create", "item": {"type": "message", "role": "user",
                                "content": [{"type": "input_text", "text": "typed words"}]}}))
    await item.send(json.dumps({"type": "response.create"}))
    await item.send(json.dumps({"type": "session.update", "session": {}}))
    sent = item.gemini.sent
    assert sent[0] == {"toolResponse": {"functionResponses": [
        {"id": "call-1", "name": "delegate", "response": {"result": "Reminder set for six."}}]}}
    assert sent[1]["clientContent"]["turnComplete"] is True
    assert "The report is ready." in sent[1]["clientContent"]["turns"][0]["parts"][0]["text"]
    assert sent[2] == {"clientContent": {"turns": [{"role": "user", "parts": [{"text": "(Private context.)"}]}],
                                         "turnComplete": False}}
    assert sent[3] == {"clientContent": {"turns": [{"role": "user", "parts": [{"text": "typed words"}]}],
                                         "turnComplete": True}}
    assert len(sent) == 4
    acks = drain(item)
    assert {"type": "session.commentary.appended", "client_event_id": "client-result:1"} in acks
    assert {"type": "session.thinking.appended", "client_event_id": "jarvis-live-update:r:1"} in acks


@pytest.mark.asyncio
async def test_silent_delegation_screen_look_and_cancellation():
    item = bridge()
    await item._on_gemini({"toolCall": {"functionCalls": [
        {"id": "call-1", "name": "delegate"}, {"id": "look-1", "name": "look_at_screen", "args": {"question": "What?"}},
        {"id": "call-2", "name": "delegate"}]}})
    events = drain(item)
    assert {"type": "session.screen.requested", "call_id": "look-1", "question": "What?"} in events
    await item.send(json.dumps({"type": "session.delegation.done", "delegation_id": "call-1"}))
    await item.send(json.dumps({"type": "session.screen.result", "call_id": "look-1", "output": {"speak": "x"},
                                "images": ["anBlZw=="]}))
    await item._on_gemini({"toolCallCancellation": {"ids": ["call-2"]}})
    await item.send(json.dumps({"type": "session.commentary.append", "delegation_id": "call-2", "content": "late"}))
    sent = item.gemini.sent
    assert sent[0]["toolResponse"]["functionResponses"][0]["id"] == "call-1"
    # The screenshot rides inside the look's response: a separate video frame is not ordered with it.
    assert sent[1]["toolResponse"]["functionResponses"][0] == {
        "id": "look-1", "name": "look_at_screen", "response": {"speak": "x"},
        "parts": [{"inlineData": {"mimeType": "image/jpeg", "data": "anBlZw=="}}]}
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_close_reports_session_closed_with_usage_and_ends_the_sideband():
    item = bridge()
    gemini_live._bridges[item.provider_session_id] = item
    await item._on_gemini({"usageMetadata": {"promptTokenCount": 10, "responseTokenCount": 5}})
    await item.send(json.dumps({"type": "session.close"}))
    events = drain(item)
    assert events[0]["type"] == "session.closed"
    assert events[0]["usage"] == {"gemini_tokens": {"promptTokenCount": 10, "responseTokenCount": 5,
                                                    "thoughtsTokenCount": 0, "totalTokenCount": 0}}
    assert events[-1] is None and item.provider_session_id not in gemini_live._bridges


@pytest.mark.asyncio
async def test_go_away_resumes_on_a_new_connection(monkeypatch):
    item = bridge()
    old = item.gemini
    fresh = FakeGemini()
    opened = []

    async def reopen():
        opened.append(item.handle)
        return fresh

    monkeypatch.setattr(item, "_open_gemini", reopen)
    task = asyncio.create_task(item._receive_gemini())
    old.inbox.put_nowait(json.dumps({"sessionResumptionUpdate": {"resumable": True, "newHandle": "h-1"}}))
    old.inbox.put_nowait(json.dumps({"goAway": {"timeLeft": "5s"}}))
    old.inbox.put_nowait(None)
    for _ in range(50):
        if item.gemini is fresh:
            break
        await asyncio.sleep(0.01)
    assert opened == ["h-1"] and item.gemini is fresh and not item.closing
    await item.close()
    task.cancel()


def test_gemini_setup_carries_compression_resumption_and_blocking_functions():
    setup = gemini_live.gemini_setup(CONFIG, "handle")
    assert setup["model"] == "models/gemini-4-live"
    assert setup["sessionResumption"] == {"handle": "handle"}
    assert "slidingWindow" in setup["contextWindowCompression"]
    assert setup["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MINIMAL"
    names = [item["name"] for item in setup["tools"][0]["functionDeclarations"]]
    assert names == ["delegate", "look_at_screen"]
    assert all(item["behavior"] == "BLOCKING" for item in setup["tools"][0]["functionDeclarations"])


def test_the_voice_model_preference_picks_the_provider_config():
    gpt = OpenAILiveAdapter._session_config({"preferences": {"voice_model": "gpt_live"}})
    gemini = OpenAILiveAdapter._session_config({"preferences": {"voice_model": "gemini_live"}})
    assert "provider" not in gpt and SCREEN_DELEGATION in gpt["instructions"]
    assert gemini["provider"] == "gemini" and gemini["voice"] == settings.gemini_live_voice
    assert SCREEN_DELEGATION not in gemini["instructions"] and "look_at_screen" in gemini["instructions"]
    assert gemini["delegation"]["responses"]["tools"] == gpt["delegation"]["responses"]["tools"]
    # The chosen Gemini voice is used; an unknown name falls back to the default rather than failing the call.
    chosen = OpenAILiveAdapter._session_config({"preferences": {"voice_model": "gemini_live", "gemini_voice": "Sulafat"}})
    unknown = OpenAILiveAdapter._session_config({"preferences": {"voice_model": "gemini_live", "gemini_voice": "Bob"}})
    assert chosen["voice"] == "Sulafat" and unknown["voice"] == settings.gemini_live_voice


@pytest.mark.asyncio
async def test_the_gemini_voice_preference_is_kept_and_validated():
    from app.models.jarvis import GEMINI_VOICES, JarvisPreferencesPatch
    from app.services.jarvis.preferences import jarvis_preferences_service
    assert len(GEMINI_VOICES) == 30
    with pytest.raises(ValueError):
        JarvisPreferencesPatch(gemini_voice="Bob")
    before = await jarvis_preferences_service.get()
    patch = JarvisPreferencesPatch(gemini_voice="Charon").model_dump(exclude_unset=True)
    after, voice_changed = await jarvis_preferences_service.patch(patch)
    assert before.gemini_voice == "Kore" and after.gemini_voice == "Charon" and not voice_changed
    # Every voice in the catalogue has a playable sample listed for Settings.
    manifest = json.loads((Path(__file__).resolve().parents[2] / "frontend/public/voices/gemini/manifest.json")
                          .read_text(encoding="utf-8"))
    assert {voice["name"] for voice in manifest["voices"]} == set(GEMINI_VOICES)
    root = Path(__file__).resolve().parents[2] / "frontend/public"
    assert all((root / voice["sample"].lstrip("/")).is_file() for voice in manifest["voices"])


@pytest.mark.asyncio
async def test_a_gemini_config_is_bridged_and_its_sideband_is_the_bridge(monkeypatch):
    created = {}

    async def fake_create(**kwargs):
        created.update(kwargs)
        return {"session": {"id": "gemini-live-x"}, "transport": {"sdp": "answer"}}

    monkeypatch.setattr(gemini_live, "create_session", fake_create)
    adapter = OpenAILiveAdapter()
    result = await adapter._default_session_creator(api_key="k", sdp_offer="offer",
                                                    session_config={"provider": "gemini"}, data_channel_id=4)
    assert result["session"]["id"] == "gemini-live-x" and created["data_channel_id"] == 4
    item = bridge()
    gemini_live._bridges[item.provider_session_id] = item
    try:
        socket = await OpenAILiveAdapter._default_websocket_connector(
            OpenAILiveAdapter._sideband_url(item.provider_session_id))
        assert socket is item and drain(item) == [{"type": "session.started"}]
    finally:
        gemini_live._bridges.pop(item.provider_session_id, None)


@pytest.mark.asyncio
async def test_client_delegation_releases_a_waiting_gemini_call():
    socket = SimpleNamespace(waits_for_delegations=True, sent=[])

    async def send(message):
        socket.sent.append(json.loads(message))

    socket.send = send
    await ClientDelegation.delegation_done(SimpleNamespace(socket=socket, closing=False), "call-1")
    assert socket.sent == [{"type": "session.delegation.done", "delegation_id": "call-1"}]
    gpt_socket = SimpleNamespace(sent=[])
    await ClientDelegation.delegation_done(SimpleNamespace(socket=gpt_socket, closing=False), "call-1")
    assert gpt_socket.sent == []


@pytest.mark.asyncio
async def test_a_webrtc_call_reaches_gemini_and_hears_it(monkeypatch):
    """A local aiortc caller, like the phone: pre-negotiated event channel, audio both ways."""
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
    from aiortc.mediastreams import AudioStreamTrack

    class Tone(AudioStreamTrack):
        async def recv(self):
            frame = await super().recv()
            frame.planes[0].update(b"\x00\x10" * (len(bytes(frame.planes[0])) // 2))
            return frame

    fake = FakeGemini()

    async def open_fake(self):
        self.gemini_ready.set()
        return fake

    monkeypatch.setattr(settings, "ai_studio_key", "fixture-key")
    monkeypatch.setattr(gemini_live.GeminiBridge, "_open_gemini", open_fake)
    caller = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    channel = caller.createDataChannel("oai-events", negotiated=True, id=4)
    messages, heard = [], []
    channel.on("message", messages.append)
    caller.addTrack(Tone())

    @caller.on("track")
    def on_track(track):
        async def listen():
            while True:
                frame = await track.recv()
                if any(bytes(frame.planes[0])):
                    heard.append(frame)
        asyncio.ensure_future(listen())

    await caller.setLocalDescription(await caller.createOffer())
    created = await gemini_live.create_session(sdp_offer=caller.localDescription.sdp,
                                               session_config=CONFIG, data_channel_id=4)
    item = gemini_live._bridges[created["session"]["id"]]
    try:
        await caller.setRemoteDescription(RTCSessionDescription(sdp=created["transport"]["sdp"], type="answer"))
        for _ in range(200):
            audio = [m for m in fake.sent if "realtimeInput" in m]
            if messages and audio:
                break
            await asyncio.sleep(0.05)
        assert json.loads(messages[0])["type"] == "session.started"
        # The client sees transcripts too: it counts them as activity and hangs up an idle call.
        await item._on_gemini({"serverContent": {"outputTranscription": {"text": "Hello."}}})
        for _ in range(40):
            if any(json.loads(m)["type"] == "session.output_transcript.delta" for m in messages):
                break
            await asyncio.sleep(0.05)
        assert any(json.loads(m)["type"] == "session.output_transcript.delta" for m in messages)
        chunk = base64.b64decode(audio[0]["realtimeInput"]["audio"]["data"])
        assert audio[0]["realtimeInput"]["audio"]["mimeType"] == "audio/pcm;rate=16000" and any(chunk)
        item.speaker.push(b"\x00\x20" * 24000)  # one second of Gemini's 24 kHz audio
        for _ in range(100):
            if heard:
                break
            await asyncio.sleep(0.05)
        assert heard, "the caller heard nothing"
    finally:
        await item.close(reason="test")
        await caller.close()
