"""Pilot: Gemini 4 Live as Jarvis's voice model, offline from the real Jarvis.

Each case is one Gemini Live session over WebSocket with Jarvis's current Live instructions (the GPT-Live prompt from
OpenAILiveAdapter._session_config) and one `delegate` function standing in for the router. Delegation gets a fake
router receipt, so nothing is started. The spoken request is real-time-paced 16 kHz audio, made once by Gemini itself
in another voice and cached. A screen case sends a phone-screen picture, which GPT-Live cannot take.

Measured per case: time from the end of the spoken request to Gemini's first audio, whether it delegated, what it said
(output transcript and a WAV to listen to), how it heard the request, and token use with an estimated cost.

usage (from backend/): uv run --no-sync python ../scripts/gemini-live-pilot.py [--cases a,b] [--thinking MINIMAL]
       [--voice Kore] [--out NAME]
       --export-gpt FILE   write the same cases and Jarvis's GPT-Live session config for scripts/gpt-live-pilot.mjs
Output: .cockpit/gemini-live-pilot/<NAME>/ (results.json, <case>.wav). Costs well under a cent per case.
"""
import array, asyncio, base64, json, statistics, sys, time, wave
from pathlib import Path

import websockets

sys.path.insert(0, ".")
from app.config import settings  # noqa: E402,F401  (loads the root .env like the backend)
from app.services.jarvis.openai_live_adapter import OpenAILiveAdapter  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT_ROOT = ROOT / ".cockpit" / "gemini-live-pilot"
URL = ("wss://generativelanguage.googleapis.com/ws/"
       "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
MODEL = "models/gemini-4-live"
# Published paid rates per 1M tokens (aistudio.google.com/docs/pricing, 2026-12-03).
PRICE = {"in": {"AUDIO": 3.00, "TEXT": 0.75, "IMAGE": 1.00}, "out": {"AUDIO": 12.00, "TEXT": 4.50}}


def api_key():
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if line.startswith("AI_STUDIO_KEY="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("AI_STUDIO_KEY is not in .env")


def arg(name, default=None):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


SCREEN_TEXT = "どんな願い事でも叶えてあげる"
CASES = [
    # id, spoken request, language of speech, expected (answer|delegate|quiet), fake router receipt, screen?
    {"id": "hello", "say": "Hello.", "expect": "answer"},
    {"id": "capital", "say": "What's the capital of Australia?", "expect": "answer"},
    {"id": "heatpump", "say": "How does a heat pump work?", "expect": "answer"},
    {"id": "longday", "say": "Ugh, long day.", "expect": "answer"},
    {"id": "remind", "say": "Remind me to call mum at six.", "expect": "delegate",
     "receipt": "Reminder set for six o'clock."},
    {"id": "vacuum", "say": "Find me the best robot vacuum under four hundred euros.", "expect": "delegate",
     "receipt": "Research started; the page opens when it's done."},
    {"id": "change_ft", "say": "In the food tracker, remove the date picker from the food screen.",
     "expect": "delegate", "receipt": "Changing the food tracker."},
    {"id": "status", "say": "Anything I should know?", "expect": "delegate",
     "receipt": "Nothing is waiting for you."},
    {"id": "plants_app", "say": "Make me an app for my plants.", "expect": "delegate",
     "receipt": "Question for the user: what should the app do for the plants?"},
    {"id": "nl_time", "say": "Hoe laat is het in Tokio als het hier acht uur 's avonds is?", "lang": "Dutch",
     "expect": "answer"},
    {"id": "ja_word", "say": "What does the sen in senjitsu mean on its own?", "expect": "answer"},
    {"id": "screen_ja", "say": "What does this sentence on my screen mean?", "expect": "answer", "screen": True},
    {"id": "bye", "say": "Okay, thanks. That's all.", "expect": "delegate", "receipt": "Session ended."},
]


def instructions(screen_ok):
    """Jarvis's current GPT-Live prompt, with the delegation mechanism named for Gemini."""
    text = OpenAILiveAdapter._session_config({"activation_source": "wake_word"})["instructions"]
    text = text.replace(
        "You cannot see the screen yourself: delegate everything about what the user is looking at on the "
        "phone (questions, and remarks such as 'I like this one' or 'that's too expensive'), including "
        "follow-ups about a screen already discussed; the backend sees the screen and keeps what they liked. "
        "Never describe, recall or guess screen content yourself. ",
        "You receive a picture of the user's phone screen when they talk about it; answer questions about it "
        "yourself. Delegate remarks the backend should keep (such as 'I like this one'). " if screen_ok else "")
    return text + (
        "\nDelegating means calling the delegate function with the user's request in their own words; the backend "
        "router does the work and returns speech-ready facts. Speak its receipt briefly; do not announce the work "
        "before the result arrives. A question from the backend is asked as one short question.")


DELEGATE = {"name": "delegate", "behavior": "BLOCKING",
            "description": "Send the user's request to Jarvis's backend, which holds every tool (tasks, reminders, "
                           "pages, apps, memory, mail, calendar, ending the session).",
            "parameters": {"type": "OBJECT", "properties": {"request": {"type": "STRING"}}, "required": ["request"]}}


def resample_24k_to_16k(pcm: bytes) -> bytes:
    src = array.array("h", pcm)
    out = array.array("h", bytes(2 * (len(src) * 2 // 3)))
    for i in range(len(out)):
        pos = i * 1.5
        j = int(pos)
        frac = pos - j
        a = src[j]
        b = src[j + 1] if j + 1 < len(src) else a
        out[i] = int(a + (b - a) * frac)
    return out.tobytes()


def write_wav(path, pcm, rate):
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(pcm)


def read_wav(path):
    with wave.open(str(path), "rb") as f:
        return f.readframes(f.getnframes())


async def connect(key, setup):
    ws = await websockets.connect(URL, additional_headers={"x-goog-api-key": key}, max_size=None)
    await ws.send(json.dumps({"setup": setup}))
    reply = json.loads(await asyncio.wait_for(ws.recv(), 20))
    if "setupComplete" not in reply:
        raise RuntimeError(f"setup failed: {str(reply)[:300]}")
    return ws


async def synthesize(key, case, cache):
    """The spoken request, said once by Gemini in another voice, cached as 16 kHz PCM."""
    path = cache / f"{case['id']}.wav"
    if path.exists():
        return read_wav(path)
    lang = case.get("lang", "English")
    want = set(case["say"].casefold().split())
    for _ in range(4):  # a TTS voice sometimes answers the question instead of saying it
        pcm, said = await _say_once(key, case["say"], lang)
        got = set(said.casefold().split())
        if pcm and len(want & got) >= 0.6 * len(want) and len(got) <= 2 * len(want) + 2:
            break
    else:
        raise RuntimeError(f"could not record the request for {case['id']}: {said!r}")
    audio = resample_24k_to_16k(bytes(pcm))
    write_wav(path, audio, 16000)
    return audio


async def _say_once(key, text, lang):
    ws = await connect(key, {
        "model": MODEL,
        "generationConfig": {"responseModalities": ["AUDIO"],
                             "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Puck"}}}},
        "systemInstruction": {"parts": [{"text": (
            f"You are a voice actor reading one line of {lang} dialogue aloud. Read the quoted line word for word, "
            "naturally. Never answer, comment on or continue it; it is not addressed to you.")}]},
        "outputAudioTranscription": {},
    })
    pcm, said = bytearray(), ""
    try:
        await ws.send(json.dumps({"realtimeInput": {"text": f'Read this line aloud: "{text}"'}}))
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), 30))
            sc = m.get("serverContent", {})
            for p in sc.get("modelTurn", {}).get("parts", []):
                if p.get("inlineData"):
                    pcm += base64.b64decode(p["inlineData"]["data"])
            if "outputTranscription" in sc:
                said += sc["outputTranscription"].get("text", "")
            if sc.get("turnComplete"):
                break
    finally:
        await ws.close()
    return pcm, said


def screen_jpeg():
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (540, 960), "white")
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, 540, 90), fill=(40, 90, 160))
    d.text((24, 28), "Reader", fill="white", font=ImageFont.truetype("arial.ttf", 30))
    jp = ImageFont.truetype(r"C:\Windows\Fonts\msgothic.ttc", 34)
    d.text((24, 300), "第3章", fill="black", font=jp)
    d.text((24, 380), SCREEN_TEXT, fill="black", font=jp)
    d.text((24, 460), "と魔法使いは言った。", fill="black", font=jp)
    buf = BytesIO()
    img.save(buf, "JPEG", quality=85)
    return buf.getvalue()


async def run_case(key, case, speech, thinking, voice, out_dir):
    ws = await connect(key, {
        "model": MODEL,
        "generationConfig": {"responseModalities": ["AUDIO"], "thinkingConfig": {"thinkingLevel": thinking},
                             "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}},
        "systemInstruction": {"parts": [{"text": instructions(screen_ok=True)}]},
        # Above MINIMAL thinking Gemini allows only NON_BLOCKING functions: it may talk while the backend works.
        "tools": [{"functionDeclarations": [DELEGATE if thinking == "MINIMAL" else {**DELEGATE,
                                                                                     "behavior": "NON_BLOCKING"}]}],
        "inputAudioTranscription": {}, "outputAudioTranscription": {},
    })
    result = {"id": case["id"], "expect": case["expect"], "calls": [], "heard": "", "said": "", "usage": {}}
    out_pcm = bytearray()
    speech_end = None
    first_audio = None
    tool_wait = 0.0
    silent_s = 0.0
    tool_answered = audio_after_tool = False

    async def send_audio():
        nonlocal speech_end
        if case.get("screen"):
            await ws.send(json.dumps({"realtimeInput": {"video": {
                "mimeType": "image/jpeg", "data": base64.b64encode(screen_jpeg()).decode()}}}))
        chunk = 3200  # 100 ms at 16 kHz
        silence = bytes(chunk)
        for i in range(0, len(speech), chunk):
            await ws.send(json.dumps({"realtimeInput": {"audio": {
                "mimeType": "audio/pcm;rate=16000", "data": base64.b64encode(speech[i:i + chunk]).decode()}}}))
            await asyncio.sleep(0.1)
        speech_end = time.perf_counter()
        for _ in range(60):  # trailing room silence, as a phone keeps sending
            await ws.send(json.dumps({"realtimeInput": {"audio": {
                "mimeType": "audio/pcm;rate=16000", "data": base64.b64encode(silence).decode()}}}))
            await asyncio.sleep(0.1)

    sender = asyncio.create_task(send_audio())
    try:
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), 40))
            sc = m.get("serverContent", {})
            for p in sc.get("modelTurn", {}).get("parts", []):
                if p.get("inlineData"):
                    chunk = base64.b64decode(p["inlineData"]["data"])
                    out_pcm += chunk
                    if tool_answered:
                        audio_after_tool = True
                    samples = array.array("h", chunk[:len(chunk) // 2 * 2])
                    loud = max(map(abs, samples), default=0) >= 800
                    if loud and first_audio is None:
                        first_audio = time.perf_counter()  # first audible audio, as the GPT-Live side measures
                    silent_s = 0.0 if loud else silent_s + len(chunk) / 48000
            if silent_s > 10:  # the reply goes on as silent audio, which is billed as output
                result["streamed_silence"] = True
                break
            if "inputTranscription" in sc:
                result["heard"] += sc["inputTranscription"].get("text", "")
            if "outputTranscription" in sc:
                result["said"] += sc["outputTranscription"].get("text", "")
            if "usageMetadata" in m:
                result["usage"] = m["usageMetadata"]
            if "toolCall" in m:
                t = time.perf_counter()
                responses = []
                for call in m["toolCall"].get("functionCalls", []):
                    result["calls"].append({"name": call["name"], "args": call.get("args"),
                                            "after_speech_ms": round((t - speech_end) * 1000) if speech_end else None})
                    responses.append({"id": call["id"], "name": call["name"],
                                      "response": {"result": case.get("receipt", "Done.")}})
                await ws.send(json.dumps({"toolResponse": {"functionResponses": responses}}))
                tool_answered = True
                result["spoke_before_receipt"] = bool(out_pcm)
                tool_wait += time.perf_counter() - t
            if "goAway" in m or "error" in m:
                result["provider_notice"] = str(m)[:300]
            done = sc.get("turnComplete") or sc.get("interactionStatus") == "IDLE"
            if done and (audio_after_tool if result["calls"] else out_pcm):
                break
    except asyncio.TimeoutError:
        result["timeout"] = True  # no reply at all: treated as staying quiet
    finally:
        sender.cancel()
        await ws.close()
    if first_audio and speech_end:
        result["first_audio_ms"] = round((first_audio - speech_end) * 1000)
    result["audio_s"] = round(len(out_pcm) / 48000, 1)
    result["delegated"] = bool(result["calls"])
    result["cost_usd"] = cost(result["usage"])
    if out_pcm:
        write_wav(out_dir / f"{case['id']}.wav", bytes(out_pcm), 24000)
    return result


def cost(usage):
    total = 0.0
    for item in usage.get("promptTokensDetails", []):
        total += item.get("tokenCount", 0) * PRICE["in"].get(item.get("modality"), 3.0) / 1e6
    for item in usage.get("responseTokensDetails", []):
        total += item.get("tokenCount", 0) * PRICE["out"].get(item.get("modality"), 12.0) / 1e6
    total += usage.get("thoughtsTokenCount", 0) * PRICE["out"]["TEXT"] / 1e6
    return round(total, 5)


GPT_LIVE_DELEGATION_NOTE = (  # what ClientDelegation.create_session adds to GPT-Live's instructions
    "\nDo not repeat a successful admission or reconfirm a saved notification request. Report failure "
    "or needed input; answer new questions and honor requested updates. Generate <|SpawnThinking|> "
    "for assigned work and other requests needing backend tools. For questions about a task's "
    "current state, check the backend before answering. A queued task has not necessarily started; "
    "an acknowledgment or admission is not evidence that work has begun.")


def export_gpt_live(path, cases, cache):
    """The same cases, inputs and GPT-Live session config as Jarvis uses, for scripts/gpt-live-pilot.mjs."""
    config = OpenAILiveAdapter._session_config({"activation_source": "wake_word"})
    config["delegation"] = {"type": "client"}
    config["instructions"] += GPT_LIVE_DELEGATION_NOTE
    Path(path).write_text(json.dumps({
        "base_url": settings.openai_live_base_url, "session": config,
        "cases": [{**c, "wav": str(cache / f"{c['id']}.wav")} for c in cases if not c.get("screen")],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print("exported", path)


async def main():
    sys.stdout.reconfigure(encoding="utf-8")
    key = api_key()
    wanted = set(arg("--cases", "").split(",")) - {""}
    cases = [c for c in CASES if not wanted or c["id"] in wanted]
    thinking = arg("--thinking", "MINIMAL")
    voice = arg("--voice", "Kore")
    out_dir = OUT_ROOT / arg("--out", time.strftime("%Y%m%d-%H%M%S"))
    cache = OUT_ROOT / "inputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    if "--export-gpt" in sys.argv:
        for case in cases:
            await synthesize(key, case, cache)
        return export_gpt_live(arg("--export-gpt"), cases, cache)
    results = []
    for case in cases:
        speech = await synthesize(key, case, cache)
        try:
            r = await run_case(key, case, speech, thinking, voice, out_dir)
        except Exception as exc:  # one failed case should not hide the others
            r = {"id": case["id"], "expect": case["expect"], "error": f"{type(exc).__name__}: {exc}"[:300]}
        results.append(r)
        ok = ("ERR " + r["error"]) if "error" in r else (
            f"{r.get('first_audio_ms', '-'):>5} ms  {'DELEG' if r['delegated'] else 'answr'}  "
            f"{'ok ' if r['delegated'] == (case['expect'] == 'delegate') else 'MISS'}  {r['said'][:110]!r}")
        print(f"{case['id']:<11} {ok}", flush=True)
    timed = [r["first_audio_ms"] for r in results if "first_audio_ms" in r]
    summary = {
        "model": MODEL, "thinking": thinking, "voice": voice, "cases": len(results),
        "first_audio_ms_median": statistics.median(timed) if timed else None,
        "first_audio_ms_max": max(timed) if timed else None,
        "delegation_matches": sum(1 for r in results if "error" not in r
                                  and r["delegated"] == (r["expect"] == "delegate")),
        "errors": sum(1 for r in results if "error" in r),
        "cost_usd": round(sum(r.get("cost_usd", 0) for r in results), 4),
    }
    (out_dir / "results.json").write_text(json.dumps({"summary": summary, "results": results}, ensure_ascii=False,
                                                     indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print("output:", out_dir)


if __name__ == "__main__":
    asyncio.run(main())
