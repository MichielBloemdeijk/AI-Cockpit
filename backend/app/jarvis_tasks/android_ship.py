"""Check or publish a phone-app change (docs/jarvis-tasks/20-camera-and-photos-for-apps.md, workstream E).

check: the Android unit tests, a debug build, and the emulator smoke start (android/scripts/verify-app-starts.py).
publish: the same check on the checkout, then android/scripts/publish-update.py, which builds the signed
release APK and puts it on the phones' update channel; phones install it themselves.
CoreChange.android runs these for the core_android tool; each raises with the log's path when a step fails.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

STEP_TIMEOUT = 900  # each step; the whole step stays under the harnesses' 30-minute tool limit


def _run(argv: list[str], cwd: Path, log: Path, env: dict[str, str] | None = None) -> None:
    with log.open("a", encoding="utf-8") as output:
        output.write(f"\n$ {' '.join(argv)}  ({cwd})\n")
        output.flush()
        result = subprocess.run(argv, cwd=cwd, stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                env=env, timeout=STEP_TIMEOUT)
    if result.returncode:
        step = Path(argv[1] if argv[0] == sys.executable else argv[0]).name
        raise RuntimeError(f"{step} failed (exit {result.returncode}); see {log}")


def check(root: Path, log: Path) -> None:
    android = root / "android"
    gradle = android / ("gradlew.bat" if os.name == "nt" else "gradlew")
    _run([str(gradle), "--console=plain", ":app:testDebugUnitTest", ":app:assembleDebug"], android, log)
    _run([sys.executable, str(android / "scripts" / "verify-app-starts.py"),
          "--apk", str(android / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk")], android, log)


def publish(root: Path, log: Path) -> None:
    check(root, log)
    # The publish script imports the backend (its settings and the update channel) from this checkout.
    env = {**os.environ, "PYTHONPATH": str(root / "backend")}
    _run([sys.executable, str(root / "android" / "scripts" / "publish-update.py")], root / "backend", log, env)


def tail(log: Path, lines: int = 15) -> str:
    try:
        return "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
    except OSError:
        return ""
