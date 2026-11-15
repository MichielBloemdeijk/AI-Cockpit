"""A worker's test instance: an unreleased version of Jarvis, run on a copy of the data.

docs/jarvis-tasks/17-self-debugging.md, workstream C. An unreleased version is
debugged here, never on the owner's Jarvis. The backend runs from the task's
`./core` checkout on a free local port, with its own home in
`<workspace>/instance`: a `VACUUM INTO` copy of the core and apps databases,
the installed app packages, and its own logs. It reads the home `.env`, so app
secrets and OAuth tokens (DPAPI, same Windows user) work against the owner's
real accounts, as the running Jarvis does.

Fenced (`JARVIS_INSTANCE=test` and the settings below): no task pool, no
orchestration, no schedules or app events, no reminders, no bookkeeping model,
no Web Push, and functions with an external effect refuse. Nothing it does is
visible in the owner's Jarvis.

The process lives in a job object owned by the task's MCP server, so it ends
with the worker's run at the latest; `stop` ends it sooner.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import time
from typing import Any
import urllib.error
import urllib.request

from app.config import HOME_ROOT, settings
from app.services.debug_reads import DebugHome

INSTANCE_DIR = "instance"
START_SECONDS = 180
_jobs: dict[str, tuple[subprocess.Popen, int | None]] = {}  # task id -> (process, job handle)

FENCE = {
    "JARVIS_INSTANCE": "test",
    "TASK_POOL_ENABLED": "false",
    "TASK_ORCHESTRATION_ENABLED": "false",
    "TASK_ORCHESTRATION_LIVE_ENABLED": "false",
    "APP_RUNTIME_ENABLED": "false",
    "APP_AUTO_REPAIR": "false",
    "APP_BUILTIN_INSTALL": "false",
    "HEALER_ENABLED": "false",
    "WEB_PUSH_ENABLED": "false",
    "OPENAI_LIVE_KEEP_WARM_SECONDS": "0",
    "LOCAL_LLM_ENABLED": "false",
}


class TestInstance:
    def __init__(self, workspace: Path, task_id: str):
        self.workspace, self.task_id = workspace, task_id
        self.root = workspace / INSTANCE_DIR
        self.state_file = self.root / "instance.json"

    def debug_home(self) -> DebugHome:
        if not (self.root / "backend/data").exists():
            raise ValueError("This task has no test instance; call core_instance with action start")
        return DebugHome.at(self.root)

    # --- state ------------------------------------------------------------------------

    def _state(self) -> dict[str, Any]:
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save(self, state: dict[str, Any]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")

    @property
    def base_url(self) -> str | None:
        state = self._state()
        return f"http://127.0.0.1:{state['port']}" if state.get("port") else None

    def running(self) -> bool:
        process = _jobs.get(self.task_id, (None, None))[0]
        return process is not None and process.poll() is None

    def status(self) -> dict[str, Any]:
        state = self._state()
        return {"running": self.running(), "url": self.base_url if self.running() else None,
                "commit": state.get("commit"), "started": state.get("started"),
                "logs": str(self.root / ".cockpit/jarvis/logs"), "data_copied": state.get("copied")}

    # --- start and stop -----------------------------------------------------------------

    def start(self, *, fresh_data: bool = False) -> dict[str, Any]:
        core = self.workspace / "core"
        python = core / "backend/.venv/Scripts/python.exe"
        if not python.exists():
            raise ValueError("Call core_checkout first: the test instance runs ./core")
        if self.running():
            return {**self.status(), "started_now": False}
        if fresh_data or not (self.root / "backend/data/ai_cockpit_jarvis.db").exists():
            self._copy_data()
        logs = self.root / ".cockpit/jarvis/logs"
        logs.mkdir(parents=True, exist_ok=True)
        stop_file = self.root / "backend.stop"
        stop_file.unlink(missing_ok=True)
        port = _free_port()
        environment = {key: value for key, value in os.environ.items()
                       if key not in {"VIRTUAL_ENV", "AI_COCKPIT_HOME", "AI_COCKPIT_ENV_FILE"}}
        environment.update(FENCE, AI_COCKPIT_HOME=str(self.root), AI_COCKPIT_ENV_FILE=str(HOME_ROOT / ".env"),
                           PYTHONIOENCODING="utf-8")
        with (logs / "personal-backend.log").open("a", encoding="utf-8") as output:
            process = subprocess.Popen([str(python), "-m", "app.jarvis_tasks.personal_backend", str(stop_file), str(port)],
                                       cwd=core / "backend", env=environment, stdout=output, stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL)
        from app.services.windows_job import contain_child_process
        _jobs[self.task_id] = (process, contain_child_process(process.pid, memory_bytes=None))
        commit = subprocess.run(["git", "-C", str(core), "rev-parse", "HEAD"], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL).stdout.strip()
        self._save({**self._state(), "port": port, "pid": process.pid, "commit": commit,
                    "started": time.strftime("%Y-%m-%dT%H:%M:%S")})
        deadline = time.monotonic() + START_SECONDS
        while time.monotonic() < deadline:
            if process.poll() is not None:
                tail = (logs / "personal-backend.log").read_text(encoding="utf-8", errors="replace").splitlines()[-30:]
                raise RuntimeError(f"The test instance exited at start (exit {process.returncode}): " + "\n".join(tail))
            try:
                request("GET", f"http://127.0.0.1:{port}/api/debug/instance", timeout=3)
                return {**self.status(), "started_now": True}
            except (OSError, urllib.error.URLError):
                time.sleep(1)
        self.stop()
        raise RuntimeError(f"The test instance did not answer within {START_SECONDS} s; see {logs}")

    def stop(self) -> dict[str, Any]:
        process, job = _jobs.pop(self.task_id, (None, None))
        if process is not None and process.poll() is None:
            (self.root / "backend.stop").touch()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        if job is not None:
            from app.services.windows_job import close_job
            close_job(job)
        return self.status()

    def _copy_data(self) -> None:
        """A consistent copy of the running Jarvis's data; the original is only read."""
        target = self.root / "backend/data"
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        for source, name in ((settings.database_path, "ai_cockpit_jarvis.db"),
                             (Path(settings.resolved_apps_database_url.split("///", 1)[1]), "apps.db")):
            if source is not None and Path(source).exists():
                with sqlite3.connect(f"file:{Path(source).as_posix()}?mode=ro", uri=True) as connection:
                    connection.execute("VACUUM INTO ?", (str(target / name),))
        for folder in (settings.apps_path, settings.app_files_path):
            if folder.exists():
                shutil.copytree(folder, target / folder.name, dirs_exist_ok=True)
        self._save({**self._state(), "copied": time.strftime("%Y-%m-%dT%H:%M:%S")})


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def request(method: str, url: str, body: dict[str, Any] | None = None, *, timeout: float = 60) -> dict[str, Any]:
    """An owner-session request to a Jarvis backend (the running one or a test instance)."""
    from app.services.auth import create_session_token

    data = None if body is None else json.dumps(body).encode("utf-8")
    call = urllib.request.Request(url, data=data, method=method, headers={
        "Cookie": "cockpit_session=" + create_session_token(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(call, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:1500]
        raise RuntimeError(f"{method} {url} answered {error.code}: {detail}") from error


RUNNING_URL = "http://127.0.0.1:8000"
