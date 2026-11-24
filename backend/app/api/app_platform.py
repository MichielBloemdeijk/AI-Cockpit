"""HTTP surface of the app platform: listing, uninstall, app data and UI hosting.

Install, rollback, status and reset belong to Jarvis's tools, which call the
platform in-process."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from app import app_platform
from app.services.auth import authorization_scheme, require_auth
from app.services.jarvis.devices import require_jarvis_auth

router = APIRouter(prefix="/api/app-platform", tags=["app-platform"])
host_router = APIRouter(prefix="/api/app-host", tags=["app-platform"])

def host_headers(manifest: dict[str, Any]) -> dict[str, str]:
    return {"Content-Security-Policy": app_platform.host_csp((manifest.get("grants") or {}).get("network") or []),
            "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600"}


class ErrorReport(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    detail: str = Field(default="", max_length=4000)


class ViewReport(BaseModel):
    collection: str = Field(min_length=1, max_length=48)
    key: str = Field(min_length=1, max_length=128)


class PutRecordRequest(BaseModel):
    value: Any
    expected_revision: int | None = Field(default=None, ge=0)


def _not_found(exc: Exception) -> HTTPException:
    return HTTPException(404, f"Not found: {exc}")


async def app_data_access(slug: str, request: Request) -> None:
    """App tokens reach only their own app; owner and device sessions reach every app."""
    if authorization_scheme(request) == app_platform.TOKEN_SCHEME:
        token = request.headers.get("authorization", "").split(maxsplit=1)[-1]
        token_app = app_platform.verify_token(token)
        if token_app is None:
            raise HTTPException(401, "App token is invalid or expired")
        if token_app != slug:
            raise HTTPException(403, "App token is scoped to another app")
        return
    await require_jarvis_auth(request)


@router.get("/apps", dependencies=[Depends(require_jarvis_auth)])
async def list_installed_apps() -> list[dict[str, Any]]:
    return [app.summary() for app in await app_platform.list_apps()]


@router.delete("/apps/{slug}", dependencies=[Depends(require_auth)])
async def uninstall_app(slug: str) -> dict[str, bool]:
    try:
        await app_platform.uninstall(slug)
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    return {"uninstalled": True}


@router.post("/apps/{slug}/errors", dependencies=[Depends(app_data_access)], status_code=204)
async def report_app_error(slug: str, body: ErrorReport) -> None:
    try:
        await app_platform.record_error(slug, body.message, body.detail)
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc


@router.post("/apps/{slug}/views", dependencies=[Depends(app_data_access)], status_code=204)
async def report_app_view(slug: str, body: ViewReport) -> None:
    """The app is showing this record; Jarvis resolves "this one" to the latest view."""
    try:
        await app_platform.record_view(slug, body.collection, body.key)
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except app_platform.RecordError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.post("/apps/{slug}/session", dependencies=[Depends(require_jarvis_auth)])
async def open_app_session(slug: str) -> dict[str, Any]:
    """What the Cockpit page needs to host an app: its active version, entry and a scoped token."""
    try:
        app = await app_platform.get_active(slug)
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    entry = app.manifest["ui"]["entry"].removeprefix("ui/")
    return {
        **app.summary(),
        "token": app_platform.issue_token(slug),
        "frame_url": f"/api/app-host/{slug}/{app.version}/{entry}",
    }


def _record_error(exc: app_platform.RecordError) -> HTTPException:
    return HTTPException(409 if isinstance(exc, app_platform.RevisionConflict) else 422, str(exc))


@router.get("/data/{slug}/{collection}", dependencies=[Depends(app_data_access)])
async def query_app_records(
    slug: str,
    collection: str,
    where: str | None = Query(default=None, max_length=2000, description="JSON object of field filters: a value or a range"),
    order: str | None = Query(default=None, max_length=80),
    # More than 200 returns the first 200, as in the package check and functions.
    limit: int = Query(default=50, ge=1),
    cursor: str | None = Query(default=None, max_length=4000, description="The previous page's cursor"),
) -> dict[str, Any]:
    try:
        filters = json.loads(where) if where else None
        if filters is not None and not isinstance(filters, dict):
            raise app_platform.RecordError("where must be a JSON object")
        return await app_platform.query_page(slug, collection, where=filters, order=order, limit=limit, cursor=cursor)
    except json.JSONDecodeError as exc:
        raise HTTPException(422, "where must be valid JSON") from exc
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except app_platform.RecordError as exc:
        raise _record_error(exc) from exc


@router.get("/data/{slug}/{collection}/{key}", dependencies=[Depends(app_data_access)])
async def get_app_record(
    slug: str,
    collection: str,
    key: str,
    unless_revision: int | None = Query(default=None, ge=0, description="Answer `unchanged` while the record has this revision"),
    wait_seconds: float = Query(default=0, ge=0, le=5, description="How long to hold an `unchanged` answer"),
) -> dict[str, Any]:
    try:
        record = (await app_platform.get_record(slug, collection, key) if unless_revision is None
                  else await app_platform.watch_record(slug, collection, key, revision=unless_revision, wait_seconds=wait_seconds))
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except app_platform.RecordError as exc:
        raise _record_error(exc) from exc
    if record is None:
        raise HTTPException(404, "Record not found")
    return record


@router.put("/data/{slug}/{collection}/{key}", dependencies=[Depends(app_data_access)])
async def put_app_record(slug: str, collection: str, key: str, body: PutRecordRequest) -> dict[str, Any]:
    try:
        return await app_platform.put_record(slug, collection, key, body.value,
                                             expected_revision=body.expected_revision)
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except app_platform.RecordError as exc:
        raise _record_error(exc) from exc


@router.delete("/data/{slug}/{collection}/{key}", dependencies=[Depends(app_data_access)])
async def delete_app_record(slug: str, collection: str, key: str,
                            expected_revision: int | None = Query(default=None, ge=1)) -> dict[str, bool]:
    try:
        deleted = await app_platform.delete_record(slug, collection, key, expected_revision=expected_revision)
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except app_platform.RecordError as exc:
        raise _record_error(exc) from exc
    return {"deleted": deleted}


class CallRequest(BaseModel):
    input: Any = None


@router.post("/functions/{slug}/{name}", dependencies=[Depends(app_data_access)])
async def call_app_function(slug: str, name: str, body: CallRequest, request: Request) -> dict[str, Any]:
    """Run a function. An app's own UI may call only its functions with an http trigger."""
    try:
        app = await app_platform.get_active(slug)
        spec = (app.manifest.get("functions") or {}).get(name)
        if spec is None:
            raise HTTPException(404, f"{app.title} has no function {name}")
        if (authorization_scheme(request) == app_platform.TOKEN_SCHEME
                and "http" not in (spec.get("trigger") or {})):
            raise HTTPException(403, f"Function {name} has no http trigger, so the app's UI cannot call it")
        return (await app_platform.run_function(slug, name, body.input, trigger="call")).view()
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc


class WorkflowStartRequest(BaseModel):
    goal: str = Field(min_length=1, max_length=4000)
    # Chosen by the caller per start; a retry with the same key returns the same task.
    request_key: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.:-]+$")


@router.post("/workflows/{slug}/{workflow}", dependencies=[Depends(app_data_access)])
async def start_app_workflow(slug: str, workflow: str, body: WorkflowStartRequest) -> dict[str, Any]:
    """An app starts one of its own workflows (a paid agent task) from its UI."""
    from app.services.app_workflows import start_app_workflow as start

    try:
        return await start(slug, workflow, body.goal, request_key=f"ui:{body.request_key}")
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


FILE_HEADERS = {
    # Stored files are the app's data, never pages of Cockpit's own origin.
    "Content-Security-Policy": "sandbox",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, no-store",
}


def _file_error(exc: Exception) -> HTTPException:
    return HTTPException(422, str(exc))


@router.get("/files/{slug}", dependencies=[Depends(app_data_access)])
async def list_app_files(slug: str, prefix: str | None = Query(default=None, max_length=200)) -> dict[str, Any]:
    try:
        return {"files": await app_platform.list_files(slug, prefix)}
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except app_platform.FileError as exc:
        raise _file_error(exc) from exc


@router.put("/files/{slug}/{name:path}", dependencies=[Depends(app_data_access)])
async def put_app_file(slug: str, name: str, request: Request) -> dict[str, Any]:
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > app_platform.files.FILE_LIMIT_BYTES:
            raise HTTPException(413, "Files are at most 25 MiB")
    try:
        return await app_platform.put_file(slug, name, bytes(data), request.headers.get("content-type"))
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except app_platform.FileError as exc:
        raise _file_error(exc) from exc


@router.get("/files/{slug}/{name:path}", dependencies=[Depends(app_data_access)])
async def get_app_file(slug: str, name: str) -> FileResponse:
    try:
        found = await app_platform.get_file(slug, name)
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except app_platform.FileError as exc:
        raise _file_error(exc) from exc
    if found is None:
        raise HTTPException(404, "File not found")
    meta, path = found
    return FileResponse(path, media_type=meta["content_type"], filename=Path(meta["name"]).name,
                        content_disposition_type="attachment", headers=FILE_HEADERS)


@router.delete("/files/{slug}/{name:path}", dependencies=[Depends(app_data_access)])
async def delete_app_file(slug: str, name: str) -> dict[str, bool]:
    try:
        return {"deleted": await app_platform.delete_file(slug, name)}
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    except app_platform.FileError as exc:
        raise _file_error(exc) from exc


@host_router.get("/_sdk/cockpit-app.js")
async def app_sdk() -> FileResponse:
    return FileResponse(app_platform.SDK_FILE, media_type="text/javascript", headers={"X-Content-Type-Options": "nosniff",
                                                                          "Cache-Control": "no-cache"})


@host_router.get("/{slug}/{version}/{path:path}")
async def app_ui_file(slug: str, version: int, path: str) -> FileResponse:
    """Static UI files of an installed version. Bundles hold no secrets; data needs a token."""
    try:
        file, manifest = await app_platform.package_file(slug, version, path or "index.html")
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc
    return FileResponse(file, headers=host_headers(manifest))


# --- what apps need from the owner: secrets, account connections, permissions ---

oauth_router = APIRouter(prefix="/api/app-oauth", tags=["app-platform"])


class SecretValue(BaseModel):
    value: str = Field(min_length=1, max_length=16_000)


class GoogleClient(BaseModel):
    client_id: str = Field(min_length=10, max_length=300)
    client_secret: str = Field(min_length=6, max_length=300)


class PermissionMode(BaseModel):
    mode: str = Field(pattern=r"^(allow|ask_first|disabled)$")


async def _app(slug: str) -> app_platform.ActiveApp:
    try:
        return await app_platform.get_active(slug)
    except app_platform.AppNotFound as exc:
        raise _not_found(exc) from exc


@router.get("/access", dependencies=[Depends(require_jarvis_auth)])
async def app_access_overview() -> dict[str, Any]:
    """Every app that needs a secret, a sign-in or a permission, and the Google client they share."""
    from app.app_platform.access import app_access
    from app.app_platform import oauth
    try:
        redirect, redirect_error = oauth.redirect_uri(), None
    except oauth.OAuthError as exc:
        redirect, redirect_error = None, str(exc)
    apps = []
    for app in await app_platform.list_apps():
        access = await app_access(app)
        if access is not None:
            apps.append({"slug": app.slug, "title": app.title, **access})
    return {"google": {"client_configured": await oauth.client_configured(), "redirect_uri": redirect,
                       "redirect_error": redirect_error}, "apps": apps, "browser_sites": await _browser_sites()}


async def _browser_sites() -> list[dict[str, Any]]:
    """Sites where a worker's browser submits without asking (plan 18)."""
    from sqlalchemy import select
    from app.db.session import session_scope
    from app.db.tables import BrowserSite
    async with session_scope() as session:
        rows = (await session.execute(select(BrowserSite).order_by(BrowserSite.site))).scalars().all()
        return [{"site": row.site, "allowed_at": row.allowed_at} for row in rows]


@router.delete("/browser-sites/{site}", dependencies=[Depends(require_jarvis_auth)], status_code=204)
async def remove_browser_site(site: str) -> None:
    from app.db.session import session_scope
    from app.db.tables import BrowserSite
    async with session_scope() as session:
        row = await session.get(BrowserSite, site.casefold())
        if row is not None:
            await session.delete(row)


@router.put("/google-client", dependencies=[Depends(require_jarvis_auth)], status_code=204)
async def set_google_client(body: GoogleClient) -> None:
    from app.app_platform.oauth import CLIENT_ID, CLIENT_SECRET
    from app.app_platform.secrets import set_platform_secret
    await set_platform_secret(CLIENT_ID, body.client_id.strip())
    await set_platform_secret(CLIENT_SECRET, body.client_secret.strip())


@router.put("/apps/{slug}/secrets/{name}", dependencies=[Depends(require_jarvis_auth)], status_code=204)
async def set_app_secret(slug: str, name: str, body: SecretValue) -> None:
    from app.app_platform.secrets import set_secret
    app = await _app(slug)
    if name not in ((app.manifest.get("grants") or {}).get("secrets") or []):
        raise HTTPException(404, f"{app.title} declares no secret {name}")
    await set_secret(slug, name, body.value)


@router.delete("/apps/{slug}/secrets/{name}", dependencies=[Depends(require_jarvis_auth)], status_code=204)
async def delete_app_secret(slug: str, name: str) -> None:
    from app.app_platform.secrets import delete_secret
    await _app(slug)
    await delete_secret(slug, name)


@router.put("/apps/{slug}/permissions/{function}", dependencies=[Depends(require_jarvis_auth)], status_code=204)
async def set_app_permission(slug: str, function: str, body: PermissionMode) -> None:
    from app.app_platform.effects import set_mode
    try:
        await set_mode(await _app(slug), function, body.mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/apps/{slug}/oauth/start", dependencies=[Depends(require_jarvis_auth)])
async def start_app_oauth(slug: str) -> dict[str, str]:
    """The link where the owner approves the app's access; opened in a real browser, not a WebView."""
    from app.app_platform import oauth
    app = await _app(slug)
    spec = app.manifest.get("oauth")
    if not spec:
        raise HTTPException(404, f"{app.title} connects to no account")
    try:
        return {"url": await oauth.authorize_url(slug, spec["scopes"])}
    except oauth.OAuthError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.delete("/apps/{slug}/oauth", dependencies=[Depends(require_jarvis_auth)], status_code=204)
async def disconnect_app_oauth(slug: str) -> None:
    from app.app_platform.oauth import disconnect
    await _app(slug)
    await disconnect(slug)


@oauth_router.get("/callback")
async def app_oauth_callback(state: str = "", code: str = "", error: str = "") -> HTMLResponse:
    """Google sends the owner's browser here. No session is needed: the phone's browser may have none;
    the signed state names the app and the code is worthless without the client secret."""
    from html import escape
    from app.app_platform import oauth
    try:
        slug = oauth.app_from_state(state)
        if error or not code:
            raise oauth.OAuthError(f"Google did not grant access ({error or 'no code'})")
        app = await _app(slug)
        connected = await oauth.complete(slug, code)
        title, text = "Connected", f"{app.title} now acts for {connected['account'] or 'your Google account'}."
    except (oauth.OAuthError, HTTPException) as exc:
        title, text = "Not connected", str(getattr(exc, "detail", exc))
    return HTMLResponse(f"<!doctype html><meta name=viewport content='width=device-width'><title>{title}</title>"
                        f"<body style='font-family:system-ui;padding:2rem'><h1>{escape(title)}</h1>"
                        f"<p>{escape(text)}</p><p>You can close this tab.</p>")
