"""Record one short sample of every Gemini Live voice, so Settings can play them before you choose (plan 24).

Each voice says the same Jarvis line through the real Live model. The samples are Opus files in
frontend/public/voices/gemini/, listed with Google's style labels in manifest.json there. About 30 short Live
sessions; a few cents. Needs ffmpeg on PATH.

usage (from backend/): .venv/Scripts/python.exe ../scripts/gemini-voice-samples.py [--only Kore,Puck] [--manifest-only]
"""
import asyncio, base64, json, re, shutil, subprocess, sys
from pathlib import Path

sys.path.insert(0, ".")
from app.config import settings  # noqa: E402
from app.models.jarvis import GEMINI_VOICES  # noqa: E402
from app.services.jarvis import gemini_live  # noqa: E402
from app.services.jarvis.openai_live_adapter import provider_tls_context  # noqa: E402
from websockets.asyncio.client import connect  # noqa: E402

LINE = "Good evening. Your Hello World page is ready, and your next meeting starts at three."
OUT = Path(__file__).resolve().parents[1] / "frontend" / "public" / "voices" / "gemini"
FFMPEG = shutil.which("ffmpeg")


def words(text):
    return re.findall(r"[a-z]+", text.casefold())


async def say(voice):
    """One Live session; returns the 24 kHz PCM and what Gemini says it said."""
    config = {"model": settings.gemini_live_model, "voice": voice,
              "instructions": "You are a voice actor. Read the user's text aloud exactly as written, in a calm, "
                              "natural assistant's voice. Say nothing else."}
    setup = gemini_live.gemini_setup(config, None)
    setup["tools"] = []
    async with connect(gemini_live.GEMINI_URL, ssl=provider_tls_context(), max_size=None,
                       additional_headers={"x-goog-api-key": settings.ai_studio_key}) as ws:
        await ws.send(json.dumps({"setup": setup}))
        while "setupComplete" not in json.loads(await asyncio.wait_for(ws.recv(), 30)):
            pass
        await ws.send(json.dumps({"clientContent": {"turns": [{"role": "user", "parts": [{"text": LINE}]}],
                                                    "turnComplete": True}}))
        pcm, said = bytearray(), ""
        while True:
            content = json.loads(await asyncio.wait_for(ws.recv(), 60)).get("serverContent") or {}
            for part in (content.get("modelTurn") or {}).get("parts") or []:
                if data := (part.get("inlineData") or {}).get("data"):
                    pcm += base64.b64decode(data)
            said += (content.get("outputTranscription") or {}).get("text", "")
            if content.get("turnComplete"):
                return bytes(pcm), said.strip()


async def record(voice, gate):
    async with gate:
        for attempt in range(3):
            pcm, said = await say(voice)
            if words(said) == words(LINE) and len(pcm) > 24_000 * 2:
                break
            print(f"  {voice}: retry, it said {said!r}")
        else:
            raise RuntimeError(f"{voice} never read the line as written")
        target = OUT / f"{voice}.ogg"
        subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "pipe:0",
                        "-c:a", "libopus", "-b:a", "32k", str(target)], input=pcm, check=True)
        print(f"{voice}: {len(pcm) / 48000:.1f} s")


async def main():
    if not FFMPEG:
        raise SystemExit("ffmpeg is not on PATH")
    only = sys.argv[sys.argv.index("--only") + 1].split(",") if "--only" in sys.argv else list(GEMINI_VOICES)
    OUT.mkdir(parents=True, exist_ok=True)
    if "--manifest-only" not in sys.argv:
        gate = asyncio.Semaphore(5)
        await asyncio.gather(*(record(voice, gate) for voice in only))
    voices = [{"name": name, "style": style, "sample": f"/voices/gemini/{name}.ogg"}
              for name, style in GEMINI_VOICES.items() if (OUT / f"{name}.ogg").exists()]
    manifest = {"line": LINE, "model": settings.gemini_live_model, "voices": voices}
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    print(f"{len(manifest['voices'])} samples in {OUT}")


asyncio.run(main())
