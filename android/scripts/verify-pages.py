"""Unattended API37 acceptance for visual pages.

Run with ``cd backend && uv run python ../android/scripts/verify-pages.py``.
Installs the debug APK as the default assistant, pairs it with a disposable
backend behind the real Next frontend and puts Android Settings in front. The real
create_page tool, with a scripted model, must open a page over Settings. A
change_page and an undo must then show on that open page within seconds, in the
same activity, with no second launch. A text page with a visual block must open and
take a change the same way. The Live session row stands in for a connected call: no
models or paid calls.
"""
from __future__ import annotations

import harness_support  # noqa: F401  (isolates started backends from the personal .env)

import argparse
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.parse import urlencode
from uuid import uuid4

import httpx


def load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


results = load("results", "verify-result-platform.py")
screen = results.screen
SETTINGS = "com.android.settings/"
WEBVIEW = f"{screen.PACKAGE}/.web.JarvisWebViewActivity"
FIRST, CHANGED = "PAGE-FIRST-VERSION", "PAGE-CHANGED-VERSION"
TEXT, TEXT_CHANGED, BLOCK = "PAGE-TEXT-VERSION", "PAGE-TEXT-CHANGED", "PAGE-VISUAL-BLOCK"
TEXT_BODY = f"## {TEXT}\n\n| Item | Price |\n|---|---:|\n| Tea | 3 |\n\n```page-html\n<svg width=\"200\" height=\"40\" role=\"img\" aria-label=\"{BLOCK}\"><text x=\"4\" y=\"24\" fill=\"#e8eaf0\">{BLOCK}</text></svg>\n```\n"
HTML = ('<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>Acceptance</title></head><body><h1>{FIRST}</h1></body></html>")


def in_process(coroutine_factory):
    async def run():
        from app import app_platform
        from app.db.session import close_engine
        try:
            return await coroutine_factory()
        finally:
            await close_engine()
            await app_platform.close_apps_engine()
    return asyncio.run(run())


def main() -> None:
    from app.config import settings
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep-emulator", action="store_true")
    args = parser.parse_args()
    evidence = Path(tempfile.mkdtemp(prefix="jarvis-pages-"))
    print(f"Evidence: {evidence}")
    report: dict = {"status": "failed", "models_called": 0, "checks": {}}
    backend = frontend = emulator = serial = None
    try:
        subprocess.run([str(screen.ANDROID / "gradlew.bat"), ":app:assembleDebug", "--console=plain"],
            cwd=screen.ANDROID, check=True, timeout=900)
        port, web_port = screen.unused_port(), screen.unused_port()
        db_path = evidence / "fixture.db"
        settings.database_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        env = {**os.environ, "DATABASE_URL": settings.database_url,
            "AUTH_PASSWORD": "", "JARVIS_ACCESS_MODE": "personal", "SESSION_COOKIE_SECURE": "false",
            # The phone's WebView writes come from the frontend's address.
            "JARVIS_PUBLIC_URL": f"http://10.0.2.2:{web_port}",
            "SESSION_SECRET_KEY": uuid4().hex, "OPENAI_API_KEY": "", "CODEX_API_KEY": "", "OPENROUTER_API_KEY": "",
            "LOCAL_LLM_ENABLED": "false", "WEB_PUSH_ENABLED": "false",
            "TASK_POOL_ENABLED": "false", "TASK_ORCHESTRATION_ENABLED": "false",
            "TASK_ORCHESTRATION_LIVE_ENABLED": "false",
            **{key: str(evidence / key.lower()) for key in ("TASK_WORKSPACES_DIR", "TASK_CONTEXT_BLOBS_DIR",
                "CONVERSATION_WORKSPACES_DIR", "CODEX_PROFILES_DIR", "KNOWLEDGE_NOTES_DIR",
                "TASK_ORCHESTRATION_CONTEXT_DIR", "ANDROID_RELEASES_DIR")},
            "KNOWLEDGE_PREFERENCES_FILE": str(evidence / "preferences.yaml")}
        backend = screen.start_service(["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
            env, evidence / "server.log")
        client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15)
        screen.wait_for("backend", lambda: client.get("/api/health").status_code == 200)
        client.post("/api/auth/login", json={"password": ""}).raise_for_status()
        frontend = screen.start_frontend(web_port, f"http://127.0.0.1:{port}", evidence, production=True)
        screen.wait_for("frontend", lambda: httpx.get(f"http://127.0.0.1:{web_port}/login", timeout=60).status_code == 200,
            seconds=240)

        serial, emulator = screen.ensure_emulator()
        screen.wait_for("emulator host route", lambda: "src" in screen.adb(serial, "shell", "ip", "route", "get", "10.0.2.2"), seconds=60)
        # Earlier self-update runs leave a release-signed build the debug APK cannot replace.
        if screen.PACKAGE in screen.adb(serial, "shell", "pm", "list", "packages", screen.PACKAGE):
            screen.adb(serial, "uninstall", screen.PACKAGE)
        screen.adb(serial, "install", str(screen.ANDROID / "app/build/outputs/apk/debug/app-debug.apk"))
        screen.adb(serial, "shell", "pm", "clear", screen.PACKAGE)
        for permission in ("RECORD_AUDIO", "POST_NOTIFICATIONS", "ACCESS_LOCAL_NETWORK"):
            screen.adb(serial, "shell", "pm", "grant", screen.PACKAGE, f"android.permission.{permission}")
        screen.adb(serial, "shell", "cmd", "role", "add-role-holder", "android.app.role.ASSISTANT", screen.PACKAGE)
        screen.adb(serial, "shell", "input", "keyevent", "224"); screen.adb(serial, "shell", "wm", "dismiss-keyguard")

        code = client.post("/api/jarvis/devices/pairing-code").json()["code"]
        link = "jarvis://pair?" + urlencode({"server": f"http://10.0.2.2:{web_port}", "code": code})
        screen.adb(serial, "shell", "am", "start", "-W", "-a", "android.intent.action.VIEW", "-d", "'" + link + "'", "-p", screen.PACKAGE)
        def linked():
            texts = {node.get("text", "") for node in results.nodes(serial, evidence, "paired")}
            if "Default digital assistant app" in texts:
                screen.adb(serial, "shell", "input", "keyevent", "4")
                return False
            return "This phone is linked" in texts and f"http://10.0.2.2:{web_port}" in texts
        screen.wait_for("paired", linked, seconds=60)
        device_id = next(item["id"] for item in client.get("/api/jarvis/devices").json() if not item.get("revoked_at"))

        async def prepare():
            from app.db.session import session_scope
            from app.db.tables import Conversation, LiveSession
            async with session_scope() as session:
                conversation = Conversation(title="Pages acceptance")
                session.add(conversation); await session.flush()
                live = LiveSession(conversation_id=conversation.id, provider_adapter="fake", lifecycle_state="ready",
                    controller_id=device_id, activation_id=str(uuid4()))
                session.add(live); await session.flush()
                return live.id, live.generation
        session_id, generation = in_process(prepare)

        def tool(name: str, call_id: str, reply: dict | None, **arguments) -> dict:
            async def scripted(instructions, content, schema_name, schema):
                return reply
            async def call():
                from app.services.jarvis.brain import restricted_brain_gateway
                from app.services.pages import generator
                generator._respond = scripted
                result = await restricted_brain_gateway.execute(tool_name=name, arguments=arguments, call_id=call_id,
                    conversation_id="pages", origin_turn_id=None, session_id=session_id, generation=generation)
                return result.output
            return in_process(call)

        def resumed() -> str:
            return results.resumed_activity(results.foreground(serial)) or ""

        screen.adb(serial, "shell", "am", "start", "-W", "-a", "android.settings.SETTINGS")
        screen.wait_for("Settings in front", lambda: SETTINGS in resumed(), seconds=20)
        output = tool("create_page", "acceptance-create", {"title": "Acceptance", "summary": "A page.", "html": HTML},
                      brief="Show a page")
        assert output.get("delivered_as") == "screen", output
        screen.wait_for("Jarvis switched to the page", lambda: WEBVIEW in resumed(), seconds=20)
        screen.wait_for("the page showing", lambda: results.visible(serial, evidence, FIRST, "first"), seconds=60)
        activity = resumed()
        report["checks"]["created"] = {"tool_output": output, "resumed": activity}

        started = time.monotonic()
        output = tool("change_page", "acceptance-change", {"title": "Acceptance", "summary": "A page.",
            "edits": [{"find": FIRST, "replace": CHANGED}]}, instruction="Change the heading")
        screen.wait_for("the change on the open page", lambda: results.visible(serial, evidence, CHANGED, "changed"), seconds=20)
        report["checks"]["changed"] = {"tool_output": output, "seconds": round(time.monotonic() - started, 1), "resumed": resumed()}
        assert resumed() == activity, (activity, resumed())

        output = tool("undo_page_change", "acceptance-undo", None)
        screen.wait_for("the undo on the open page", lambda: results.visible(serial, evidence, FIRST, "undone"), seconds=20)
        report["checks"]["undone"] = {"tool_output": output, "resumed": resumed()}
        assert resumed() == activity, (activity, resumed())

        client.put("/api/app-platform/data/pages/page/acceptance-text",
                   json={"value": {"title": "Text acceptance", "body": TEXT_BODY}}).raise_for_status()
        output = tool("show_page", "acceptance-text", None, page_reference="acceptance-text")
        screen.wait_for("the text page showing", lambda: results.visible(serial, evidence, TEXT, "text"), seconds=30)
        screen.wait_for("its visual block", lambda: results.visible(serial, evidence, BLOCK, "block"), seconds=10)
        started = time.monotonic()
        tool("change_page", "acceptance-text-change", {"title": "", "summary": "",
            "edits": [{"find": f"## {TEXT}", "replace": f"## {TEXT_CHANGED}", "all": False, "section": False}]},
            instruction="Change the heading", page_reference="acceptance-text")
        screen.wait_for("the change on the text page", lambda: results.visible(serial, evidence, TEXT_CHANGED, "text-changed"), seconds=20)
        report["checks"]["text_changed"] = {"seconds": round(time.monotonic() - started, 1), "resumed": resumed()}

        def back_to_settings() -> bool:  # each page Jarvis opened is one Back
            if SETTINGS in resumed():
                return True
            screen.adb(serial, "shell", "input", "keyevent", "4")
            return False
        screen.wait_for("Back returns to Settings", back_to_settings, seconds=20)
        report["status"] = "passed"
    finally:
        (evidence / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(json.dumps(report, indent=2, default=str))
        screen.stop_tree(frontend)
        screen.stop_tree(backend)
        if not args.keep_emulator:
            screen.stop_tree(emulator)


if __name__ == "__main__":
    main()
