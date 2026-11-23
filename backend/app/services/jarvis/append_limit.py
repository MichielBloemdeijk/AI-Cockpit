"""GPT-Live rejects a context append over 500 tokens; everything appended to a call stays under that (plan 21)."""
from __future__ import annotations

import re

APPEND_TOKEN_LIMIT = 450  # of the provider's 500: the estimate below is rough
_PIECE = re.compile(r"\d+|[^\W\d_]+|[^\w\s]|_")


def estimated_tokens(text: str) -> int:
    """A deliberately high estimate: no tokenizer runs in the live path."""
    total = 0
    for piece in _PIECE.findall(text):
        size = len(piece.encode("utf-8"))
        total += -(-size // (2 if piece[0].isdigit() else 4))
    return total


def fit_append(text: str, limit: int = APPEND_TOKEN_LIMIT) -> str:
    """The text, cut at a word so it stays under the limit."""
    if estimated_tokens(text) <= limit:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimated_tokens(text[:middle]) < limit:
            low = middle
        else:
            high = middle - 1
    cut = text[:low]
    parts = cut.rsplit(None, 1)
    return (parts[0] if len(parts) == 2 else cut).rstrip() + "…"


def fit_lines(sections: list[tuple[str, list[str]]], limit: int) -> str:
    """Headed lists within the limit: sections in order of importance, each saying how much it leaves out."""
    used = 25 * len(sections)  # room for each section's "and N more"
    lines: list[str] = []
    for heading, items in sections:
        if not items:
            continue
        used += estimated_tokens(heading)
        if used > limit:
            break
        lines.append(heading)
        for index, item in enumerate(items):
            short = item if len(item) <= 260 else item[:259].rstrip() + "…"
            cost = estimated_tokens(short)
            if used + cost > limit:
                lines.append(f"- And {len(items) - index} more; look them up with list_tasks when they matter.")
                break
            lines.append(short)
            used += cost
    return "\n".join(lines)
