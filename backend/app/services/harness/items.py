"""Stored native items, whichever harness produced them."""
from __future__ import annotations

import json


def observation_payload(payload: dict) -> dict:
    """Prevent image duplication and recursive history receipts in the timeline."""
    from hashlib import sha256
    item = payload.get("item")
    if not isinstance(item, dict) or item.get("type") != "mcpToolCall":
        return payload
    if item.get("tool") not in {"task_history", "task_context_images"}:
        return payload
    item = dict(item)
    for field in ("result", "output"):
        if field in item and item[field] is not None:
            encoded = json.dumps(item[field], sort_keys=True, ensure_ascii=True).encode()
            item[field] = {"omitted": "Read the task history or frozen image capability directly",
                "sha256": sha256(encoded).hexdigest(), "bytes": len(encoded)}
    return payload | {"item": item}
