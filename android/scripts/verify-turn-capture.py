"""Plan 22: the hidden capture made at each spoken turn does not interrupt the app in use.

Run from backend with ``uv run python ../android/scripts/verify-turn-capture.py --report ../data/<fresh dir>``.
A swipe runs in the fixture app; halfway through, the phone makes the same
hidden capture a running call makes at a spoken turn. The swipe must arrive
whole (down, moves on both sides of the capture, up, no cancel), a tap during
a second capture must arrive, and both captures must hold pixels. No model,
injected bitmap or physical phone is used.
"""
from __future__ import annotations

import harness_support  # noqa: F401  (isolates started backends from the personal .env)

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time
from uuid import uuid4

import httpx

spec = importlib.util.spec_from_file_location("screen_workflow", Path(__file__).with_name("verify-screen-workflow.py"))
workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workflow)
ANDROID, PACKAGE, FIXTURE_PACKAGE = workflow.ANDROID, workflow.PACKAGE, workflow.FIXTURE_PACKAGE
adb, ensure_emulator, ADB = workflow.adb, workflow.ensure_emulator, workflow.ADB
start_service, stop_tree, unused_port, wait_for = workflow.start_service, workflow.stop_tree, workflow.unused_port, workflow.wait_for


def touches(log: str) -> list[str]:
    return [line.split("touch=", 1)[1].strip() for line in log.splitlines() if "touch=" in line]


def main() -> None:
    from app.jarvis_tasks.acceptance import ROOT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True, help="Fresh project-owned evidence directory")
    args = parser.parse_args()
    evidence = args.report.resolve()
    if evidence.exists() or not evidence.is_relative_to(ROOT / "data"):
        raise ValueError("Use a fresh project-owned report directory")
    evidence.mkdir(parents=True)
    server = emulator = None
    report: dict = {"checks": {}, "evidence_dir": str(evidence)}
    try:
        subprocess.run([str(ANDROID / "gradlew.bat"), ":app:assembleDebug", ":screen-fixture:assembleDebug"],
                       cwd=ANDROID, check=True, timeout=600)
        serial, emulator = ensure_emulator()
        adb(serial, "shell", "input", "keyevent", "224")
        adb(serial, "shell", "wm", "dismiss-keyguard")
        for module in ("app", "screen-fixture"):
            adb(serial, "install", "-r", str(ANDROID / module / "build/outputs/apk/debug" / f"{module}-debug.apk"))
        for permission in ("POST_NOTIFICATIONS", "ACCESS_LOCAL_NETWORK"):
            adb(serial, "shell", "pm", "grant", PACKAGE, f"android.permission.{permission}")
        adb(serial, "shell", "cmd", "role", "add-role-holder", "android.app.role.ASSISTANT", PACKAGE)
        wait_for("assistant", lambda: "mComponent=" + PACKAGE in adb(serial, "shell", "dumpsys", "voiceinteraction"),
                 seconds=45)
        for setting in ("assist_screenshot_enabled", "assist_structure_enabled"):
            adb(serial, "shell", "settings", "put", "secure", setting, "1")
        port = unused_port()
        env = {**os.environ, "DATABASE_URL": f"sqlite+aiosqlite:///{(evidence / 'fixture.db').as_posix()}",
               "AUTH_PASSWORD": "", "JARVIS_ACCESS_MODE": "personal", "SESSION_SECRET_KEY": uuid4().hex,
               "TASK_CONTEXT_BLOBS_DIR": str(evidence / "blobs"), "TASK_POOL_ENABLED": "false",
               "LOCAL_LLM_ENABLED": "false", "OPENAI_API_KEY": "", "CODEX_API_KEY": "", "OPENROUTER_API_KEY": ""}
        server = start_service(["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
                               env, evidence / "server.log")
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            wait_for("backend", lambda: client.get("/api/auth/status").status_code == 401)
            client.post("/api/auth/login", json={"password": ""}).raise_for_status()
            activation, root_capture = str(uuid4()), str(uuid4())
            adb(serial, "logcat", "-c")
            adb(serial, "shell", "am", "start", "-f", "0x10008000", "-n", f"{PACKAGE}/.assistant.CaptureFixtureActivity",
                "--ez", "probe_mode", "true", "--es", "server_url", f"http://10.0.2.2:{port}",
                "--es", "activation_id", activation, "--es", "capture_id", root_capture)

            def logs(tags="JarvisCaptureFixture:I"):
                return adb(serial, "logcat", "-d", "-s", tags, "*:S")

            wait_for("probe configured", lambda: f"probe_ready activation_id={activation}" in logs(), seconds=30)

            def command(name, capture_id, enabled=False):
                adb(serial, "shell", "am", "broadcast", "-n", f"{PACKAGE}/.assistant.CaptureProbeReceiver",
                    "--es", "command", name, "--es", "capture_id", capture_id, "--ez", "enabled", str(enabled).lower())
                wait_for(name, lambda: f"probe_command={name} capture_id={capture_id} complete" in logs(), seconds=20)

            def capture(capture_id):
                result = client.get(f"/api/jarvis/captures/{capture_id}")
                if result.status_code == 404:
                    return None
                body = result.json()
                return body if body["status"] in {"captured", "unavailable", "expired"} else None

            command("consent", root_capture, enabled=True)
            command("wake", root_capture)
            wait_for("wake capture", lambda: capture(root_capture), seconds=15)
            time.sleep(2)
            command("hide", root_capture)
            adb(serial, "shell", "am", "start", "-W", "-n", f"{FIXTURE_PACKAGE}/.MarkerActivity")
            time.sleep(1.5)

            # 1. A slow swipe with the capture made halfway through it.
            adb(serial, "logcat", "-c")
            swipe = subprocess.Popen([str(ADB), "-s", serial, "shell", "input", "swipe", "540", "1900", "540", "500", "3000"])
            time.sleep(1.0)
            swipe_capture = str(uuid4())
            started = time.monotonic()
            command("phone_capture", swipe_capture)
            swipe.wait(timeout=20)
            during_swipe = wait_for("capture during swipe", lambda: capture(swipe_capture), seconds=15)
            seen = touches(logs("JarvisScreenFixture:I"))
            report["swipe_capture"] = during_swipe
            report["swipe_touches"] = {kind: seen.count(kind) for kind in set(seen)}
            report["checks"]["capture_during_swipe_has_pixels"] = during_swipe["status"] == "captured"
            report["checks"]["swipe_arrives_whole"] = (
                seen[:1] == ["ACTION_DOWN"] and seen[-1:] == ["ACTION_UP"] and "ACTION_CANCEL" not in seen
                and seen.count("ACTION_MOVE") >= 10)
            report["capture_command_seconds"] = round(time.monotonic() - started, 2)

            # 2. A tap made while a capture is under way.
            adb(serial, "logcat", "-c")
            tap_capture = str(uuid4())
            adb(serial, "shell", "am", "broadcast", "-n", f"{PACKAGE}/.assistant.CaptureProbeReceiver",
                "--es", "command", "phone_capture", "--es", "capture_id", tap_capture)
            time.sleep(0.15)
            adb(serial, "shell", "input", "tap", "540", "1200")
            during_tap = wait_for("capture during tap", lambda: capture(tap_capture), seconds=15)
            seen = touches(logs("JarvisScreenFixture:I"))
            report["tap_capture"] = during_tap
            report["tap_touches"] = seen
            report["checks"]["capture_during_tap_has_pixels"] = during_tap["status"] == "captured"
            report["checks"]["tap_arrives"] = seen == ["ACTION_DOWN", "ACTION_UP"]
            report["checks"]["fixture_still_in_front"] = FIXTURE_PACKAGE in adb(
                serial, "shell", "dumpsys", "activity", "activities").split("mResumedActivity", 1)[-1][:300]
            (evidence / "android.log").write_text(adb(serial, "logcat", "-d"), encoding="utf-8")
        report["status"] = "passed" if all(report["checks"].values()) else "failed"
        print(json.dumps(report, indent=2), flush=True)
        assert report["status"] == "passed", report["checks"]
    except Exception as error:
        report["status"] = "failed"
        report["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        (evidence / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        stop_tree(server)
        stop_tree(emulator)


if __name__ == "__main__":
    main()
