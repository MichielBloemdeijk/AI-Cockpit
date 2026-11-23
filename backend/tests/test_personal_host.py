"""Host fencing, listener verification and the supervisor's deploys, without providers or real services."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
from app.jarvis_tasks import personal_host as host
from app.jarvis_tasks.releases import Releases


def test_stale_pid_is_stopped_without_touching_other_processes(tmp_path, monkeypatch):
    state = tmp_path / "personal-host.json"
    state.write_text(json.dumps({"pid": 123, "creation_stamp": 1234, "status": "Ready"}))
    monkeypatch.setattr(host, "STATE", state)
    monkeypatch.setattr(host, "process_has_exited", lambda pid, stamp: True)
    monkeypatch.setattr(host, "health", lambda: pytest.fail("must not probe a reused PID"))
    assert host.status() == {"status": "Stopped"}


def test_tailscale_funnel_or_other_proxy_fails_closed(monkeypatch):
    monkeypatch.setattr(host.settings, "jarvis_public_url", "https://fixture.tail.ts.net")
    monkeypatch.setattr(host.shutil, "which", lambda value: value)
    own = {"Self": {"DNSName": "fixture.tail.ts.net.", "Online": True}, "BackendState": "Running"}
    serve = {"TCP": {"443": {"HTTPS": True}}, "Web": {"fixture.tail.ts.net:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}}}
    monkeypatch.setattr(host.subprocess, "check_output", lambda args, **kwargs: json.dumps(serve if args[1] == "serve" else own))
    assert host.transport_check()["funnel"] is False
    serve["AllowFunnel"] = {"fixture.tail.ts.net:443": True}
    with pytest.raises(RuntimeError): host.transport_check()
    serve.pop("AllowFunnel")
    serve["Web"]["fixture.tail.ts.net:443"]["Handlers"]["/"]["Proxy"] = "http://0.0.0.0:3000"
    with pytest.raises(RuntimeError): host.transport_check()


def test_ready_requires_worker_frontend_and_transport(monkeypatch, tmp_path):
    state = tmp_path / "host.json"
    state.write_text(json.dumps({"pid": 123, "creation_stamp": 1234, "status": "Ready"}))
    monkeypatch.setattr(host, "STATE", state)
    monkeypatch.setattr(host, "process_has_exited", lambda pid, stamp: False)
    def fail(): raise RuntimeError("not ready")
    monkeypatch.setattr(host, "health", fail)
    assert host.status()["status"] == "Needs attention"


# --- the supervisor ----------------------------------------------------------


class FakeProcess:
    def __init__(self, pid):
        self.pid, self.returncode = pid, None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def kill(self):
        self.returncode = -9

    def crash(self):
        self.returncode = 1


class FakeReleases(Releases):
    """Real pointer and history files; builds, diffs and database copies are recorded instead."""

    def __init__(self, root: Path, *, migrates=False, parts=("backend", "frontend")):
        super().__init__(home=root)
        self.built, self.snapshots, self.restored, self.pruned = [], [], [], []
        self.migrates, self.parts, self.broken_builds = migrates, list(parts), set()
        self.failing_selftests, self.verified = set(), []

    def resolve(self, reference):
        return reference

    def build(self, commit):
        if commit in self.broken_builds:
            raise RuntimeError("npm ci failed")
        self.built.append(commit)
        return self.path(commit)

    def verify(self, commit):
        if commit in self.failing_selftests:
            raise RuntimeError("python -m failed; see release log")
        self.verified.append(commit)

    def changes(self, old, new):
        return {"parts": self.parts, "migrates": self.migrates}

    def snapshot(self, label):
        folder = self.root / "snapshots" / f"{label}-20261108T120000"
        folder.mkdir(parents=True)
        self.snapshots.append(label)
        return folder

    def restore(self, folder):
        self.restored.append(Path(folder).name)
        return ["ai_cockpit_jarvis.db"]

    def prune(self, in_use):
        self.pruned.append(in_use)
        return []


class Rig:
    """A supervisor with two fake services on a hand-driven clock."""

    def __init__(self, tmp_path, *, current="aaaa", previous=None, **releases):
        self.moment = 0.0
        self.releases = FakeReleases(tmp_path, **releases)
        self.releases.switch(current, previous=previous)
        self.launched: list[tuple[str, str]] = []
        self.healthy = lambda: True
        self.services = {name: host.Service(name, self._command(name), launch=self._launch(name))
                         for name in ("backend", "frontend")}
        self.saved: list[dict] = []
        self.requests = tmp_path / "requests"
        self.supervisor = host.Supervisor(self.releases, self.services, check=self._check, clock=lambda: self.moment,
                                          requests=self.requests, save=lambda state: self.saved.append(dict(state)))
        self.supervisor.start()

    def _command(self, name):
        return lambda commit: ([name, commit], Path("."))

    def _launch(self, name):
        def launch(argv, **kwargs):
            self.launched.append((name, argv[1]))
            return FakeProcess(len(self.launched))
        return launch

    def _check(self):
        if not self.healthy():
            raise RuntimeError("API is not answering")

    def request(self, action, commit=None, task=None):
        self.requests.mkdir(exist_ok=True)
        (self.requests / f"{action}.json").write_text(json.dumps({"id": action, "action": action, "commit": commit,
                                                                  "task": task}))

    def run(self, seconds, step=0.5):
        end = self.moment + seconds
        while self.moment < end:
            self.supervisor.tick()
            if self.supervisor.build is not None:
                self.supervisor.build.exception(timeout=5)  # the build finishes before the next tick
            self.moment += step

    def outcome(self, identifier):
        return next(entry for entry in host.read_history(self.supervisor.history) if entry["id"] == identifier)

    @property
    def status(self):
        return self.supervisor.state["status"]


def test_a_crashed_service_restarts_with_backoff_and_a_crash_loop_is_reported(tmp_path):
    rig = Rig(tmp_path)
    rig.run(1)
    assert rig.status == "Ready"
    rig.services["backend"].process.crash()
    rig.run(0.5)
    assert rig.services["backend"].process is None  # waiting out the first backoff (1 s)
    rig.run(1)
    assert rig.launched[-1] == ("backend", "aaaa")
    for _ in range(2):
        rig.services["backend"].process.crash()
        rig.run(5)
    assert rig.status == "Needs attention" and "keeps crashing" in rig.supervisor.state["message"]
    assert len([launch for launch in rig.launched if launch[0] == "backend"]) == 4
    assert [launch for launch in rig.launched if launch[0] == "frontend"] == [("frontend", "aaaa")]


def test_a_deploy_builds_switches_gates_and_keeps_the_new_release(tmp_path):
    rig = Rig(tmp_path)
    rig.run(1)
    rig.request("deploy", "bbbb")
    rig.run(host.GATE_SECONDS)
    assert rig.supervisor.deploy["phase"] == "watching" and rig.status == "Ready"
    rig.run(host.WATCH_SECONDS + 1)
    outcome = rig.outcome("deploy")
    assert outcome["outcome"] == "deployed" and outcome["commit"] == "bbbb" and outcome["from"] == "aaaa"
    assert rig.releases.built == ["bbbb"] and rig.releases.verified == ["bbbb"] and rig.releases.snapshots == ["bbbb"]
    assert rig.releases.current() | {"since": None} == {"commit": "bbbb", "previous": "aaaa", "since": None}
    assert {service.release for service in rig.services.values()} == {"bbbb"}
    assert rig.releases.pruned == [{"bbbb"}]


def test_a_frontend_change_restarts_only_the_frontend(tmp_path):
    rig = Rig(tmp_path, parts=("frontend",))
    rig.run(1)
    rig.request("deploy", "bbbb")
    rig.run(host.GATE_SECONDS + host.WATCH_SECONDS + 2)
    assert rig.outcome("deploy")["parts"] == ["frontend"]
    assert rig.services["backend"].release == "aaaa" and rig.services["frontend"].release == "bbbb"
    assert rig.releases.snapshots == []  # the backend never stopped
    assert rig.releases.pruned == [{"aaaa", "bbbb"}]  # the backend still runs from the old release


def test_a_release_failing_the_health_gate_is_rolled_back_with_its_snapshot(tmp_path):
    rig = Rig(tmp_path, previous="zzzz", migrates=True)
    rig.run(1)
    rig.healthy = lambda: rig.services["backend"].release == "aaaa"
    rig.request("deploy", "bbbb")
    rig.run(host.GATE_SECONDS + 10)
    outcome = rig.outcome("deploy")
    assert outcome["outcome"] == "rolled_back" and outcome["reason"].startswith("The health gate failed")
    assert outcome["restored"] == ["ai_cockpit_jarvis.db"] and rig.releases.restored == [Path(outcome["snapshot"]).name]
    assert rig.releases.current()["commit"] == "aaaa" and rig.releases.current()["previous"] == "zzzz"
    assert {service.release for service in rig.services.values()} == {"aaaa"} and rig.status == "Ready"


def test_a_release_that_crash_loops_after_the_switch_is_rolled_back_at_once(tmp_path):
    rig = Rig(tmp_path)
    rig.run(1)
    rig.healthy = lambda: rig.services["backend"].release == "aaaa"
    rig.request("deploy", "bbbb")
    rig.run(1)
    for _ in range(3):
        rig.services["backend"].process.crash()
        rig.run(4.5)
    outcome = rig.outcome("deploy")
    assert outcome["outcome"] == "rolled_back" and "crashed 3 times" in outcome["reason"]
    assert rig.releases.restored == []  # nothing migrated, so the data is left alone
    assert rig.moment < 30 and rig.services["backend"].release == "aaaa"


def test_a_failed_build_switches_nothing(tmp_path):
    rig = Rig(tmp_path)
    rig.run(1)
    rig.releases.broken_builds.add("bbbb")
    rig.request("deploy", "bbbb")
    rig.run(2)
    outcome = rig.outcome("deploy")
    assert outcome["outcome"] == "failed" and "npm ci failed" in outcome["reason"]
    assert rig.releases.current()["commit"] == "aaaa" and rig.launched == [("backend", "aaaa"), ("frontend", "aaaa")]


def test_a_release_failing_its_self_tests_switches_nothing_and_names_its_task(tmp_path):
    rig = Rig(tmp_path)
    rig.run(1)
    rig.releases.failing_selftests.add("bbbb")
    rig.request("deploy", "bbbb", task="task-1")
    rig.run(2)
    outcome = rig.outcome("deploy")
    assert outcome["outcome"] == "failed" and outcome["reason"].startswith("The self-tests failed")
    assert outcome["task"] == "task-1"  # wakes the task that asked for it
    assert rig.releases.current()["commit"] == "aaaa" and rig.launched == [("backend", "aaaa"), ("frontend", "aaaa")]


def test_the_owner_rolls_back_to_the_previous_release_over_a_migration(tmp_path):
    rig = Rig(tmp_path, migrates=True)
    rig.run(1)
    rig.request("deploy", "bbbb")
    rig.run(host.GATE_SECONDS + host.WATCH_SECONDS + 2)
    rig.request("rollback")
    rig.run(host.GATE_SECONDS + host.WATCH_SECONDS + 2)
    outcome = rig.outcome("rollback")
    assert outcome["outcome"] == "rolled_back" and outcome["commit"] == "aaaa"
    assert rig.releases.restored == ["bbbb-20261108T120000"]  # the copy taken before bbbb migrated
    assert rig.releases.current()["commit"] == "aaaa" and rig.releases.current()["previous"] is None
    rig.request("rollback")
    rig.run(1)
    assert rig.outcome("rollback")["outcome"] == "rolled_back"  # the first outcome; the second request failed
    assert host.read_history(rig.supervisor.history)[-1]["outcome"] == "failed"


def test_a_rollback_over_a_migration_without_a_snapshot_is_refused(tmp_path):
    rig = Rig(tmp_path, previous="zzzz", migrates=True)
    rig.run(1)
    rig.request("rollback")
    rig.run(2)
    outcome = rig.outcome("rollback")
    assert outcome["outcome"] == "failed" and "no snapshot" in outcome["reason"]
    assert rig.releases.current()["commit"] == "aaaa" and rig.launched == [("backend", "aaaa"), ("frontend", "aaaa")]


# --- releases on disk ----------------------------------------------------------


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def commit(root, path, text):
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", path)
    return git(root, "rev-parse", "HEAD")


def test_changes_name_the_parts_to_restart_and_a_migration(tmp_path):
    git(tmp_path, "init", "-q")
    base = commit(tmp_path, "docs/a.md", "a")
    docs = commit(tmp_path, "docs/a.md", "b")
    front = commit(tmp_path, "frontend/app/page.tsx", "x")
    migration = commit(tmp_path, "backend/alembic/versions/1.py", "x")
    releases = Releases(home=tmp_path)
    assert releases.changes(base, docs) == {"parts": [], "migrates": False}
    assert releases.changes(docs, front) == {"parts": ["frontend"], "migrates": False}
    assert releases.changes(base, migration) == {"parts": ["backend", "frontend"], "migrates": True}
    assert releases.changes(None, base)["parts"] == ["backend", "frontend"]


def test_a_snapshot_restores_the_databases_as_they_were(tmp_path, monkeypatch):
    database = tmp_path / "core.db"
    with sqlite3.connect(database) as connection:
        connection.execute("create table notes (text)")
        connection.execute("insert into notes values ('before')")
    releases = Releases(home=tmp_path)
    monkeypatch.setattr(releases, "databases", lambda: [database])
    folder = releases.snapshot("bbbb")
    with sqlite3.connect(database) as connection:
        connection.execute("insert into notes values ('after')")
    assert releases.restore(folder) == [str(database)]
    with sqlite3.connect(database) as connection:
        assert connection.execute("select text from notes").fetchall() == [("before",)]


def test_a_release_keeps_its_own_code_but_uses_the_home_checkouts_data_and_env(tmp_path):
    (tmp_path / ".env").write_text("TASK_AGENT_MODEL=home-model\n")
    script = ("import json; from app.config import settings; print(json.dumps({'db': str(settings.database_path), "
              "'alembic': str(settings.alembic_config_path), 'notes': str(settings.knowledge_notes_path), "
              "'model': settings.task_agent_model}))")
    environment = {key: value for key, value in os.environ.items() if key not in {"AI_COCKPIT_ENV_FILE", "DATABASE_URL"}}
    output = subprocess.check_output([sys.executable, "-c", script], text=True,
                                     env=environment | {"AI_COCKPIT_HOME": str(tmp_path)}, cwd=Path(__file__).parents[1])
    paths = json.loads(output)
    assert Path(paths["db"]).is_relative_to(tmp_path / "backend/data") and paths["model"] == "home-model"
    assert Path(paths["notes"]) == (tmp_path / "knowledge/notes").resolve()
    assert Path(paths["alembic"]) == Path(__file__).parents[1].resolve() / "alembic.ini"
