"""Read-only debugging tools for workers (docs/jarvis-tasks/17-self-debugging.md, workstream B).

A worker that debugs a problem needs what Claude Code used on the motivating
case: the logs, Jarvis's live events, other tasks, app function runs, the
release history and the open findings, all for one time window. These read a
Jarvis home (the running one, or a task's test instance) through read-only
SQLite connections and plain file reads, so they never change anything and
work while the backend is down.

Every call is paged (at most `PAGE` rows or lines, with a cursor for more) and
redacted: bearer tokens, API keys and values of secret-looking keys become
`[redacted]`. App secrets and OAuth tokens never reach events or logs anyway;
this is a second line.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Iterator

from sqlalchemy.engine import make_url

PAGE = 200
VALUE_LIMIT = 2_000
LOG_SOURCES = {
    "backend": "personal-backend.log",
    "frontend": "personal-frontend.log",
    "host": "personal-host.err.log",
    "host_out": "personal-host.out.log",
    "run": "jarvis-run.log",
    "worker": "worker.err.log",
}
_LOG_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:[,.](\d{1,6}))?")
_SECRET_KEY = re.compile(r"(token|secret|password|passwd|api[_-]?key|authorization|cookie|refresh|client_secret)",
                         re.IGNORECASE)
_SECRET_VALUE = [
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bya29\.[0-9A-Za-z._-]{20,}"),
    re.compile(r"\b1//[0-9A-Za-z._-]{20,}"),
    re.compile(r"(?i)(cockpit_session=)[^;\s\"']+"),
    re.compile(r"(?i)([?&](?:code|access_token|refresh_token|key)=)[^&\s\"']+"),
]


# --- the home being read ----------------------------------------------------------------------------


@dataclass(frozen=True)
class DebugHome:
    """A Jarvis home: its logs, release history and databases."""

    root: Path
    database: Path
    apps_database: Path

    @property
    def logs(self) -> Path:
        return self.root / ".cockpit/jarvis/logs"

    @property
    def releases(self) -> Path:
        return self.root / ".cockpit/releases"

    @classmethod
    def running(cls) -> "DebugHome":
        from app.config import settings
        return cls(settings.home_root, Path(settings.database_path),
                   Path(make_url(settings.resolved_apps_database_url).database))

    @classmethod
    def at(cls, root: Path) -> "DebugHome":
        """A test instance's home, laid out like the real one (see services/test_instance.py)."""
        return cls(root, root / "backend/data/ai_cockpit_jarvis.db", root / "backend/data/apps.db")


def _connect(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise ValueError(f"No database at {path}")
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


# --- time windows -----------------------------------------------------------------------------------


def parse_time(value: str | None, *, now: datetime | None = None) -> datetime | None:
    """ISO (local when it has no zone) or relative like -30m, -2h, -1d; returns aware UTC."""
    if value in (None, ""):
        return None
    now = now or datetime.now(timezone.utc)
    text = str(value).strip()
    relative = re.fullmatch(r"-?(\d+(?:\.\d+)?)\s*([smhd])", text)
    if relative:
        amount, unit = float(relative.group(1)), relative.group(2)
        return now - timedelta(**{{"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[unit]: amount})
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Not a time: {value!r}; use ISO like 2026-11-15T14:30 or relative like -30m") from exc
    if moment.tzinfo is None:
        moment = moment.astimezone()  # the owner's local time, as the logs are written
    return moment.astimezone(timezone.utc)


def _window(arguments: dict[str, Any], default_since: str = "-1h") -> tuple[datetime | None, datetime | None]:
    since = parse_time(arguments.get("since") or default_since)
    until = parse_time(arguments.get("until"))
    return since, until


def _stamp(moment: datetime | None) -> dict[str, str] | None:
    if moment is None:
        return None
    moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    return {"utc": moment.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "local": moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")}


def _db_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)  # SQLite stores UTC


def _db_bound(moment: datetime | None) -> str | None:
    """SQLite text timestamps compare as strings; match their 'YYYY-MM-DD HH:MM:SS' form."""
    return None if moment is None else moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# --- redaction and bounds ---------------------------------------------------------------------------


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: ("[redacted]" if _SECRET_KEY.search(str(key)) and isinstance(item, (str, int)) and item
                      else redact(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        for pattern in _SECRET_VALUE:
            value = pattern.sub(lambda match: (match.group(1) if match.groups() else "") + "[redacted]", value)
        return value
    return value


def _cut(value: Any, limit: int = VALUE_LIMIT) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + f"… [{len(value) - limit} more characters]"
    if isinstance(value, dict):
        return {key: _cut(item, limit) for key, item in value.items()}
    if isinstance(value, list):
        return [_cut(item, limit) for item in value[:50]] + ([f"… [{len(value) - 50} more items]"]
                                                             if len(value) > 50 else [])
    return value


def _json(value: Any) -> Any:
    if isinstance(value, (bytes, str)):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _limit(arguments: dict[str, Any], default: int = 50) -> int:
    value = arguments.get("limit", default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("limit must be a positive integer")
    return min(value, PAGE)


def _page(items: list[Any], limit: int, cursor_of, hint: str) -> dict[str, Any]:
    more = len(items) > limit
    items = items[:limit]
    view: dict[str, Any] = {"items": items, "count": len(items), "more": more}
    if more and items:
        view["cursor"] = cursor_of(items[-1])
        view["hint"] = hint
    return view


# --- logs ---------------------------------------------------------------------------------------------


def _log_files(home: DebugHome, sources: list[str] | None) -> list[tuple[str, Path]]:
    files = []
    names = sources or [*LOG_SOURCES, "release"]
    for name in names:
        if name == "release":
            files += [(f"release:{path.stem.removeprefix('release-')}", path)
                      for path in sorted(home.logs.glob("release-*.log"))]
        elif name in LOG_SOURCES:
            files.append((name, home.logs / LOG_SOURCES[name]))
        elif name.startswith("release:"):
            files.append((name, home.logs / f"release-{name.removeprefix('release:')}.log"))
        else:
            raise ValueError(f"Unknown log source {name!r}; use {', '.join([*LOG_SOURCES, 'release'])}")
    return [(name, path) for name, path in files if path.is_file()]


def _entries(path: Path) -> Iterator[tuple[int, datetime | None, list[str]]]:
    """Log entries: a timestamped line plus the lines without one after it (tracebacks, access lines)."""
    current: tuple[int, datetime | None, list[str]] | None = None
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for number, line in enumerate(source, 1):
            line = line.rstrip("\n")
            match = _LOG_TIME.match(line)
            if match:
                if current is not None:
                    yield current
                moment = datetime.fromisoformat(f"{match.group(1)}T{match.group(2)}").astimezone()
                current = (number, moment.astimezone(timezone.utc), [line])
            elif current is None:
                current = (number, None, [line])
            else:
                current[2].append(line)
        if current is not None:
            yield current


def logs(home: DebugHome, arguments: dict[str, Any]) -> dict[str, Any]:
    since, until = _window(arguments)
    query = arguments.get("query") or ""
    try:
        pattern = re.compile(query, re.IGNORECASE) if arguments.get("regex") else None
    except re.error as exc:
        raise ValueError(f"Bad regex: {exc}") from exc
    needle = query.casefold()
    context = min(max(int(arguments.get("context_lines") or 0), 0), 20)
    limit = _limit(arguments, 100)
    after = arguments.get("cursor")  # "source:line"
    sources = arguments.get("sources")
    if sources is not None and (not isinstance(sources, list) or not all(isinstance(item, str) for item in sources)):
        raise ValueError("sources must be a list of names")
    matches: list[dict[str, Any]] = []
    for name, path in _log_files(home, sources):
        skip_to = 0
        if after and str(after).rsplit(":", 1)[0] == name:
            skip_to = int(str(after).rsplit(":", 1)[1])
        previous: list[tuple[int, datetime | None, list[str]]] = []
        for number, moment, lines in _entries(path):
            text = "\n".join(lines)
            inside = (moment is None or ((since is None or moment >= since) and (until is None or moment <= until)))
            hit = inside and number > skip_to and (
                not query or (pattern.search(text) if pattern else needle in text.casefold()))
            if hit:
                entry = {"source": name, "line": number, "at": _stamp(moment),
                         "text": _cut(redact(text), 4_000)}
                if context:
                    entry["before"] = [_cut(redact("\n".join(item[2])), 1_000) for item in previous[-context:]]
                matches.append(entry)
                if len(matches) > limit:
                    break
            previous = (previous + [(number, moment, lines)])[-max(context, 1):]
            if until is not None and moment is not None and moment > until + timedelta(minutes=5):
                break
        if len(matches) > limit:
            break
    view = _page(matches, limit, lambda item: f"{item['source']}:{item['line']}",
                 "Pass cursor to continue, or narrow the window or query.")
    view["sources"] = [name for name, _ in _log_files(home, sources)]
    view["window"] = {"since": _stamp(since), "until": _stamp(until)}
    return view


# --- databases ----------------------------------------------------------------------------------------


def live_events(home: DebugHome, arguments: dict[str, Any]) -> dict[str, Any]:
    """Jarvis's live events (what the clients saw) and, per session, the provider events behind them."""
    since, until = _window(arguments)
    limit = _limit(arguments, 100)
    kinds = arguments.get("kinds") or []
    with _connect(home.database) as connection:
        if arguments.get("session_id"):
            query = ("SELECT sequence, event_type, payload_json, created_at FROM live_session_events "
                     "WHERE session_id = ? AND sequence > ?")
            params: list[Any] = [arguments["session_id"], int(arguments.get("cursor") or 0)]
            source = "live_session_events"
        else:
            query = ("SELECT sequence, event_type, source_domain, source_id, payload_json, created_at "
                     "FROM jarvis_live_events WHERE sequence > ?")
            params = [int(arguments.get("cursor") or 0)]
            source = "jarvis_live_events"
        if since is not None:
            query += " AND created_at >= ?"
            params.append(_db_bound(since))
        if until is not None:
            query += " AND created_at <= ?"
            params.append(_db_bound(until))
        if kinds:
            query += f" AND ({' OR '.join('event_type LIKE ?' for _ in kinds)})"
            params += [f"%{kind}%" for kind in kinds]
        rows = connection.execute(query + " ORDER BY sequence LIMIT ?", [*params, limit + 1]).fetchall()
    items = [{"sequence": row["sequence"], "type": row["event_type"], "at": _stamp(_db_time(row["created_at"])),
              **({"session": row["source_id"]} if "source_id" in row.keys() and row["source_id"] else {}),
              "payload": _cut(redact(_json(row["payload_json"])))} for row in rows]
    view = _page(items, limit, lambda item: item["sequence"], "Pass cursor to continue.")
    view["source"] = source
    return view


def tasks(home: DebugHome, arguments: dict[str, Any]) -> dict[str, Any]:
    """Tasks in a window, or one task's events."""
    limit = _limit(arguments, 50)
    with _connect(home.database) as connection:
        if arguments.get("task_id"):
            task = connection.execute("SELECT id, title, goal, status, status_reason, origin_surface, created_at, "
                                      "updated_at FROM tasks WHERE id = ? OR id LIKE ?",
                                      [arguments["task_id"], f"{arguments['task_id']}%"]).fetchone()
            if task is None:
                raise ValueError("No such task")
            query = "SELECT sequence, event_type, payload_json, created_at FROM task_events WHERE task_id = ? AND sequence > ?"
            params: list[Any] = [task["id"], int(arguments.get("cursor") or 0)]
            kinds = arguments.get("kinds") or []
            if kinds:
                query += f" AND ({' OR '.join('event_type LIKE ?' for _ in kinds)})"
                params += [f"%{kind}%" for kind in kinds]
            rows = connection.execute(query + " ORDER BY sequence LIMIT ?", [*params, limit + 1]).fetchall()
            items = [{"sequence": row["sequence"], "type": row["event_type"], "at": _stamp(_db_time(row["created_at"])),
                      "payload": _cut(redact(_json(row["payload_json"])), 1_500)} for row in rows]
            view = _page(items, limit, lambda item: item["sequence"], "Pass cursor to continue.")
            view["task"] = {"id": task["id"], "title": task["title"], "goal": _cut(task["goal"], 600),
                            "status": task["status"], "reason": task["status_reason"],
                            "origin": task["origin_surface"], "created": _stamp(_db_time(task["created_at"])),
                            "updated": _stamp(_db_time(task["updated_at"]))}
            return view
        since, until = _window(arguments, "-1d")
        query = ("SELECT id, title, goal, status, status_reason, origin_surface, created_at, updated_at, "
                 "creation_order FROM tasks WHERE updated_at >= ?")
        params = [_db_bound(since)]
        if until is not None:
            query += " AND created_at <= ?"
            params.append(_db_bound(until))
        if arguments.get("status"):
            query += " AND status = ?"
            params.append(arguments["status"])
        if arguments.get("cursor"):
            query += " AND creation_order < ?"
            params.append(int(arguments["cursor"]))
        rows = connection.execute(query + " ORDER BY creation_order DESC LIMIT ?", [*params, limit + 1]).fetchall()
    items = [{"id": row["id"], "title": row["title"], "goal": _cut(row["goal"], 300), "status": row["status"],
              "reason": _cut(row["status_reason"] or "", 300) or None, "origin": row["origin_surface"],
              "created": _stamp(_db_time(row["created_at"])), "updated": _stamp(_db_time(row["updated_at"])),
              "_order": row["creation_order"]} for row in rows]
    view = _page(items, limit, lambda item: item["_order"], "Pass cursor to see older tasks.")
    for item in view["items"]:
        item.pop("_order", None)
    return view


def app_runs(home: DebugHome, arguments: dict[str, Any]) -> dict[str, Any]:
    since, until = _window(arguments, "-1d")
    limit = _limit(arguments, 50)
    with _connect(home.apps_database) as connection:
        query = ("SELECT id, app_slug, version, function, trigger, status, input_json, output_json, error, logs, "
                 "started_at, duration_ms FROM app_function_runs WHERE started_at >= ?")
        params: list[Any] = [_db_bound(since)]
        if until is not None:
            query += " AND started_at <= ?"
            params.append(_db_bound(until))
        if arguments.get("app"):
            query += " AND app_slug = ?"
            params.append(arguments["app"])
        if arguments.get("function"):
            query += " AND function = ?"
            params.append(arguments["function"])
        if arguments.get("failed_only"):
            query += " AND status != 'ok'"
        if arguments.get("cursor"):
            query += " AND started_at < ?"
            params.append(arguments["cursor"])
        rows = connection.execute(query + " ORDER BY started_at DESC LIMIT ?", [*params, limit + 1]).fetchall()
        error_query = "SELECT app_slug, version, message, detail, count, first_seen_at, last_seen_at FROM app_errors WHERE last_seen_at >= ?"
        error_params: list[Any] = [_db_bound(since)]
        if arguments.get("app"):
            error_query += " AND app_slug = ?"
            error_params.append(arguments["app"])
        errors = connection.execute(error_query + " ORDER BY last_seen_at DESC LIMIT 20", error_params).fetchall()
    items = [{"app": row["app_slug"], "version": row["version"], "function": row["function"], "trigger": row["trigger"],
              "status": row["status"], "duration_ms": row["duration_ms"], "at": _stamp(_db_time(row["started_at"])),
              "input": _cut(redact(_json(row["input_json"]))), "output": _cut(redact(_json(row["output_json"]))),
              "error": _cut(redact(row["error"])) or None, "logs": _cut(redact(row["logs"])) or None,
              "_started": row["started_at"]} for row in rows]
    view = _page(items, limit, lambda item: item["_started"], "Pass cursor to see older runs.")
    for item in view["items"]:
        item.pop("_started", None)
    view["errors"] = [{"app": row["app_slug"], "version": row["version"], "message": _cut(redact(row["message"]), 500),
                       "detail": _cut(redact(row["detail"]), 1_000), "count": row["count"],
                       "last_seen": _stamp(_db_time(row["last_seen_at"]))} for row in errors]
    return view


def findings(home: DebugHome, arguments: dict[str, Any]) -> dict[str, Any]:
    """Recorded incidents with full evidence; for the running home, also the derived diagnose findings."""
    since, _ = _window(arguments, "-7d")
    limit = _limit(arguments, 30)
    with _connect(home.database) as connection:
        query = ("SELECT id, kind, component, severity, summary, evidence_json, count, status, classification, "
                 "task_id, first_seen_at, last_seen_at FROM incidents WHERE last_seen_at >= ?")
        params: list[Any] = [_db_bound(since)]
        if not arguments.get("include_resolved"):
            query += " AND status != 'resolved'"
        try:
            rows = connection.execute(query + " ORDER BY last_seen_at DESC LIMIT ?", [*params, limit + 1]).fetchall()
        except sqlite3.OperationalError:
            rows = []
    items = [{"id": row["id"], "kind": row["kind"], "component": row["component"], "severity": row["severity"],
              "summary": row["summary"], "count": row["count"], "status": row["status"],
              "classification": row["classification"], "fix_task": row["task_id"],
              "first_seen": _stamp(_db_time(row["first_seen_at"])), "last_seen": _stamp(_db_time(row["last_seen_at"])),
              "evidence": _cut(redact(_json(row["evidence_json"])))} for row in rows]
    return _page(items, limit, lambda item: item["last_seen"]["utc"], "Narrow since to see fewer.")


def releases(home: DebugHome, arguments: dict[str, Any]) -> dict[str, Any]:
    limit = _limit(arguments, 20)
    try:
        current = json.loads((home.releases / "current.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = None
    try:
        history = [json.loads(line) for line in (home.releases / "history.jsonl").read_text(encoding="utf-8").splitlines()
                   if line.strip()]
    except OSError:
        history = []
    view: dict[str, Any] = {"current": current, "history": [_cut(redact(entry)) for entry in history[-limit:][::-1]]}
    if arguments.get("log"):
        name = str(arguments["log"])[:12]
        path = home.logs / f"release-{name}.log"
        if path.is_file():
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            view["log"] = {"path": str(path), "tail": [redact(line) for line in lines[-150:]], "lines": len(lines)}
        else:
            view["log"] = {"path": str(path), "missing": True}
    try:
        host = json.loads((home.root / ".cockpit/jarvis/personal-host.json").read_text(encoding="utf-8"))
        view["host"] = {key: host.get(key) for key in ("status", "message", "release", "deploy")}
    except (OSError, ValueError):
        view["host"] = None
    return view


TOOLS = {
    "debug_findings": findings,
    "debug_logs": logs,
    "debug_live_events": live_events,
    "debug_tasks": tasks,
    "debug_app_runs": app_runs,
    "debug_releases": releases,
}
