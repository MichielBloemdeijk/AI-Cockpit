"""Smoke check for a phone-app change: the debug APK installs and starts on the emulator without crashing.

Run with ``python android/scripts/verify-app-starts.py --apk <app-debug.apk>`` (any Python with the
backend's packages). It uses the API37 test AVD of the other verify scripts, starts it when none runs and
stops it again afterwards. Used by Jarvis's core_android step (docs/jarvis-tasks/20-camera-and-photos-for-apps.md).
"""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import sys
import time

spec = importlib.util.spec_from_file_location("screen", Path(__file__).with_name("verify-screen-workflow.py"))
screen = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(Path(__file__).parent))
spec.loader.exec_module(screen)

LAUNCHER = f"{screen.PACKAGE}/.MainActivity"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apk", required=True, type=Path)
    apk = parser.parse_args().apk
    serial, emulator = screen.ensure_emulator()
    try:
        screen.adb(serial, "install", "-r", str(apk))
        screen.adb(serial, "logcat", "-c")
        screen.adb(serial, "shell", "am", "start", "-W", "-n", LAUNCHER)
        time.sleep(15)
        running = screen.adb(serial, "shell", "pidof", screen.PACKAGE).strip()
        crashes = [line for line in screen.adb(serial, "logcat", "-d", "-b", "crash").splitlines()
                   if screen.PACKAGE in line or "FATAL EXCEPTION" in line]
        if not running or crashes:
            raise SystemExit("The app did not stay up on the emulator:\n" + "\n".join(crashes[-20:] or ["no process"]))
        print(f"The app starts and stays up on {serial} (pid {running}).")
    finally:
        if emulator is not None:
            screen.adb(serial, "emu", "kill", timeout=30)


if __name__ == "__main__":
    main()
