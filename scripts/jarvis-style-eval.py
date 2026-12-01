"""Offline check of how Jarvis talks (tone.JARVIS_STYLE): the real router model, instructions and tools answer
everyday requests from scripts/jarvis-style-cases.json; tools get fake receipts, so nothing is started. Costs a
few cents of router calls per run (about 9k input tokens per case).

usage (from backend/): .venv/Scripts/python.exe ../scripts/jarvis-style-eval.py OUT_JSON
       [--extra FILE]   append the text of FILE to the instructions, to try a change before making it
       [--history FILE] start from a saved router history, as live typed turns do
       [--cases a,b] [--repeat N]
It prints every reply and a summary (median words, questions, option lists, offers, banned openings)."""
import asyncio, json, re, sys
from pathlib import Path

sys.path.insert(0, ".")
from app.services.jarvis.client_delegation import CLARIFICATION_POLICY, CLIENT_REPLY_PROTOCOL, FINISH_TOOL  # noqa: E402
from app.services.jarvis.model_service import create_response  # noqa: E402
from app.services.jarvis.openai_live_adapter import OpenAILiveAdapter  # noqa: E402
from app.services.jarvis.text_adapter import TEXT_POLICY  # noqa: E402
from app.services.jarvis.tone import BANNED_FILLER, BANNED_OPENINGS, STYLE_OVER_HISTORY  # noqa: E402

CASES = json.loads((Path(__file__).parent / "jarvis-style-cases.json").read_text(encoding="utf-8"))
HISTORY = (json.loads(Path(sys.argv[sys.argv.index("--history") + 1]).read_text(encoding="utf-8"))
           if "--history" in sys.argv else [])  # e.g. data/jarvis-live/client-backend-history.json

FAKE = {
    "dispatch_task": {"accepted": True, "task_id": "t-1", "status": "queued", "notification_intent": "discretionary"},
    "start_workflow": {"accepted": True, "task_id": "t-2", "status": "queued"},
    "create_reminder": {"created": True, "reminder_id": "r-1", "due_at": "2026-12-01T18:00:00+01:00"},
    "create_page": {"created": True, "opened": True, "title": "Page"},
    "build_app": None,  # depends on ask_first
    "update_brief": {"started": True, "state": "started"},
    "list_tasks": {"tasks": []},
    "get_attention_checklist": {"items": []},
    "list_apps": {"apps": [{"slug": "food-tracker", "title": "Food tracker"}, {"slug": "notes", "title": "Notes"},
                           {"slug": "recipes", "title": "Recipes"}]},
    "end_voice_session": {"ended": True},
}


def fake(name, args):
    if name == "build_app":
        if args.get("ask_first"):
            return {"started": False, "briefing": True, "state": "briefed", "task_id": "t-3",
                    "next": "Ask only what is missing, in one short question without a list of options. When their "
                            "answers settle it, start it with update_brief and the final brief; no separate go is needed.",
                    "internal_fields_are_not_user_facing": True}
        return {"started": True, "state": "started", "task_id": "t-3", "status": "queued",
                "next": "Confirm in a few words that it is being built; don't repeat the request back.",
                "internal_fields_are_not_user_facing": True}
    return FAKE.get(name, {"ok": True})


def metrics(text):
    low = " ".join(text.casefold().split())
    words = re.findall(r"\b[\w']+\b", low)
    m = {"words": len(words), "questions": text.count("?"), "exclaim": "!" in text}
    m["opening"] = any(low.startswith(o + " ") or low.startswith(o + ",") or low == o for o in BANNED_OPENINGS)
    m["filler"] = [p for p in BANNED_FILLER if p in low]
    m["offer"] = bool(re.search(r"\b(would you like|want me to|shall i|should i|if you('d| would) like|i can also|"
                                r"happy to|let me know|feel free)\b", low))
    m["options"] = bool(re.search(r"\b\w+, \w+(,)? (or|and) \w+", low)) and "?" in text
    m["lists"] = bool(re.search(r"(^|\n)\s*([-*•]|\d+\.)\s", text))
    return m


async def run_case(instructions, tools, case):
    inputs = [message for item in HISTORY for message in item["messages"]]
    if HISTORY:
        inputs.append({"role": "developer", "content": (
            "Previous backend exchanges are private operation history. Already accepted outcomes are handled; "
            "do not admit them again. " + STYLE_OVER_HISTORY
            + "Handle only the typed request immediately following this marker.")})
    inputs += [{"role": "user", "content": turn} if i % 2 == 0 else {"role": "assistant", "content": turn}
               for i, turn in enumerate(case.get("before", []))]
    inputs.append({"role": "user", "content": case["say"]})
    previous, called = None, []
    for _ in range(5):
        payload = {"model": CONFIG["model"], "instructions": instructions + CLIENT_REPLY_PROTOCOL,
                   "tools": [*tools, FINISH_TOOL], "tool_choice": "required", "parallel_tool_calls": False,
                   "reasoning": CONFIG["reasoning"], "input": inputs, "store": True,
                   "service_tier": CONFIG.get("service_tier", "priority")}
        if previous:
            payload["previous_response_id"] = previous
        data = await create_response(payload, purpose="style_eval", timeout=90)
        previous = data["id"]
        calls = [o for o in data.get("output") or [] if o.get("type") == "function_call"]
        finish = [c for c in calls if c["name"] == "finish_delegation"]
        if finish:
            reply = json.loads(finish[0]["arguments"])
            return {"text": reply["text"], "kind": reply["kind"], "tools": called, "usage": data.get("usage")}
        inputs = []
        for c in calls:
            args = json.loads(c.get("arguments") or "{}")
            called.append({"name": c["name"], "args": args})
            inputs.append({"type": "function_call_output", "call_id": c["call_id"],
                           "output": json.dumps(fake(c["name"], args))})
    return {"text": "", "kind": "none", "tools": called}


async def main():
    out = Path(sys.argv[1])
    variant = "extra" if "--extra" in sys.argv else "current"
    only = sys.argv[sys.argv.index("--cases") + 1].split(",") if "--cases" in sys.argv else None
    repeat = int(sys.argv[sys.argv.index("--repeat") + 1]) if "--repeat" in sys.argv else 1
    instructions = CONFIG["instructions"] + CLARIFICATION_POLICY + TEXT_POLICY
    if "--extra" in sys.argv:
        instructions += Path(sys.argv[sys.argv.index("--extra") + 1]).read_text(encoding="utf-8")
    cases = [c for c in CASES if not only or c["id"] in only]
    sem = asyncio.Semaphore(6)

    async def one(case, n):
        async with sem:
            try:
                r = await run_case(instructions, CONFIG["tools"], case)
            except Exception as e:  # noqa: BLE001
                r = {"text": f"ERROR {e}", "kind": "error", "tools": []}
            return {"id": case["id"], "say": case["say"], "n": n, **r, "m": metrics(r["text"])}

    results = await asyncio.gather(*(one(c, n) for c in cases for n in range(repeat)))
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    tokens = sum((r.get("usage") or {}).get("input_tokens", 0) for r in results)
    for r in results:
        tools = ",".join(t["name"] for t in r["tools"])
        print(f"[{r['id']}] {r['say']}\n   -> ({r['kind']}{'; ' + tools if tools else ''}) {r['text']}")
    flags = {k: sum(1 for r in results if r["m"][k]) for k in ("exclaim", "opening", "filler", "offer", "options", "lists")}
    words = sorted(r["m"]["words"] for r in results)
    print(f"\n{variant}: n={len(results)} median words={words[len(words) // 2]} max={words[-1]} "
          f"questions={sum(r['m']['questions'] for r in results)} flags={flags} input_tokens={tokens}")


CONFIG = OpenAILiveAdapter._router_configuration({})
asyncio.run(main())
