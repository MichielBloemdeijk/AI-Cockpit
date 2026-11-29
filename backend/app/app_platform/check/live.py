"""Try a package for real before it is installed (plan 21, stage 5).

The package's functions run with the real network and the app's real secrets
and account, and its UI runs in headless Chromium, but every record and file
they touch is a copy of the installed app's data that is thrown away. Functions
with an external effect never run, and workflows are only recorded.

What this shows and the tests can't: whether the addresses, answers and data an
app depends on are what its fixtures assume.
"""
from __future__ import annotations

import base64
from hashlib import sha256
import json
import mimetypes
from pathlib import Path
import shutil
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError
from sqlalchemy import select

from app.app_platform import files as app_files, system
from app.app_platform.check import (
    UiTest,
    _granted_schemas,
    _http_functions,
    _read_only,
    _run_harness,
    _workflows,
    device_answers,
)
from app.app_platform.function_host import MemoryServices, RunResult, Services, execute
from app.app_platform.hosting import SDK_FILE, host_csp
from app.app_platform.lifecycle import ActiveApp, AppNotFound, get_active
from app.app_platform.manifest import AppManifest, ManifestError, load_package
from app.app_platform.store import AppRecord, apps_session
from app.config import settings

MAX_CALLS = 20
OUTPUT_CHARACTERS = 4_000
TRY_TIMEOUT_SECONDS = 400


class CopyServices(MemoryServices):
    """A copy of an app's data with the real network, secrets and account."""

    def __init__(self, manifest: AppManifest, root: Path, *, app: ActiveApp | None, schemas: dict[str, dict]) -> None:
        super().__init__(
            grants=manifest.grants.network, schemas=schemas, read_only=_read_only(manifest),
            has_files=manifest.files is not None, workflows=_workflows(root, manifest), records={}, files={}, mocks=[],
            secrets=manifest.grants.secrets, oauth=manifest.oauth.provider if manifest.oauth else None,
            images=manifest.grants.images)
        self.manifest, self.root, self.app = manifest, root, app
        self.removed: set[str] = set()

    async def load(self) -> None:
        for collection in self.schemas:
            owner, _, name = collection.rpartition(".")
            if owner == "system":
                for record in (await system.query(name, limit=200))["records"]:
                    self.records[(collection, record["key"])] = record
                continue
            slug = owner or (self.app.slug if self.app else None)
            if slug is None:
                continue
            async with apps_session() as session:
                rows = (await session.execute(select(AppRecord).where(
                    AppRecord.app_slug == slug, AppRecord.collection == name))).scalars()
                for row in rows:
                    self.records[(collection, row.record_key)] = {
                        "key": row.record_key, "value": row.value_json, "revision": row.revision,
                        "updated_at": row.updated_at.replace(tzinfo=None).isoformat() + "+00:00"}

    def counts(self) -> dict[str, int]:
        found = {name: 0 for name in self.manifest.collections}
        for collection, _ in self.records:
            if collection in found:
                found[collection] += 1
        return found

    async def call(self, method: str, params: dict[str, Any]) -> Any:
        # The UI's calls; a function's own go through the same copy.
        if method == "files.put":
            return await self.files_write(str(params.get("name")), params.get("data_base64") or "",
                                          params.get("contentType"))
        if method == "files.get":
            found = await self.files_read(str(params.get("name")))
            return None if found is None else {"data_base64": found["data_base64"], "content_type": found["content_type"]}
        if method == "functions.call":
            name = str(params.get("name"))
            if name not in _http_functions(self.manifest):
                raise ValueError(f"Function {name} has no http trigger")
            result = await self.run(name, params.get("input"))
            if not result.ok:
                raise ValueError(result.error)
            return result.output
        if method == "data.query":
            return (await self.data_page(params.get("collection"), params.get("where"), params.get("order"),
                                         params.get("limit")))["records"]
        if method.startswith("data."):
            params = {{"expectedRevision": "expected_revision"}.get(key, key): value for key, value in params.items()
                      if value is not None and key not in {"unlessRevision", "waitSeconds"}}
        return await super().call(method, params)

    async def fetch(self, params: dict[str, Any]) -> dict[str, Any]:
        self.fetched.append(urlsplit(str(params.get("url") or "")).hostname or "")
        return await Services.fetch(self, params)

    async def secrets_get(self, name):
        from app.app_platform.secrets import get_secret
        granted = self._granted_secret(name)
        return await get_secret(self.app.slug, granted) if self.app else None

    async def oauth_token(self, provider):
        from app.app_platform.oauth import token
        return await token(self.manifest.slug, self._granted_provider(provider))

    async def files_list(self, prefix=None):
        self._store()
        listed = {item["name"]: item for item in await super().files_list(prefix)}
        if self.app is not None and self.app.manifest.get("files"):
            for item in await app_files.list_files(self.app.slug, prefix):
                if item["name"] not in self.removed:
                    listed.setdefault(item["name"], item)
        return [listed[name] for name in sorted(listed)]

    async def files_read(self, name):
        found = await super().files_read(name)
        if found is None and name not in self.removed and self.app is not None and self.app.manifest.get("files"):
            real = await app_files.read_file(self.app.slug, name)
            if real is not None:
                return {**real[0], "data_base64": base64.b64encode(real[1]).decode()}
        return found

    async def files_delete(self, name):
        held = await self.files_read(name) is not None
        await super().files_delete(name)
        self.removed.add(name)
        return held

    async def run(self, name: str, input: Any) -> RunResult:
        spec = self.manifest.functions.get(name)
        if spec is None:
            return RunResult("error", error=f"The app has no function {name}")
        if spec.effect == "external":
            return RunResult("error", error=f"{name} changes something outside Cockpit; a try never runs it. "
                                            "Test it with mocked fetch in tests/functions.json")
        return await execute(self.root / spec.file, input=input, trigger="try", services=self,
                             app={"slug": self.manifest.slug, "title": self.manifest.title,
                                  "version": self.manifest.version}, timeout=spec.timeout_seconds)


def tried_digests(root: Path) -> dict[str, str]:
    """Digests of the package's function code and of its whole behavior (functions, UI, manifest grants)."""
    def digest(*folders: str) -> str:
        found = sha256()
        for folder in folders:
            for path in sorted(item for item in (root / folder).rglob("*") if item.is_file()):
                found.update(path.relative_to(root).as_posix().encode() + b"\0" + sha256(path.read_bytes()).digest())
        return found.hexdigest()
    return {"functions": digest("functions"), "package": digest("functions", "ui", "seed")}


def untried(root: Path, record: dict[str, Any] | None, installed: Path | None) -> list[str]:
    """What still has to be tried before this package may be installed, in words for the builder."""
    now = tried_digests(root)
    before = tried_digests(installed) if installed is not None else {}
    if now["package"] == before.get("package"):
        return []
    record = record or {}
    if record.get("package") != now["package"]:
        return ["Try this exact package with app_try first (its functions, UI or seed changed since the last try)"]
    if now["functions"] == before.get("functions"):
        return []
    manifest, _ = load_package(root)
    tried = record.get("functions") or {}
    missing = sorted(name for name, spec in manifest.functions.items() if spec.effect == "none" and name not in tried)
    return [f"Run these functions on real input with app_try: {', '.join(missing)}"] if missing else []


async def try_package(root: Path, *, calls: list[dict[str, Any]], steps: list[dict[str, Any]],
                      device: dict[str, Any] | None = None, target: dict[str, Any] | None = None,
                      files: dict[str, Path] | None = None,
                      screenshots: Path | None = None) -> dict[str, Any]:
    try:
        manifest, schemas = load_package(root)
    except ManifestError as exc:
        return {"ok": False, "problems": [str(exc)]}
    if len(calls) > MAX_CALLS:
        return {"ok": False, "problems": [f"At most {MAX_CALLS} calls at a time"]}
    try:
        test = UiTest.model_validate({"name": "live", "steps": steps or [{"wait": 500}],
                                      **({"device": device} if device else {}), **({"open": target} if target else {})})
    except ValidationError as exc:
        return {"ok": False, "problems": [f"steps are invalid: {exc.errors(include_url=False)}"]}
    try:
        app = await get_active(manifest.slug)
    except AppNotFound:
        app = None
    services = CopyServices(manifest, root, app=app, schemas={**schemas, **await _granted_schemas(manifest)})
    await services.load()
    report: dict[str, Any] = {"ok": True, "problems": [], "records_before": services.counts(), "seed": [], "calls": []}

    for stored, source in (files or {}).items():
        try:
            if source.stat().st_size > app_files.FILE_LIMIT_BYTES:
                raise ValueError("files are at most 25 MiB")
            await services.files_write(stored, base64.b64encode(source.read_bytes()).decode(),
                                       mimetypes.guess_type(source.name)[0])
        except (OSError, ValueError) as exc:
            return {"ok": False, "problems": [f"{stored}: {exc}"]}
    for spec in manifest.seed:
        held = [name for name in spec.collections if services.counts().get(name)]
        if held:
            report["seed"].append({"seed": spec.name, "status": "skipped", "why": f"{', '.join(held)} not empty"})
            continue
        for stored, packaged in spec.files.items():
            await services.files_write(stored, base64.b64encode((root / packaged).read_bytes()).decode(),
                                       mimetypes.guess_type(packaged)[0])
        result = await services.run(spec.function, spec.input)
        report["seed"].append({"seed": spec.name, **_view(result),
                               "records": {name: services.counts()[name] for name in spec.collections}})
        if not result.ok:
            report["problems"].append(f"seed {spec.name} failed: {result.error}")
    for call in calls:
        services.fetched.clear()
        name = str(call.get("function") or "")
        result = await services.run(name, call.get("input"))
        report["calls"].append({"function": name, **_view(result),
                                "requests": {host: services.fetched.count(host) for host in sorted(set(services.fetched))}})
        if not result.ok:
            report["problems"].append(f"{name} failed: {result.error}")

    if screenshots is not None:
        shutil.rmtree(screenshots, ignore_errors=True)
        screenshots.mkdir(parents=True)
    job = {
        "live": True, "playwrightDir": str(settings.app_check_playwright_path), "packageUi": str((root / "ui").resolve()),
        "entry": manifest.ui.entry.removeprefix("ui/"), "sdkFile": str(SDK_FILE), "csp": host_csp(manifest.grants.network),
        "screenshotsDir": str(screenshots) if screenshots else None, "slug": manifest.slug, "title": manifest.title,
        "version": manifest.version, "deviceGrants": list(manifest.grants.device),
        "networkHosts": list(manifest.grants.network),
        "tests": [{"name": "live", "device": device_answers(test), "steps": test.model_dump(exclude_none=True)["steps"],
                   **({"open": test.open.model_dump()} if test.open else {})}],
    }

    async def serve(method: str, params: dict[str, Any]) -> Any:
        if method == "__records":
            return [{"collection": collection, **record} for (collection, _), record in services.records.items()]
        if method == "__files":
            return [item["name"] for item in await services.files_list()]
        if method == "__workflows":
            return services.started
        return await services.call(method, params)

    try:
        ui = (await _run_harness(job, serve=serve, timeout=TRY_TIMEOUT_SECONDS))["tests"][0]
    except (RuntimeError, OSError, json.JSONDecodeError) as exc:
        ui = {"ok": False, "error": str(exc), "problems": []}
    report["ui"] = {key: ui.get(key) for key in ("ok", "error", "problems", "text", "screenshot")}
    if not ui["ok"]:
        report["problems"].append("The UI failed: " + (ui.get("error") or "; ".join(ui.get("problems") or [])))
    report["records_after"], report["workflows_started"] = services.counts(), services.started
    report["ok"] = not report["problems"]
    return report


def _view(result: RunResult) -> dict[str, Any]:
    view = result.view()
    if result.ok:
        text = json.dumps(result.output, ensure_ascii=False)
        if len(text) > OUTPUT_CHARACTERS:
            view["output"] = text[:OUTPUT_CHARACTERS] + "…"
    elif result.traceback:
        view["traceback"] = result.traceback[-1500:]
    return view
