"""Typed collection records: JSON documents validated against the app's schema.

Writes use optimistic concurrency: `expected_revision` 0 means "must not exist",
a positive number must match the stored revision, and None writes regardless.

An app names its own collections plainly ("recipe") and other apps' as
"<app>.<collection>" ("recipes.recipe"), which needs a grant in its manifest:
`grants.read` to read, `grants.write` to read and write. Records written there
are validated against the owning app's schema and trigger its event functions.
`system.*` collections are Cockpit's own data, read-only (`system.py`).
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime
import json
import re
from typing import Any

from jsonschema import Draft202012Validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError

from app.app_platform import selection, system
from app.app_platform.events import queue_change
from app.app_platform.lifecycle import ActiveApp, AppNotFound, get_active
from app.app_platform.store import AppRecord, apps_session

KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
RECORD_LIMIT_BYTES = 256 * 1024
PUT_MANY_LIMIT = 500


class RecordError(ValueError):
    """Invalid request: unknown collection, missing grant, bad key, schema violation."""


class RevisionConflict(RecordError):
    pass


_watchers: defaultdict[tuple[str, str, str], set[asyncio.Event]] = defaultdict(set)


def _announce(slug: str, collection: str, key: str) -> None:
    for watcher in _watchers.get((slug, collection, key), ()):
        watcher.set()


def _record_view(row: AppRecord) -> dict[str, Any]:
    return {"key": row.record_key, "value": row.value_json, "revision": row.revision,
            "updated_at": row.updated_at.isoformat()}


def _spec(app: ActiveApp, collection: str) -> dict[str, Any]:
    spec = app.collections.get(collection)
    if spec is None:
        raise RecordError(f"{app.slug} has no collection {collection}")
    return spec


def _check_key(key: str) -> None:
    if not KEY_PATTERN.fullmatch(key):
        raise RecordError("Record keys use 1-128 letters, digits, '_', '.', ':' or '-'")


async def _resolve(slug: str, collection: str, *, write: bool) -> tuple[ActiveApp | None, str]:
    """The app holding the data and its collection name; None for a system collection."""
    app = await get_active(slug)
    if "." not in collection:
        _spec(app, collection)
        return app, collection
    owner, name = collection.split(".", 1)
    if owner == "system" and write:
        raise RecordError(f"{collection} is read-only")
    grants = app.manifest.get("grants") or {}
    allowed = set(grants.get("write") or [])
    if not write:
        allowed |= set(grants.get("read") or [])
    if collection not in allowed:
        section = "write" if write else "read"
        raise RecordError(f"{app.title} has no {section} grant for {collection}; add it to grants.{section}")
    if owner == "system":
        if write or name not in system.COLLECTIONS:
            raise RecordError(f"{collection} is read-only")
        return None, name
    try:
        target = await get_active(owner)
    except AppNotFound:
        raise RecordError(f"{collection}: the app {owner} is not installed") from None
    _spec(target, name)
    return target, name


async def get_record(slug: str, collection: str, key: str) -> dict[str, Any] | None:
    app, name = await _resolve(slug, collection, write=False)
    _check_key(key)
    if app is None:
        return await system.get(name, key)
    async with apps_session() as session:
        row = (await session.execute(select(AppRecord).where(AppRecord.app_slug == app.slug,
            AppRecord.collection == name, AppRecord.record_key == key))).scalar_one_or_none()
        return _record_view(row) if row else None


async def watch_record(slug: str, collection: str, key: str, *, revision: int,
                       wait_seconds: float) -> dict[str, Any] | None:
    """The record as soon as it differs from `revision` (0 means no record), None if it is gone.

    Returns `unchanged` when the wait ends first, so a page can show a change the
    moment it is saved without downloading the record over and over. Only writes in
    this process end a wait early; a client sees others when it asks again.
    """
    app, name = await _resolve(slug, collection, write=False)
    _check_key(key)
    watcher = asyncio.Event()
    watched = (app.slug if app else "system", name, key)
    _watchers[watched].add(watcher)
    try:
        record = await get_record(slug, collection, key)
        if (record.get("revision", 0) if record else 0) != revision:
            return record
        try:
            await asyncio.wait_for(watcher.wait(), wait_seconds)
        except TimeoutError:
            return {"key": key, "revision": revision, "unchanged": True}
        return await get_record(slug, collection, key)
    finally:
        _watchers[watched].discard(watcher)
        if not _watchers[watched]:
            del _watchers[watched]


def _check_value(collection: str, key: str, value: Any, validator: Draft202012Validator) -> None:
    errors = sorted(validator.iter_errors(value), key=lambda error: list(error.path))
    if errors:
        location = "/".join(str(part) for part in errors[0].path) or "(record)"
        raise RecordError(f"{collection} record is invalid at {location}: {errors[0].message} (record {key})")
    if len(json.dumps(value, separators=(",", ":")).encode()) > RECORD_LIMIT_BYTES:
        raise RecordError("Record is larger than 256 KiB")


async def put_record(slug: str, collection: str, key: str, value: Any, *,
                     expected_revision: int | None = None) -> dict[str, Any]:
    app, name = await _resolve(slug, collection, write=True)
    assert app is not None
    spec = _spec(app, name)
    _check_key(key)
    _check_value(collection, key, value, Draft202012Validator(spec["schema_json"]))
    try:
        stored = await _write(app, name, key, value, expected_revision)
    except IntegrityError:
        # Another writer created the key between our read and insert; decide again against it.
        stored = await _write(app, name, key, value, expected_revision)
    _announce(app.slug, name, key)
    return stored


async def _write(app: ActiveApp, collection: str, key: str, value: Any, expected_revision: int | None) -> dict[str, Any]:
    slug = app.slug
    async with apps_session() as session:
        row = (await session.execute(select(AppRecord).where(AppRecord.app_slug == slug,
            AppRecord.collection == collection, AppRecord.record_key == key))).scalar_one_or_none()
        current = row.revision if row else 0
        if expected_revision is not None and expected_revision != current:
            raise RevisionConflict(f"Expected revision {expected_revision}, found {current}")
        if row is None:
            row = AppRecord(app_slug=slug, collection=collection, record_key=key, value_json=value, revision=1)
            session.add(row)
        else:
            row.value_json = value
            row.revision = current + 1
        await session.flush()
        await session.refresh(row)
        await queue_change(session, app, {"event": "record_changed", "collection": collection, "key": key,
                                          "change": "put", "revision": row.revision, "value": value})
        return _record_view(row)


async def delete_record(slug: str, collection: str, key: str, *, expected_revision: int | None = None) -> bool:
    app, name = await _resolve(slug, collection, write=True)
    assert app is not None
    _check_key(key)
    async with apps_session() as session:
        row = (await session.execute(select(AppRecord).where(AppRecord.app_slug == app.slug,
            AppRecord.collection == name, AppRecord.record_key == key))).scalar_one_or_none()
        if row is None:
            return False
        if expected_revision is not None and expected_revision != row.revision:
            raise RevisionConflict(f"Expected revision {expected_revision}, found {row.revision}")
        await session.delete(row)
        await queue_change(session, app, {"event": "record_changed", "collection": name, "key": key,
                                          "change": "delete"})
    _announce(app.slug, name, key)
    return True


def _extracted(field: str):
    return func.json_extract(AppRecord.value_json, f"$.{field}")


def _condition(field: str, operator: str, expected: Any):
    extracted = _extracted(field)
    if operator == "eq":
        return extracted.is_(None) if expected is None else extracted == expected
    compare = {"gt": extracted > expected, "gte": extracted >= expected,
               "lt": extracted < expected, "lte": extracted <= expected}[operator]
    # SQLite sorts every number before every text; a range stays within the bound's own type.
    return and_(compare, func.typeof(extracted).in_(("integer", "real") if selection.is_number(expected) else ("text",)))


def _after(column, value: Any, key: str, descending: bool):
    """The records after this place in the order; missing values sort first."""
    by_key = AppRecord.record_key < key if descending else AppRecord.record_key > key
    if value is None:
        tied = and_(column.is_(None), by_key)
        return tied if descending else or_(column.is_not(None), tied)
    tied = and_(column == value, by_key)
    return or_(column < value, column.is_(None), tied) if descending else or_(column > value, tied)


async def query_page(slug: str, collection: str, *, where: dict[str, Any] | None = None, order: str | None = None,
                     limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
    """One page of records and the cursor of the next one (None on the last); see `selection.py`.

    Filters and ordering use top-level fields; declared indexes make them fast.
    """
    app, name = await _resolve(slug, collection, write=False)
    try:
        wanted = selection.conditions(where)
        field, descending = selection.ordering(order)
        if app is None:
            return await system.query(name, where=where, order=order, limit=limit, cursor=cursor)
        column = (AppRecord.updated_at if field == "updated_at" else AppRecord.record_key if field == "key"
                  else _extracted(field))
        statement = select(AppRecord, column.label("place")).where(
            AppRecord.app_slug == app.slug, AppRecord.collection == name)
        for condition in wanted:
            statement = statement.where(_condition(*condition))
        if cursor:
            value, key = selection.decode_cursor(cursor, order)
            if field == "updated_at":
                value = datetime.fromisoformat(str(value))
            statement = statement.where(_after(column, value, key, descending))
    except selection.SelectionError as exc:
        raise RecordError(str(exc)) from exc
    size = selection.page_size(limit)
    statement = statement.order_by(column.desc() if descending else column.asc(),
                                   AppRecord.record_key.desc() if descending else AppRecord.record_key.asc())
    async with apps_session() as session:
        rows = (await session.execute(statement.limit(size + 1))).all()
    following = None
    if len(rows) > size:
        last, place = rows[size - 1]
        following = selection.encode_cursor(order, place.isoformat() if isinstance(place, datetime) else place,
                                            last.record_key)
    return {"records": [_record_view(row) for row, _ in rows[:size]], "cursor": following}


async def query_records(slug: str, collection: str, *, where: dict[str, Any] | None = None,
                        order: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """The first page's records."""
    return (await query_page(slug, collection, where=where, order=order, limit=limit))["records"]


async def put_records(slug: str, collection: str, records: list[dict[str, Any]]) -> int:
    """Write many records in one transaction, all or none; existing ones are replaced."""
    app, name = await _resolve(slug, collection, write=True)
    assert app is not None
    if not isinstance(records, list) or len(records) > PUT_MANY_LIMIT:
        raise RecordError(f"put_many writes at most {PUT_MANY_LIMIT} records at a time")
    validator = Draft202012Validator(_spec(app, name)["schema_json"])
    wanted: dict[str, Any] = {}
    for record in records:
        if not isinstance(record, dict) or set(record) != {"key", "value"} or not isinstance(record["key"], str):
            raise RecordError('put_many records are {"key", "value"}')
        key, value = record["key"], record["value"]
        _check_key(key)
        _check_value(collection, key, value, validator)
        wanted[key] = value
    async with apps_session() as session:
        existing = {row.record_key: row for row in (await session.execute(select(AppRecord).where(
            AppRecord.app_slug == app.slug, AppRecord.collection == name,
            AppRecord.record_key.in_(list(wanted))))).scalars()}
        for key, value in wanted.items():
            row = existing.get(key)
            if row is None:
                session.add(AppRecord(app_slug=app.slug, collection=name, record_key=key, value_json=value, revision=1))
                revision = 1
            else:
                row.value_json, row.revision = value, row.revision + 1
                revision = row.revision
            await queue_change(session, app, {"event": "record_changed", "collection": name, "key": key,
                                              "change": "put", "revision": revision, "value": value})
    for key in wanted:
        _announce(app.slug, name, key)
    return len(wanted)
