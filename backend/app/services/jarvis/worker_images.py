"""Session images handed to a worker (plan 22): files in its workspace, with what they are."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.db.session import session_scope
from app.db.tables import TaskContextBlob

FOLDER = "images"


def _caption(item: dict[str, Any]) -> str:
    where = (f"phone screen in {item['app']}" if item.get("app")
             else "phone screen" if item.get("source") == "screen" else "pasted by the owner")
    said = f', the owner said: "{item["said"]}"' if item.get("said") else ""
    return f"{where}, {item.get('captured_at', '')[:16].replace('T', ' ')}{said}"


async def save_images(images: list[dict[str, Any]], workspace: Path) -> list[tuple[str, str]]:
    """Copy a run's images into the workspace (idempotent); returns (relative path, caption) pairs."""
    saved: list[tuple[str, str]] = []
    if not images:
        return saved
    folder = workspace / FOLDER
    async with session_scope() as session:
        for item in images:
            blob = await session.get(TaskContextBlob, item.get("blob_id"))
            if blob is None:
                continue
            name = f"{FOLDER}/image-{item.get('number', len(saved) + 1)}.jpg"
            target = workspace / name
            if not target.exists():
                folder.mkdir(parents=True, exist_ok=True)
                target.write_bytes(Path(blob.storage_path).read_bytes())
            saved.append((name, _caption(item)))
    if saved:
        index = folder / "index.md"
        known = index.read_text(encoding="utf-8") if index.exists() else "# Images from the owner\n\n"
        additions = "".join(f"- {name.removeprefix(FOLDER + '/')}: {caption}\n" for name, caption in saved
                            if name.removeprefix(FOLDER + "/") + ":" not in known)
        index.write_text(known + additions, encoding="utf-8")
    return saved


def images_prompt(saved: list[tuple[str, str]]) -> str:
    return ("The owner's images for this request are in your workspace; open each one to see it:\n"
            + "\n".join(f"- {name}: {caption}" for name, caption in saved))


__all__ = ["images_prompt", "save_images"]
