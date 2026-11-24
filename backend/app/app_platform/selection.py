"""Filters, order and paging of record queries (plan 21, stage 5).

`where` compares top-level fields with one value ({"room": "hall"}) or with
ranges ({"date": {"gte": "2026-01-01", "lt": "2026-02-01"}}). A range matches
only values of the bound's own type: text with text, numbers with numbers.

Pages follow each other by a cursor: the place of the last record in the
query's order, with the key as tie-break, so a record is never returned twice
or skipped because another one was added. Missing values sort first, then
numbers, then text, as SQLite does.

`records.py` turns this into SQL; `select_records` does the same for records in
memory (function tests, tries of a package and the system collections).
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from typing import Any

from app.app_platform.manifest import FIELD_PATTERN

QUERY_LIMIT = 200
RANGES = ("gt", "gte", "lt", "lte")
DEFAULT_ORDER = "-updated_at"


class SelectionError(ValueError):
    pass


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def conditions(where: dict[str, Any] | None) -> list[tuple[str, str, Any]]:
    """[(field, "eq" or a range, value)], validated."""
    found: list[tuple[str, str, Any]] = []
    for field, expected in (where or {}).items():
        if not re.fullmatch(FIELD_PATTERN, field):
            raise SelectionError(f"Cannot filter on {field}")
        if isinstance(expected, dict):
            if not expected or set(expected) - set(RANGES):
                raise SelectionError(f"A range on {field} uses {', '.join(RANGES)}")
            for operator, bound in expected.items():
                if not (is_number(bound) or isinstance(bound, str)):
                    raise SelectionError(f"A range on {field} compares with a number or text")
                found.append((field, operator, bound))
        elif expected is None or isinstance(expected, (str, int, float, bool)):
            found.append((field, "eq", expected))
        else:
            raise SelectionError("Filters compare top-level fields with a single value, or a range such as "
                                 '{"gte": 1, "lt": 5}')
    return found


def ordering(order: str | None) -> tuple[str, bool]:
    """(field, descending), validated."""
    order = order or DEFAULT_ORDER
    field = order.removeprefix("-")
    if field not in {"updated_at", "key"} and not re.fullmatch(FIELD_PATTERN, field):
        raise SelectionError(f"Cannot order by {field}")
    return field, order.startswith("-")


def page_size(limit: Any) -> int:
    return max(1, min(int(limit), QUERY_LIMIT))


def encode_cursor(order: str | None, value: Any, key: str) -> str:
    raw = json.dumps([order or DEFAULT_ORDER, value, key], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(cursor: str, order: str | None) -> tuple[Any, str]:
    try:
        made_for, value, key = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except (ValueError, TypeError, AttributeError, binascii.Error) as exc:
        raise SelectionError("Unknown cursor") from exc
    if made_for != (order or DEFAULT_ORDER) or not isinstance(key, str) \
            or not (value is None or isinstance(value, (str, int, float))):
        raise SelectionError("The cursor belongs to a query with another order")
    return value, key


def plain(value: Any) -> Any:
    """A field's value as the store compares it."""
    if isinstance(value, bool):
        return int(value)
    if value is None or is_number(value) or isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def rank(value: Any) -> tuple[int, Any]:
    if value is None:
        return 0, 0
    return (1, value) if is_number(value) else (2, value)


def _matches(value: Any, operator: str, expected: Any) -> bool:
    value, expected = plain(value), plain(expected)
    if operator == "eq":
        return rank(value) == rank(expected)
    if value is None or is_number(value) != is_number(expected):
        return False
    return {"gt": value > expected, "gte": value >= expected, "lt": value < expected, "lte": value <= expected}[operator]


def select_records(records: list[dict[str, Any]], *, where: dict[str, Any] | None = None, order: str | None = None,
                   limit: Any = 50, cursor: str | None = None) -> dict[str, Any]:
    """{"records", "cursor"} of records in memory; the cursor is None on the last page."""
    wanted = conditions(where)
    field, descending = ordering(order)

    def place(record: dict[str, Any]) -> tuple[Any, str]:
        value = record["key"] if field == "key" else record.get("updated_at") if field == "updated_at" \
            else plain(record["value"].get(field))
        return rank(value), record["key"]

    found = sorted((record for record in records
                    if all(_matches(record["value"].get(name), operator, value) for name, operator, value in wanted)),
                   key=place, reverse=descending)
    if cursor:
        value, key = decode_cursor(cursor, order)
        last = (rank(value), key)
        found = [record for record in found if (place(record) < last if descending else place(record) > last)]
    size = page_size(limit)
    page, following = found[:size], None
    if len(found) > size:
        (known, value), key = place(page[-1])
        following = encode_cursor(order, value if known else None, key)
    return {"records": page, "cursor": following}
