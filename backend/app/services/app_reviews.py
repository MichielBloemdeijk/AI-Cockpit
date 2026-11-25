"""A build from a document is checked against it by a reviewer who didn't build it (plan 21, stage 6).

The builder writes `requirements.json` and calls `app_review`. That freezes the
package, starts a `review_app@1` task and parks the build until it ends, as
`app_change` does. The second review is a follow-up on the same review task, so
the reviewer rechecks its own findings. After MAX_REVIEWS the build is
installed anyway and its report lists what is still open.

Which reviews there were, of which package and with what findings, is read from
the review task's own published results, never from the builder's workspace.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError
from sqlalchemy import select

from app.db.session import session_scope
from app.db.tables import Task, TaskArtifact, TaskAttempt, TaskExecutionRun, TaskTurn
from app.services import app_plans
from app.services.tasks import app_changes
from app.services.tasks.service import task_service
from app.services.tasks.vocabulary import TERMINAL_TASK_STATUSES
from app.timestamps import utc_now

REVIEW_WORKFLOW = "review_app@1"
MAX_REVIEWS = 2
# Woken as soon as the review ends; this only bounds a lost wake-up.
REVIEW_WAIT = timedelta(minutes=45)
REQUIREMENTS_FILE = "requirements.json"
MATERIAL_DIR = ".app-review"
KEY_PREFIX = "app-review:"
NOTE_LIMIT = 6_000
_SPECIFICATION = re.compile(r'\(Specification: "([^"]+)"')
_PACKAGE = re.compile(r"\(Package ([0-9a-f]{64})\)")


class Requirement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: StrictStr = Field(min_length=1, max_length=20)
    text: StrictStr = Field(min_length=1, max_length=1000)
    source: StrictStr = Field(min_length=1, max_length=300)
    status: Literal["done", "partly", "not_done"]
    evidence: StrictStr = Field(min_length=1, max_length=1500)


class Requirements(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requirements: list[Requirement] = Field(min_length=1, max_length=200)


@dataclass
class Reviews:
    task: Task | None = None
    # Published reviews, oldest first: the package each saw and its findings.
    done: list[dict[str, Any]] = field(default_factory=list)

    @property
    def latest(self) -> dict[str, Any] | None:
        return self.done[-1] if self.done else None

    @property
    def running(self) -> bool:
        return self.task is not None and self.task.status not in TERMINAL_TASK_STATUSES


def must_fix(review: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in review["findings"] if item["severity"] == "must_fix"]


def digest(package: Path) -> str:
    """The package's content without its version number, which a republish may raise."""
    found = sha256()
    for path in sorted(item for item in package.rglob("*") if item.is_file()):
        data = path.read_bytes()
        if path == package / "cockpit-app.json":
            try:
                manifest = json.loads(data)
                manifest.pop("version", None)
                data = json.dumps(manifest, sort_keys=True).encode()
            except (ValueError, AttributeError):
                pass
        found.update(path.relative_to(package).as_posix().encode() + b"\0" + sha256(data).digest())
    return found.hexdigest()


def names_document(text: str) -> bool:
    return _SPECIFICATION.search(text) is not None


async def specification(run_id: str) -> str | None:
    """The document this run builds from, as Jarvis named it in the request."""
    async with session_scope() as session:
        run = await session.get(TaskExecutionRun, run_id)
        turn = await session.get(TaskTurn, run.input_turn_id) if run else None
        match = _SPECIFICATION.search(turn.content) if turn else None
        return match.group(1) if match else None


def _key(task_id: str, run_id: str) -> str:
    return f"{KEY_PREFIX}{task_id}:{run_id}"


async def reviews(task_id: str, run_id: str) -> Reviews:
    async with session_scope() as session:
        task = (await session.execute(select(Task).where(Task.idempotency_key == _key(task_id, run_id)))).scalar_one_or_none()
        if task is None:
            return Reviews()
        rows = (await session.execute(
            select(TaskArtifact.content_json, TaskTurn.content)
            .join(TaskExecutionRun, TaskExecutionRun.id == TaskArtifact.execution_run_id)
            .join(TaskTurn, TaskTurn.id == TaskExecutionRun.input_turn_id)
            .where(TaskArtifact.task_id == task.id).order_by(TaskExecutionRun.ordinal))).all()
        done = []
        for envelope, request in rows:
            package = _PACKAGE.search(request or "")
            if (envelope or {}).get("schema") == "app-review.v1" and package:
                content = envelope["content"]
                done.append({"package": package.group(1), "summary": content.get("body", ""),
                             "findings": content.get("findings") or []})
        return Reviews(task, done)


def read_requirements(workspace: Path, document: str | None = None) -> list[dict[str, Any]]:
    try:
        raw = json.loads((workspace / REQUIREMENTS_FILE).read_text(encoding="utf-8"))
        found = Requirements.model_validate(raw).requirements
    except (OSError, ValueError, ValidationError) as exc:
        raise ValueError(f"Write {REQUIREMENTS_FILE} in the workspace first (see \"Builds from a document\"): "
                         f"{str(exc)[:600]}") from exc
    if len({item.id for item in found}) != len(found):
        raise ValueError(f"{REQUIREMENTS_FILE} uses an id twice")
    listed = [item.model_dump() for item in found]
    if document and (left_out := app_plans.unlisted(document, listed)):
        raise ValueError(f"{REQUIREMENTS_FILE} uses the plan's own numbers and leaves none out; missing: {', '.join(left_out)}")
    return listed


def _outcome(found: Reviews, current: str) -> dict[str, Any]:
    latest = found.latest
    assert latest is not None
    left = MAX_REVIEWS - len(found.done)
    open_points = must_fix(latest)
    if not open_points:
        following = "Approved: publish this exact package now. Minor findings may stay; a change needs another review."
    elif left:
        following = ("Fix every must_fix finding (or say in notes, with evidence, why one is wrong), check and try the "
                     "package again, then call app_review again: the last review.")
    else:
        following = ("That was the last review. Fix what you still can, check and try it, then publish; what it left open "
                     "is listed in the report.")
    return {"status": "approved" if not open_points else "changes_needed", "review": len(found.done),
            "reviews_left": left, "summary": latest["summary"], "findings": latest["findings"],
            **({} if latest["package"] == current else {"note": "This review saw an earlier version of the package."}),
            "next": following}


async def request_review(args, package: Path, *, notes: str) -> dict[str, Any]:
    """Start the next review of ./app and park the build, or give the outcome of the one that ended."""
    document = await specification(args.run_id)
    if document is None:
        raise ValueError("Only a build from a document is reviewed; this request names none")
    fence = dict(attempt_id=args.attempt_id, execution_run_id=args.run_id, claim_token=args.claim_token)
    found, current = await reviews(args.task_id, args.run_id), digest(package)
    if not found.running:
        if found.latest and (found.latest["package"] == current or len(found.done) >= MAX_REVIEWS):
            return _outcome(found, current)
        if found.task is not None and await _runs(found.task.id) > len(found.done):
            return {"status": "unavailable", "why": found.task.terminal_summary or found.task.status,
                    "next": "The review could not run. Publish; the report says it wasn't reviewed."}
        requirements = read_requirements(args.workspace, document)
        try:
            found.task = await _start(args, found, package, document, requirements, notes, current)
        except ValueError as exc:
            return {"status": "unavailable", "why": str(exc),
                    "next": "The review could not start. Publish; the report says it wasn't reviewed."}
        await task_service.publish_progress(
            args.task_id, summary=f"An independent check against the document (round {len(found.done) + 1}).",
            idempotency_key=f"app-review-progress:{found.task.id}:{len(found.done)}", **fence)
    assert found.task is not None
    await task_service.wait_until(
        args.task_id, resume_at=utc_now() + REVIEW_WAIT, reason=app_changes.wait_reason(found.task.id, review=True),
        idempotency_key=f"app-review-wait:{found.task.id}:{utc_now().isoformat()}", **fence)
    return {"status": "reviewing", "task_id": found.task.id, "next": (
        "Stop tools. The task resumes when the review is done; then call app_review again, with the package "
        "unchanged, to get its findings.")}


async def _runs(task_id: str) -> int:
    async with session_scope() as session:
        return len((await session.execute(select(TaskExecutionRun.id).where(TaskExecutionRun.task_id == task_id))).all())


async def _start(args, found: Reviews, package: Path, document: str, requirements: list[dict[str, Any]], notes: str,
                 current: str) -> Task:
    material = args.workspace / MATERIAL_DIR
    shutil.rmtree(material, ignore_errors=True)
    shutil.copytree(package, material / "app")
    (material / REQUIREMENTS_FILE).write_text(json.dumps(requirements, ensure_ascii=False), encoding="utf-8")
    (material / "notes.txt").write_text(notes[:8_000], encoding="utf-8")
    # A quote would end the path; the reviewer gets it from review_material as well.
    name = Path(document).name
    if found.task is None:
        snapshot = await task_service.dispatch(
            goal=(f'Review the app that task {args.task_id[:8]} built from "{name}" against that document. '
                  f"(Package {current})"),
            title=f"Check against {name}"[:120], origin_surface="task", execution_kind="workflow",
            execution_config={"definition": REVIEW_WORKFLOW}, presentation_policy="silent",
            idempotency_key=_key(args.task_id, args.run_id))
        return snapshot.task
    admission = await task_service.continue_task(
        found.task.id, content=(f"The builder changed the app: recheck your findings, then whatever the fixes touched. "
                                f"(Package {current})"),
        origin="task", execution_kind="workflow", idempotency_key=f"app-review-round:{args.run_id}:{len(found.done) + 1}")
    return admission.task


async def _build_of(review_task_id: str) -> tuple[Path, tuple[str, str]]:
    """The reviewed build's workspace, and its task and run."""
    async with session_scope() as session:
        review = (await session.execute(select(Task).where(Task.id == review_task_id))).scalar_one_or_none()
        key = (review.idempotency_key or "") if review else ""
        parts = key.removeprefix(KEY_PREFIX).split(":")
        if not key.startswith(KEY_PREFIX) or len(parts) != 2:
            raise ValueError("This task reviews no build")
        source = (await session.execute(select(TaskAttempt.workspace_path).where(
            TaskAttempt.task_id == parts[0], TaskAttempt.workspace_path.is_not(None))
            .order_by(TaskAttempt.attempt_number.desc()).limit(1))).scalar_one_or_none()
    if source is None or not (Path(source) / MATERIAL_DIR / "app").is_dir():
        raise ValueError("The build's package is gone; nothing to review")
    return Path(source), (parts[0], parts[1])


async def material(review_task_id: str, workspace: Path) -> dict[str, Any]:
    """For the reviewer: its own copy of the package in ./app, the document's path and the builder's claims."""
    source, parts = await _build_of(review_task_id)
    async with session_scope() as session:
        runs = len((await session.execute(select(TaskExecutionRun.id).where(
            TaskExecutionRun.task_id == review_task_id))).all())
    frozen = source / MATERIAL_DIR
    shutil.rmtree(workspace / "app", ignore_errors=True)
    shutil.copytree(frozen / "app", workspace / "app", dirs_exist_ok=True)
    earlier = (await reviews(*parts)).done
    return {"path": "app", "document": await specification(parts[1]), "review": runs, "reviews_at_most": MAX_REVIEWS,
            "requirements": json.loads((frozen / REQUIREMENTS_FILE).read_text(encoding="utf-8")),
            "builder_notes": (frozen / "notes.txt").read_text(encoding="utf-8"),
            "your_earlier_findings": earlier[-1]["findings"] if earlier else []}


async def check_complete(review_task_id: str, content: dict[str, Any]) -> None:
    """A review gives its own verdict on every requirement, and a finding for each that isn't met."""
    source, _ = await _build_of(review_task_id)
    listed = {item["id"] for item in json.loads(
        (source / MATERIAL_DIR / REQUIREMENTS_FILE).read_text(encoding="utf-8"))}
    unchecked = sorted(listed - {item["requirement"] for item in content["checked"]})
    if unchecked:
        raise ValueError(f"Check these requirements too, each in the app itself: {', '.join(unchecked)}"[:240])
    found = {item["requirement"] for item in content["findings"]}
    silent = sorted({item["requirement"] for item in content["checked"]
                     if item["verdict"] != "met" and item["requirement"] in listed} - found)
    if silent:
        raise ValueError(f"Not met but without a finding: {', '.join(silent)}"[:240])


def findings_text(findings: list[dict[str, Any]]) -> str:
    label = {"must_fix": "Must fix", "minor": "Minor"}
    return "\n".join(f"- **{label[item['severity']]}** ({item['requirement']}): {item['problem']}" for item in findings)


async def gate(args, package: Path) -> tuple[list[str], list[str]]:
    """(what still stops the install, what the report has to say) for a build from a document."""
    document = await specification(args.run_id)
    if document is None:
        return [], []
    from app.services.tasks.workflows import current_definition

    try:
        requirements = read_requirements(args.workspace, document)
    except ValueError as exc:
        return [str(exc)], []
    found = await reviews(args.task_id, args.run_id)
    lines = _requirement_lines(requirements)
    if found.running:
        return ["The review is still running; call app_review to wait for it"], []
    if found.latest is None:
        if found.task is None and current_definition("review_app") is not None:
            return ["Have this package reviewed against its document with app_review first"], []
        return [], [*lines, "Not independently checked: the review could not run."]
    latest, left = found.latest, MAX_REVIEWS - len(found.done)
    open_points, same = must_fix(latest), latest["package"] == digest(package)
    failed_round = await _runs(found.task.id) > len(found.done) or current_definition("review_app") is None
    if left and not failed_round and (open_points or not same):
        return ["Fix the review's must_fix findings and call app_review for the last review" if open_points and same
                else "The package changed since its review; call app_review for the last review"], []
    if open_points:
        lines += ["Open after the last independent check" + (":" if same else
                  " (the builder changed the app afterwards; that was not checked again):")]
        lines += [f"- {item['requirement']}: {item['problem']}" for item in open_points]
    elif same:
        lines.append("Independently checked against the document.")
    else:
        lines.append("Independently checked against the document, but changed afterwards.")
    return [], lines


async def plan_lines(args, package: Path, slug: str) -> list[str]:
    """The installed app's plan page, brought up to date."""
    document = await specification(args.run_id)
    if document is None:
        return await app_plans.record_build(slug, None, args.workspace, [], [])
    latest = (await reviews(args.task_id, args.run_id)).latest
    # A fix after the last review wasn't checked: what it found stays open on the page.
    return await app_plans.record_build(slug, document, args.workspace, read_requirements(args.workspace),
                                        must_fix(latest) if latest else [])


def _requirement_lines(requirements: list[dict[str, Any]]) -> list[str]:
    count = {status: sum(item["status"] == status for item in requirements) for status in ("done", "partly", "not_done")}
    lines = [f"Requirements of the document: {count['done']} done, {count['partly']} partly, {count['not_done']} not done."]
    spoken = {"partly": "Partly", "not_done": "Not done"}
    lines += [f"- {spoken[item['status']]}: {item['text']} ({item['evidence']})" for item in requirements
              if item["status"] != "done"]
    return lines


def clipped(lines: list[str]) -> list[str]:
    """Report lines within the space a report has for them."""
    kept, used = [], 0
    for line in lines:
        line = line[:600]
        used += len(line) + 1
        if used > NOTE_LIMIT:
            return [*kept, f"… and {len(lines) - len(kept)} more lines (see the task)."]
        kept.append(line)
    return kept
