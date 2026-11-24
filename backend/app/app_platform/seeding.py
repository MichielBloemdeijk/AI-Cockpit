"""Data an app comes with: seed steps that run once when the app is installed (plan 21, stage 5).

    "seed": [{"name": "diary", "function": "import_diary", "input": {"file": "seed/diary.csv"},
              "collections": ["food", "entry"], "files": {"seed/diary.csv": "seed/diary.csv"}}]

A step puts its files in the app's file store, then runs its function. Each
name runs once per app, also when a later version brings it, and only when its
collections are empty, so it never touches what the owner already has. A step
that failed or was interrupted runs again on the next install, so its function
writes the same keys every time.
"""
from __future__ import annotations

import mimetypes
from typing import Any

from sqlalchemy import func, select

from app.app_platform.files import put_file
from app.app_platform.function_host import run_function
from app.app_platform.lifecycle import ActiveApp
from app.app_platform.store import AppRecord, AppSeed, apps_session, utc_now


async def _counts(app: ActiveApp, collections: list[str]) -> dict[str, int]:
    async with apps_session() as session:
        found = dict((await session.execute(select(AppRecord.collection, func.count()).where(
            AppRecord.app_slug == app.slug, AppRecord.collection.in_(collections))
            .group_by(AppRecord.collection))).all())
    return {name: int(found.get(name, 0)) for name in collections}


async def _mark(slug: str, name: str, status: str) -> None:
    async with apps_session() as session:
        row = await session.get(AppSeed, (slug, name))
        if row is None:
            session.add(AppSeed(app_slug=slug, name=name, status=status, updated_at=utc_now()))
        else:
            row.status, row.updated_at = status, utc_now()


async def run_seeds(app: ActiveApp) -> list[dict[str, Any]]:
    """Run the steps that haven't run yet; one report each: loaded, skipped or failed."""
    reports: list[dict[str, Any]] = []
    for spec in app.manifest.get("seed") or []:
        name, collections = spec["name"], list(spec["collections"])
        async with apps_session() as session:
            row = await session.get(AppSeed, (app.slug, name))
            state = row.status if row else None
        if state in {"loaded", "skipped"}:
            continue
        held = {key: count for key, count in (await _counts(app, collections)).items() if count}
        if state is None and held:
            await _mark(app.slug, name, "skipped")
            reports.append({"seed": name, "status": "skipped",
                            "why": f"already holds {_spoken(held)}; seeds only fill empty collections"})
            continue
        await _mark(app.slug, name, "running")
        try:
            for stored, packaged in (spec.get("files") or {}).items():
                await put_file(app.slug, stored, (app.package_path / packaged).read_bytes(),
                               mimetypes.guess_type(packaged)[0])
            result = await run_function(app.slug, spec["function"], spec.get("input"), trigger="seed")
            error = None if result.ok else result.error
        except (ValueError, OSError) as exc:
            error = str(exc)
        await _mark(app.slug, name, "failed" if error else "loaded")
        if error:
            reports.append({"seed": name, "status": "failed", "error": error})
        else:
            reports.append({"seed": name, "status": "loaded", "records": await _counts(app, collections),
                            "output": result.output})
    return reports


def _spoken(counts: dict[str, int]) -> str:
    return ", ".join(f"{count} {name}" for name, count in counts.items())


def report_line(report: dict[str, Any]) -> str:
    if report["status"] == "loaded":
        return f"Loaded {report['seed']}: {_spoken(report['records'])} records."
    return f"{report['seed']} was not loaded: {report.get('why') or report.get('error')}."
