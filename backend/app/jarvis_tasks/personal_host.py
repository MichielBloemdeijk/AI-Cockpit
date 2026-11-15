"""The Jarvis supervisor: one Windows host runs the current release's services, restarts them, and deploys.

It runs the backend (API and task pool) and the frontend from a release (see
`releases.py`), restarts a crashed service with backoff, and owns deploys and
rollbacks so a restart never kills the process carrying it out. Deploy and
rollback requests arrive as files in `.cockpit/jarvis/requests/`; outcomes go to
`.cockpit/releases/history.jsonl`. No credentials in state or logs.
"""
from __future__ import annotations
from concurrent.futures import Future, ThreadPoolExecutor
import json
import msvcrt
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from typing import Callable
import urllib.request
from uuid import uuid4

from app.config import HOME_ROOT, settings
from app.jarvis_tasks.releases import Releases, now
from app.services.auth import create_session_token
from app.services.incidents import append_host_incident
from app.services.windows_job import (
    close_job, contain_child_process, contain_current_process_tree, process_creation_stamp, process_has_exited)

ROOT = HOME_ROOT
STATE = ROOT / ".cockpit/jarvis/personal-host.json"
STOP = STATE.with_suffix(".stop")
REQUESTS = STATE.parent / "requests"
GATE_SECONDS = 150      # a deployed release must pass the health gate within this
WATCH_SECONDS = 180     # and then not crash-loop for this long
CRASH_WINDOW = 120
CRASH_LOOP = 3          # crashes of one service within CRASH_WINDOW
GRACEFUL_SECONDS = 25   # running tasks reach a checkpoint before the backend is killed


def write_state(value):
    temporary = STATE.with_suffix(".new")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(STATE)


def transport_check(config=settings):
    """The existing Serve listener must be tailnet HTTPS, not Funnel/public."""
    from urllib.parse import urlparse
    url = urlparse(config.jarvis_public_url)
    if url.scheme != "https" or not url.hostname or not url.hostname.endswith(".ts.net") or url.path not in {"", "/"} or url.port not in {None, 443}:
        raise RuntimeError("Set JARVIS_PUBLIC_URL to this host's existing Tailscale HTTPS address.")
    tailscale = shutil.which("tailscale")
    if not tailscale:
        raise RuntimeError("Tailscale is not installed or available.")
    serve = json.loads(subprocess.check_output([tailscale, "serve", "status", "--json"], text=True, timeout=15))
    own = json.loads(subprocess.check_output([tailscale, "status", "--json"], text=True, timeout=15))
    actual = own.get("Self", {}).get("DNSName", "").rstrip(".")
    if actual != url.hostname or own.get("BackendState") != "Running" or not own.get("Self", {}).get("Online"):
        raise RuntimeError("Connect Tailscale on this host and use its HTTPS name.")
    handler = serve.get("Web", {}).get(f"{url.hostname}:443", {}).get("Handlers", {}).get("/", {})
    if handler.get("Proxy") != "http://127.0.0.1:3000" or not serve.get("TCP", {}).get("443", {}).get("HTTPS") or any(serve.get("AllowFunnel", {}).values()):
        raise RuntimeError("Expected private Tailscale Serve HTTPS -> 127.0.0.1:3000 with Funnel off. Existing networking was not changed.")
    return {"public_url": config.jarvis_public_url.rstrip("/"), "tailscale_https": True, "funnel": False, "frontend_bind": "127.0.0.1:3000", "backend_bind": "127.0.0.1:8000"}


def health():
    request = urllib.request.Request("http://127.0.0.1:8000/api/jarvis/state",
        headers={"Cookie": "cockpit_session=" + create_session_token()})
    with urllib.request.urlopen(request, timeout=3) as response:
        value = json.load(response)
    # The GPT-Live session setup a call would send, built without contacting OpenAI.
    setup = urllib.request.Request("http://127.0.0.1:8000/api/jarvis/live/setup-check", headers=request.headers)
    with urllib.request.urlopen(setup, timeout=5) as response:
        json.load(response)
    with urllib.request.urlopen("http://127.0.0.1:3000/link-phone", timeout=3) as response:
        if response.status != 200:
            raise RuntimeError("Frontend is not ready")
    if value.get("worker_health", {}).get("status") != "online":
        raise RuntimeError("Worker is not online")


def listener_check(owner_pid=None):
    owner_pid = os.getpid() if owner_pid is None else owner_pid
    script = "Get-NetTCPConnection -State Listen -LocalPort 3000,8000 | Select-Object LocalAddress,LocalPort,OwningProcess | ConvertTo-Json -Compress"
    rows = json.loads(subprocess.check_output(["powershell", "-NoProfile", "-Command", script], text=True, timeout=15))
    if isinstance(rows, dict): rows = [rows]
    if {row["LocalPort"] for row in rows} != {3000, 8000} or any(row["LocalAddress"] != "127.0.0.1" for row in rows):
        raise RuntimeError("Service listener boundary is not loopback-only.")
    parents = json.loads(subprocess.check_output(["powershell", "-NoProfile", "-Command",
        "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId | ConvertTo-Json -Compress"], text=True, timeout=15))
    parents = {row["ProcessId"]: row["ParentProcessId"] for row in parents}
    for row in rows:
        ancestor, visited = row["OwningProcess"], set()
        while ancestor != owner_pid and ancestor not in visited:
            visited.add(ancestor)
            ancestor = parents.get(ancestor, 0)
        if ancestor != owner_pid:
            raise RuntimeError("Listener is not owned by this Jarvis host.")
    return {"observed_loopback_only": True, "owned_listeners": True}


def read_state() -> dict:
    """The supervisor's own record, without probing anything."""
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def status():
    try:
        value = json.loads(STATE.read_text(encoding="utf-8"))
        if process_has_exited(value["pid"], value["creation_stamp"]) is not False:
            return {"status": "Stopped"}
        if value.get("status") == "Ready":
            try:
                health()
                transport_check()
            except Exception:
                value["status"] = "Needs attention"
                value["message"] = "Check Tailscale and the service logs; a process alone does not prove readiness."
        return value
    except (OSError, ValueError, KeyError):
        return {"status": "Stopped"}


def stop():
    value = status()
    if value["status"] == "Stopped":
        print("Stopped")
        return
    STOP.touch()
    for _ in range(250):
        if process_has_exited(value["pid"], value["creation_stamp"]) is True:
            print("Stopped; task writers and descendants terminated. History and pairing retained.")
            return
        time.sleep(.2)
    raise RuntimeError("Shutdown is not confirmed. Do not start a second host; inspect logs.")


class Service:
    """One supervised process tree, run from a release, in its own job so a restart takes all of it."""

    def __init__(self, name: str, command: Callable[[str], tuple[list[str], Path]], *, stop_file: Path | None = None,
                 environment: dict[str, str] | None = None, logs: Path | None = None,
                 launch: Callable[..., subprocess.Popen] = subprocess.Popen,
                 contain: Callable[[int], int | None] = lambda pid: None):
        self.name, self.command, self.stop_file = name, command, stop_file
        self.environment, self.logs, self.launch, self.contain = environment, logs, launch, contain
        self.process: subprocess.Popen | None = None
        self.job: int | None = None
        self.release: str | None = None
        self.crashes: list[float] = []
        self.restart_at: float | None = None
        self.started_monotonic: float | None = None

    def start(self, release: str) -> None:
        argv, cwd = self.command(release)
        if self.stop_file is not None:
            self.stop_file.unlink(missing_ok=True)
        output = (self.logs / f"personal-{self.name}.log").open("a", encoding="utf-8") if self.logs else subprocess.DEVNULL
        try:
            self.process = self.launch(argv, cwd=cwd, env=self.environment, stdout=output, stderr=subprocess.STDOUT)
        finally:
            if output is not subprocess.DEVNULL:
                output.close()
        self.job = self.contain(self.process.pid)
        self.release, self.restart_at = release, None
        self.started_monotonic = time.monotonic()

    def log_tail(self, lines: int = 20) -> list[str]:
        try:
            return (self.logs / f"personal-{self.name}.log").read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
        except (OSError, TypeError):
            return []

    def exited(self) -> bool:
        return self.process is not None and self.process.poll() is not None

    def stop(self, *, graceful: bool = True) -> None:
        if self.process is None:
            return
        if graceful and self.stop_file is not None and self.process.poll() is None:
            self.stop_file.touch()
            try:
                self.process.wait(timeout=GRACEFUL_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=10)
        close_job(self.job)  # anything the service left behind (workers, CLIs) goes with it
        self.process, self.job, self.restart_at = None, None, None


class Supervisor:
    """Keeps services up and moves them between releases: build, switch, gate, watch, or roll back."""

    def __init__(self, releases: Releases, services: dict[str, Service], *, check: Callable[[], None] = health,
                 clock: Callable[[], float] = time.monotonic, requests: Path = REQUESTS,
                 save: Callable[[dict], None] = write_state, state: dict | None = None,
                 own_release: str | None = None, incident: Callable[..., None] | None = None):
        self.releases, self.services, self.check, self.clock = releases, services, check, clock
        # Supervisor incidents go to a file the backend imports (services/incidents.py); off in tests.
        self.incident = incident or (lambda *args, **kwargs: None)
        self.requests, self.save = requests, save
        self.state = state if state is not None else {}
        self.own_release = own_release
        self.history = releases.root / "history.jsonl"
        self.deploy: dict | None = None
        self.build: Future | None = None
        self.builder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="release-build")
        self.next_check = 0.0

    # --- steady state --------------------------------------------------------

    def start(self) -> None:
        current = self.releases.current()
        if current is None:
            raise RuntimeError("No release yet. Run scripts/jarvis.ps1 Deploy first.")
        for service in self.services.values():
            service.start(current["commit"])
        self._publish("Starting", release=current["commit"])

    def tick(self) -> None:
        self._supervise()
        if self.deploy is None or self.deploy["phase"] == "building":
            self._monitor()
        if self.deploy is not None:
            self._advance()
        else:
            self._take_request()

    def shutdown(self) -> None:
        for service in self.services.values():
            service.stop()
        self.builder.shutdown(wait=False, cancel_futures=True)

    def _supervise(self) -> None:
        moment = self.clock()
        for service in self.services.values():
            if service.exited():
                code = service.process.returncode
                ran = time.monotonic() - service.started_monotonic if service.started_monotonic else None
                service.stop(graceful=False)
                service.crashes = [at for at in service.crashes if moment - at < CRASH_WINDOW] + [moment]
                looping = len(service.crashes) >= CRASH_LOOP
                tail = service.log_tail()
                if ran is not None and ran < 30:
                    self.incident("service_start_failed", service.name,
                                  f"The {service.name} exited {round(ran, 1)} s after starting (exit {code})"
                                  + ("" if tail else " without any output"), key=f"{service.name}:{code}",
                                  severity="high", evidence={"exit": code, "release": service.release,
                                                             "seconds": round(ran, 1), "log_tail": tail})
                if looping:
                    self.incident("service_crash_loop", service.name,
                                  f"The {service.name} crashed {len(service.crashes)} times within {CRASH_WINDOW} s "
                                  f"(exit {code})", key=f"{service.name}:{service.release}", severity="critical",
                                  evidence={"exit": code, "release": service.release, "log_tail": tail})
                if self.deploy is not None and self.deploy["phase"] in {"gating", "watching"} and looping:
                    self._fail(f"The {service.name} crashed {len(service.crashes)} times (exit {code}) after the switch")
                    return
                service.restart_at = moment + min(60, 2 ** (len(service.crashes) - 1))
                if looping:
                    self._publish("Needs attention", message=f"The {service.name} keeps crashing (exit {code}); restarting with backoff.")
            if service.process is None and service.restart_at is not None and moment >= service.restart_at:
                service.start(service.release)

    def _monitor(self) -> None:
        if self.clock() < self.next_check:
            return
        try:
            self.check()
        except Exception as error:  # noqa: BLE001 - reported in the state, retried next tick
            if self.state.get("status") == "Ready":
                self._publish("Needs attention", message=f"Health check failed: {error}")
            self.next_check = self.clock() + 2
            return
        if self.state.get("status") != "Ready":
            self._publish("Ready", message=None)
        self.next_check = self.clock() + 15

    # --- deploys and rollbacks -------------------------------------------------

    def _take_request(self) -> None:
        pending = sorted(self.requests.glob("*.json"), key=lambda path: path.stat().st_mtime) if self.requests.exists() else []
        if not pending:
            return
        path = pending[0]
        try:
            request = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            path.unlink(missing_ok=True)
            return
        path.unlink(missing_ok=True)
        current = self.releases.current()
        try:
            if request.get("action") == "rollback":
                if not current or not current.get("previous"):
                    raise RuntimeError("There is no previous release to roll back to.")
                target = current["previous"]
            elif request.get("action") == "deploy":
                target = self.releases.resolve(str(request.get("commit") or "HEAD"))
            else:
                raise RuntimeError("Unknown request")
        except Exception as error:  # noqa: BLE001 - recorded for the requester
            self._record(request, "failed", reason=str(error))
            return
        if current and current["commit"] == target:
            self._record(request, "unchanged", commit=target, reason="That release is already running.")
            return
        self.deploy = {"id": request.get("id"), "action": request["action"], "commit": target,
                       "task": request.get("task"),
                       "from": current["commit"] if current else None,
                       "from_previous": current.get("previous") if current else None,
                       "phase": "building", "started": now()}
        self.build = self.builder.submit(self._prepare, target, request["action"] == "deploy")
        self._publish(self.state.get("status", "Ready"))

    def _advance(self) -> None:
        deploy = self.deploy
        if deploy["phase"] == "building":
            if not self.build.done():
                return
            try:
                self.build.result()
            except Exception as error:  # noqa: BLE001 - nothing switched yet
                self._finish("failed", reason=str(error))
                return
            self._switch()
        elif deploy["phase"] == "gating":
            try:
                self.check()
            except Exception as error:  # noqa: BLE001 - retried until the gate closes
                deploy["last_error"] = str(error)
                if self.clock() > deploy["deadline"]:
                    self._fail(f"The health gate failed: {error}")
                return
            deploy["phase"], deploy["watch_until"] = "watching", self.clock() + WATCH_SECONDS
            self._publish("Ready", message=None)
        elif deploy["phase"] == "watching" and self.clock() > deploy["watch_until"]:
            in_use = {service.release for service in self.services.values()} | {self.own_release}
            self.releases.prune({release for release in in_use if release})
            self._finish("deployed" if deploy["action"] == "deploy" else "rolled_back")
        elif deploy["phase"] == "restoring":
            try:
                self.check()
            except Exception as error:  # noqa: BLE001
                if self.clock() > deploy["deadline"]:
                    self._finish("rolled_back", reason=deploy["reason"], healthy=False,
                                 status="Needs attention", message=f"Rolled back, but the previous release is not healthy either: {error}")
                return
            self._finish("rolled_back", reason=deploy["reason"], status="Ready")

    def _prepare(self, commit: str, verify: bool) -> None:
        """Build the release; a new deploy must also pass the self-tests before anything switches."""
        try:
            self.releases.build(commit)
        except Exception as error:
            raise RuntimeError(f"The build failed: {error}") from error
        if verify:
            try:
                self.releases.verify(commit)
            except Exception as error:
                raise RuntimeError(f"The self-tests failed: {error}") from error

    def _switch(self) -> None:
        deploy = self.deploy
        changes = self.releases.changes(deploy["from"], deploy["commit"])
        parts = [part for part in changes["parts"] if part in self.services]
        deploy.update(parts=parts, migrates=changes["migrates"])
        if deploy["action"] == "rollback" and changes["migrates"]:
            # Going back over a migration needs the copy taken before the current release migrated.
            snapshot = self._latest_snapshot(deploy["from"])
            if snapshot is None:
                self._finish("failed", reason="This rollback crosses a schema change and no snapshot is kept for it.")
                return
            deploy["restore"] = str(snapshot)
        for part in parts:
            self.services[part].stop()
        if "backend" in parts:
            if deploy.get("restore"):
                deploy["restored"] = self.releases.restore(Path(deploy["restore"]))
            else:
                deploy["snapshot"] = str(self.releases.snapshot(deploy["commit"][:12]))
        previous = deploy["from"] if deploy["action"] == "deploy" else self._previous_of(deploy["commit"])
        self.releases.switch(deploy["commit"], previous=previous)
        for part in parts:
            self.services[part].crashes = []
            self.services[part].start(deploy["commit"])
        deploy["phase"], deploy["deadline"] = "gating", self.clock() + GATE_SECONDS
        self._publish("Starting" if parts else self.state.get("status", "Ready"))

    def _fail(self, reason: str) -> None:
        """A deployed release failed its gate or crash-looped: put the previous one back."""
        deploy = self.deploy
        if deploy["from"] is None or deploy["action"] == "rollback":
            self._finish("failed", reason=reason, status="Needs attention", message=reason)
            return
        for part in deploy["parts"]:
            self.services[part].stop(graceful=False)
        if deploy.get("migrates") and deploy.get("snapshot"):
            deploy["restored"] = self.releases.restore(Path(deploy["snapshot"]))
        self.releases.switch(deploy["from"], previous=deploy["from_previous"])
        for part in deploy["parts"]:
            self.services[part].crashes = []
            self.services[part].start(deploy["from"])
        deploy.update(phase="restoring", reason=reason, deadline=self.clock() + GATE_SECONDS)
        self._publish("Starting", message=f"Rolling back: {reason}")

    def _finish(self, outcome: str, *, reason: str | None = None, healthy: bool = True,
                status: str | None = None, message: str | None = None) -> None:
        deploy, self.deploy, self.build = self.deploy, None, None
        self._record(deploy, outcome, commit=deploy["commit"], reason=reason, **{
            key: deploy[key] for key in ("from", "parts", "migrates", "snapshot", "restored") if deploy.get(key) is not None})
        self.next_check = 0.0
        self._publish(status or self.state.get("status", "Ready"), message=message)

    def _record(self, request: dict, outcome: str, **details) -> None:
        entry = {"id": request.get("id"), "action": request.get("action"), "outcome": outcome, "at": now(),
                 **{key: value for key, value in {"task": request.get("task"), **details}.items() if value is not None}}
        self.history.parent.mkdir(parents=True, exist_ok=True)
        with self.history.open("a", encoding="utf-8") as output:
            output.write(json.dumps(entry) + "\n")

    def _latest_snapshot(self, commit: str) -> Path | None:
        folder = self.releases.root / "snapshots"
        found = sorted(folder.glob(f"{commit[:12]}-*")) if folder.exists() else []
        return found[-1] if found else None

    def _previous_of(self, commit: str) -> str | None:
        """After a rollback, the release that preceded the one now running, from the deploy history."""
        for entry in reversed(read_history(self.history)):
            if entry.get("outcome") == "deployed" and entry.get("commit") == commit:
                return entry.get("from")
        return None

    def _publish(self, status: str, **fields) -> None:
        self.state.update(status=status, **fields)
        current = self.releases.current()
        self.state["release"] = current["commit"] if current else None
        self.state["deploy"] = {key: self.deploy[key] for key in ("id", "action", "commit", "phase", "parts")
                                if key in self.deploy} if self.deploy else None
        self.state = {key: value for key, value in self.state.items() if value is not None}
        self.save(self.state)


def read_history(path: Path) -> list[dict]:
    try:
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return []


def own_release() -> str | None:
    """The release this supervisor's own code comes from, which pruning must keep."""
    try:
        return json.loads((Path(__file__).resolve().parents[3] / "release.json").read_text(encoding="utf-8"))["commit"]
    except (OSError, ValueError, KeyError):
        return None


def services(releases: Releases, logs: Path) -> dict[str, Service]:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node.js is not on PATH.")
    environment = {key: value for key, value in os.environ.items() if key not in {"VIRTUAL_ENV", "AI_COCKPIT_HOME"}}
    environment["AI_COCKPIT_HOME"] = str(ROOT)
    environment["PYTHONIOENCODING"] = "utf-8"  # logs stay readable UTF-8, not the console code page
    contain = lambda pid: contain_child_process(pid, memory_bytes=None)  # noqa: E731
    return {
        "backend": Service("backend", lambda commit: (
            [str(releases.python(commit)), "-m", "app.jarvis_tasks.personal_backend", str(STATE.parent / "backend.stop")],
            releases.path(commit) / "backend"), stop_file=STATE.parent / "backend.stop", environment=environment, logs=logs,
            contain=contain),
        "frontend": Service("frontend", lambda commit: (
            [node, str(releases.path(commit) / "frontend/node_modules/next/dist/bin/next"), "start",
             "--hostname", "127.0.0.1", "--port", "3000"], releases.path(commit) / "frontend"),
            environment=environment, logs=logs, contain=contain),
    }


def serve():
    STATE.parent.mkdir(parents=True, exist_ok=True)
    # Logged, because at logon nobody watches: a failure before the first state write would be silent.
    print(f"{now()} serve starting (pid {os.getpid()})", flush=True)
    with STATE.with_suffix(".lock").open("a+b") as lease:
        lease.seek(0); lease.write(b"0"); lease.flush(); lease.seek(0)
        try:
            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("Jarvis already has a host. Use Status or Stop.") from None
        contain_current_process_tree()
        transport = transport_check()
        if len(settings.session_secret_key) < 32 or settings.session_secret_key == "dev-secret-change-me":
            raise RuntimeError("Set a persistent private SESSION_SECRET_KEY before linking a phone.")
        if not settings.task_pool_enabled:
            raise RuntimeError("Personal host requires TASK_POOL_ENABLED=true.")
        for port in (8000, 3000):
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind(("127.0.0.1", port))
        STOP.unlink(missing_ok=True)
        logs = STATE.parent / "logs"
        logs.mkdir(exist_ok=True)
        releases = Releases()
        state = {"status": "Starting", "pid": os.getpid(), "creation_stamp": process_creation_stamp(os.getpid()),
                 "access_mode": settings.jarvis_access_mode, "password_configured": bool(settings.auth_password.get_secret_value()),
                 "command_mode": settings.task_command_mode, "transport": transport, "supervisor_release": own_release()}
        supervisor = Supervisor(releases, services(releases, logs), state=state, own_release=own_release(),
                                incident=append_host_incident)
        started = time.monotonic()
        try:
            supervisor.start()
            while not STOP.exists():
                supervisor.tick()
                if supervisor.state.get("status") == "Ready" and "owned_listeners" not in transport:
                    transport.update(listener_check())
                    write_state(supervisor.state)
                if "owned_listeners" not in transport and time.monotonic() - started > 120:
                    raise RuntimeError("Services are not ready; inspect personal service logs.")
                time.sleep(.5)
        except Exception as error:
            write_state(supervisor.state | {"status": "Needs attention", "message": str(error)})
            append_host_incident("host_start_failed" if "owned_listeners" not in transport else "host_stopped",
                                 "personal_host", f"The Jarvis host stopped: {error}", key=str(error)[:200],
                                 severity="critical", evidence={"error": str(error)})
            error.incident_recorded = True
            raise
        finally:
            supervisor.shutdown()
            write_state(supervisor.state | {"status": "Stopped"})


def submit(action: str, commit: str | None = None, *, task: str | None = None, identifier: str | None = None) -> str:
    """Leave a deploy or rollback request for the supervisor; its outcome appears in the history under the id."""
    REQUESTS.mkdir(parents=True, exist_ok=True)
    identifier = identifier or uuid4().hex
    temporary = REQUESTS / f"{identifier}.new"
    temporary.write_text(json.dumps({"id": identifier, "action": action, "commit": commit, "task": task, "at": now()}),
                         encoding="utf-8")
    temporary.replace(REQUESTS / f"{identifier}.json")
    return identifier


def request(action: str, commit: str | None = None) -> dict:
    """Hand a deploy or rollback to the running supervisor and wait for its outcome."""
    releases = Releases()
    if status()["status"] == "Stopped":
        if action != "deploy":
            raise RuntimeError("Jarvis is not running; start it first.")
        # Nothing runs yet: build and select the release; Start brings it up and gates it.
        target = releases.resolve(commit or "HEAD")
        print(f"Building {target[:12]} (Jarvis is stopped)...", flush=True)
        releases.build(target)
        releases.verify(target)
        current = releases.current() or {}
        previous = current.get("commit") if current.get("commit") != target else current.get("previous")
        releases.switch(target, previous=previous)
        return {"outcome": "selected", "commit": target}
    identifier = submit(action, commit)
    history, shown = releases.root / "history.jsonl", None
    deadline = time.monotonic() + 3600
    while time.monotonic() < deadline:
        outcome = next((entry for entry in read_history(history) if entry.get("id") == identifier), None)
        if outcome is not None:
            return outcome
        deploy = read_state().get("deploy") or {}
        if deploy.get("id") == identifier and deploy.get("phase") != shown:
            shown = deploy["phase"]
            print(f"{shown} {deploy['commit'][:12]}" + (f" ({', '.join(deploy['parts']) or 'no restart'})" if deploy.get("parts") is not None else ""), flush=True)
        time.sleep(1)
    raise RuntimeError("No outcome within an hour; check Status and the logs.")


def releases_report() -> dict:
    releases = Releases()
    return {"current": releases.current(), "releases": releases.listing(),
            "recent": read_history(releases.root / "history.jsonl")[-5:]}


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    try:
        if action == "serve": serve()
        elif action == "stop": stop()
        elif action == "status": print(json.dumps(status(), indent=2))
        elif action == "check": print(json.dumps(transport_check(), indent=2))
        elif action == "deploy":
            outcome = request("deploy", sys.argv[2] if len(sys.argv) > 2 else None)
            print(json.dumps(outcome, indent=2))
            if outcome["outcome"] not in {"deployed", "selected", "unchanged"}: sys.exit(2)
        elif action == "rollback":
            outcome = request("rollback")
            print(json.dumps(outcome, indent=2))
            if outcome["outcome"] != "rolled_back": sys.exit(2)
        elif action == "releases": print(json.dumps(releases_report(), indent=2))
        else: raise RuntimeError("Use serve, stop, status, check, deploy, rollback or releases")
    except Exception as error:
        print(str(error), file=sys.stderr)
        if action == "serve" and not getattr(error, "incident_recorded", False):
            # A start that fails before the supervisor runs (Tailscale, ports, settings) is otherwise silent.
            append_host_incident("host_start_failed", "personal_host", f"The Jarvis host did not start: {error}",
                                 key=str(error)[:200], severity="critical", evidence={"error": str(error)})
        sys.exit(1)
