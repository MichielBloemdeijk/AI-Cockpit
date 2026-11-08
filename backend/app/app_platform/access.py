"""What an app needs from the owner: its secrets, its account connection and its external functions' permissions."""
from __future__ import annotations

from typing import Any

from app.app_platform.effects import modes
from app.app_platform.lifecycle import ActiveApp
from app.app_platform.oauth import connection
from app.app_platform.secrets import secret_names


async def app_access(app: ActiveApp) -> dict[str, Any] | None:
    """None for an app that needs nothing; `missing` says what keeps it from working."""
    grants = app.manifest.get("grants") or {}
    declared = list(grants.get("secrets") or [])
    oauth = app.manifest.get("oauth")
    external = {name: spec.get("description") or "" for name, spec in (app.manifest.get("functions") or {}).items()
                if spec.get("effect") == "external"}
    if not declared and not oauth and not external:
        return None
    stored = await secret_names(app.slug)
    chosen = await modes(app.slug)
    account = await connection(app.slug) if oauth else None
    missing = [f"secret {name}" for name in declared if name not in stored]
    if oauth and (account is None or account["status"] != "connected"):
        missing.append(f"{oauth['provider']} sign-in")
    return {"secrets": [{"name": name, "set": name in stored} for name in declared],
            "oauth": {**oauth, "connection": account} if oauth else None,
            "external_functions": [{"function": name, "does": does, "mode": chosen.get(name, "ask_first")}
                                   for name, does in sorted(external.items())],
            "missing": missing}
