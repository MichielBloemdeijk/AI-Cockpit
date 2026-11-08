"""Account connections for apps, so no app writes its own OAuth flow. Google comes first.

The owner creates a Google Cloud OAuth client once and enters its ID and secret
in Settings (platform secrets). An app's manifest declares `oauth: {provider,
scopes}`; the owner connects it from Settings, approves in the browser, and the
callback on the Tailscale host stores the refresh token as that app's secret.
Functions call `cockpit.oauth.token("google")` for a fresh access token. A
refused refresh token marks the connection `needs_sign_in`.
"""
from __future__ import annotations

import base64
import json
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from app.app_platform.secrets import delete_secret, get_platform_secret, get_secret, set_secret
from app.app_platform.store import AppConnection, apps_session, utc_now
from app.config import settings

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CALLBACK_PATH = "/api/app-oauth/callback"
CLIENT_ID, CLIENT_SECRET = "google_client_id", "google_client_secret"
REFRESH_SECRET = "_oauth_google_refresh"  # app secret names are lowercase identifiers, so this can't collide
STATE_SECONDS = 900
# Who signed in, shown in Settings.
IDENTITY_SCOPES = ("openid", "email")
_access: dict[str, tuple[str, float]] = {}


class OAuthError(ValueError):
    """The connection cannot be made or used."""


def redirect_uri() -> str:
    if not settings.jarvis_public_url:
        raise OAuthError("JARVIS_PUBLIC_URL is not set, so Google has nowhere to send the owner back to")
    return settings.jarvis_public_url.rstrip("/") + CALLBACK_PATH


def _states() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.session_secret_key, salt="app-oauth")


async def _client() -> tuple[str, str]:
    client_id, secret = await get_platform_secret(CLIENT_ID), await get_platform_secret(CLIENT_SECRET)
    if not client_id or not secret:
        raise OAuthError("The Google OAuth client is not set up; enter its client ID and secret in Settings")
    return client_id, secret


async def client_configured() -> bool:
    return bool(await get_platform_secret(CLIENT_ID) and await get_platform_secret(CLIENT_SECRET))


async def authorize_url(slug: str, scopes: list[str]) -> str:
    """Where the owner approves the app's access; the signed state brings the answer back to this app."""
    client_id, _ = await _client()
    return AUTHORIZE_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri(), "response_type": "code",
        "scope": " ".join([*IDENTITY_SCOPES, *scopes]), "access_type": "offline", "prompt": "consent",
        "include_granted_scopes": "true", "state": _states().dumps({"app": slug}),
    })


def app_from_state(state: str) -> str:
    try:
        return str(_states().loads(state, max_age=STATE_SECONDS)["app"])
    except (BadSignature, SignatureExpired, KeyError, TypeError) as exc:
        raise OAuthError("The sign-in link expired or is not valid; start it again from Settings") from exc


def _email(id_token: str | None) -> str:
    """The account's address from Google's ID token, received directly from Google over TLS."""
    try:
        payload = (id_token or "").split(".")[1]
        return str(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("email") or "")
    except (IndexError, ValueError):
        return ""


async def _post(data: dict[str, str]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(TOKEN_URL, data=data)
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if response.status_code != 200:
        raise OAuthError(f"Google refused: {body.get('error_description') or body.get('error') or response.status_code}")
    return body


async def complete(slug: str, code: str) -> dict[str, Any]:
    """Exchange the approval for tokens and keep the refresh token as the app's secret."""
    client_id, secret = await _client()
    tokens = await _post({"code": code, "client_id": client_id, "client_secret": secret,
                          "redirect_uri": redirect_uri(), "grant_type": "authorization_code"})
    if not tokens.get("refresh_token"):
        raise OAuthError("Google sent no refresh token; remove the app's access in your Google account and connect again")
    await set_secret(slug, REFRESH_SECRET, tokens["refresh_token"])
    _access[slug] = (tokens["access_token"], time.monotonic() + int(tokens.get("expires_in", 3600)) - 60)
    connection = {"account": _email(tokens.get("id_token")), "scopes": str(tokens.get("scope") or "").split(),
                  "status": "connected"}
    async with apps_session() as session:
        row = await session.get(AppConnection, (slug, "google"))
        if row is None:
            session.add(AppConnection(app_slug=slug, provider="google", **connection))
        else:
            row.account, row.scopes, row.status, row.updated_at = (connection["account"], connection["scopes"],
                                                                    "connected", utc_now())
    return connection


async def token(slug: str, provider: str) -> str:
    """A fresh access token for the app's connected account."""
    if provider != "google":
        raise OAuthError(f"Unknown OAuth provider {provider!r}; only google is supported")
    cached = _access.get(slug)
    if cached and cached[1] > time.monotonic():
        return cached[0]
    refresh = await get_secret(slug, REFRESH_SECRET)
    if refresh is None:
        raise OAuthError("The app is not connected to a Google account; the owner connects it in Settings")
    client_id, secret = await _client()
    try:
        tokens = await _post({"refresh_token": refresh, "client_id": client_id, "client_secret": secret,
                              "grant_type": "refresh_token"})
    except OAuthError as exc:
        if "invalid_grant" in str(exc) or "expired or revoked" in str(exc).casefold():
            await _mark(slug, "needs_sign_in")
            raise OAuthError("Google no longer accepts the app's sign-in; the owner connects it again in Settings") from exc
        raise
    _access[slug] = (tokens["access_token"], time.monotonic() + int(tokens.get("expires_in", 3600)) - 60)
    return tokens["access_token"]


async def _mark(slug: str, status: str) -> None:
    async with apps_session() as session:
        row = await session.get(AppConnection, (slug, "google"))
        if row is not None:
            row.status, row.updated_at = status, utc_now()


async def disconnect(slug: str) -> None:
    """Revoke the app's access at Google (best effort) and forget it here."""
    refresh = await get_secret(slug, REFRESH_SECRET)
    if refresh:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(REVOKE_URL, data={"token": refresh})
        except httpx.HTTPError:
            pass  # forgotten here either way; the owner can also remove it in their Google account
    await delete_secret(slug, REFRESH_SECRET)
    _access.pop(slug, None)
    async with apps_session() as session:
        row = await session.get(AppConnection, (slug, "google"))
        if row is not None:
            await session.delete(row)


async def connection(slug: str) -> dict[str, Any] | None:
    async with apps_session() as session:
        row = await session.get(AppConnection, (slug, "google"))
    return None if row is None else {"provider": "google", "account": row.account, "scopes": row.scopes,
                                     "status": row.status}
