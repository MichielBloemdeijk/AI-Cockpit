"""Apps' secrets, Google connections and external effects (stage 7 of building through Jarvis)."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import sys

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio

from app import app_platform
from app.app_platform import oauth, secrets
from app.app_platform.manifest import ManifestError, load_package
from app.config import settings
from app.main import app
from tests.test_app_functions import clippings

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")

MAIL = '''
def handle(input, cockpit):
    key = cockpit.secrets.get("api_key")
    token = cockpit.oauth.token("google")
    return {"sent_to": input["to"], "key": key, "token": token}
'''
LEAK = '''
def handle(input, cockpit):
    return cockpit.secrets.get("other")
'''


def mail_app():
    """Clippings plus a secret, a Google account and a function that sends mail."""
    def edit(manifest, root: Path):
        (root / "functions" / "send_mail.py").write_text(MAIL, encoding="utf-8")
        (root / "functions" / "leak.py").write_text(LEAK, encoding="utf-8")
        manifest["functions"]["send_mail"] = {"file": "functions/send_mail.py", "effect": "external",
                                              "description": "Send an email."}
        manifest["functions"]["leak"] = {"file": "functions/leak.py"}
        manifest["grants"]["secrets"] = ["api_key"]
        manifest["oauth"] = {"provider": "google", "scopes": ["https://www.googleapis.com/auth/gmail.send"]}
    return clippings(edit)


@pytest_asyncio.fixture
async def google(monkeypatch):
    """A configured Google client and a token endpoint that answers like Google."""
    monkeypatch.setattr(settings, "jarvis_public_url", "https://jarvis.example.ts.net")
    calls: list[dict] = []

    async def post(data):
        calls.append(data)
        if data["grant_type"] == "authorization_code":
            claims = base64.urlsafe_b64encode(json.dumps({"email": "owner@example.com"}).encode()).decode().rstrip("=")
            return {"access_token": "access-1", "expires_in": 3600, "refresh_token": "refresh-1",
                    "scope": "openid email https://www.googleapis.com/auth/gmail.send", "id_token": f"h.{claims}.s"}
        if data["refresh_token"] == "revoked":
            raise oauth.OAuthError("Google refused: invalid_grant")
        return {"access_token": "access-2", "expires_in": 3600}

    monkeypatch.setattr(oauth, "_post", post)
    oauth._access.clear()
    await secrets.set_platform_secret(oauth.CLIENT_ID, "client-id.apps.googleusercontent.com")
    await secrets.set_platform_secret(oauth.CLIENT_SECRET, "client-secret")
    return calls


@windows_only
def test_secrets_are_encrypted_for_this_windows_user() -> None:
    sealed = secrets.encrypt("s3cret value")
    assert b"s3cret" not in sealed and secrets.decrypt(sealed) == "s3cret value"
    with pytest.raises(secrets.SecretError):
        secrets.encrypt("")


@pytest.mark.parametrize("edit, problem", [
    (lambda m: m["grants"].update(secrets=["API Key"]), "Secret names"),
    (lambda m: m.update(oauth={"provider": "google", "scopes": ["https://evil.example/auth"]}), "Google scopes"),
    (lambda m: m.update(oauth={"provider": "dropbox", "scopes": ["https://www.googleapis.com/auth/drive"]}), "provider"),
    (lambda m: m["functions"]["fetch_page"].update(effect="sometimes"), "effect"),
])
def test_the_manifest_declares_secrets_accounts_and_effects_exactly(edit, problem) -> None:
    with pytest.raises(ManifestError, match=problem):
        load_package(clippings(lambda manifest, root: edit(manifest)))


@pytest.mark.asyncio
async def test_package_tests_see_placeholder_secrets_and_tokens_only() -> None:
    from app.app_platform.check import FunctionTest, _run_function_test
    root = mail_app()
    manifest, schemas = load_package(root)
    sends = await _run_function_test(root, manifest, schemas, FunctionTest.model_validate(
        {"name": "sends", "function": "send_mail", "input": {"to": "a@example.com"},
         "expect": {"output": {"sent_to": "a@example.com", "key": "test-api_key", "token": "test-google-access-token"}}}))
    leaks = await _run_function_test(root, manifest, schemas, FunctionTest.model_validate(
        {"name": "ungranted", "function": "leak", "expect": {"error": "no grant for the secret 'other'"}}))
    assert not sends["problems"] and not sends["error"] and not leaks["problems"] and not leaks["error"]


@windows_only
@pytest.mark.asyncio
async def test_an_app_reads_its_secret_and_google_token_and_jarvis_asks_before_sending(google) -> None:
    from tests.test_app_builder import _app_tool

    await app_platform.install_package(mail_app())
    status = await _app_tool("app_status", {"app": "clippings"})
    assert status["access"]["missing"] == ["secret api_key", "google sign-in"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        await client.post("/api/auth/login", json={"password": ""})
        assert (await client.put("/api/app-platform/apps/clippings/secrets/other", json={"value": "x"})).status_code == 404
        assert (await client.put("/api/app-platform/apps/clippings/secrets/api_key",
                                 json={"value": "key-123"})).status_code == 204
        started = (await client.post("/api/app-platform/apps/clippings/oauth/start")).json()["url"]
        assert started.startswith(oauth.AUTHORIZE_URL) and "gmail.send" in started and "access_type=offline" in started
        state = started.split("state=")[1].split("&")[0]
        # Google sends the phone's own browser back, which has no Cockpit session.
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as browser:
            page = await browser.get("/api/app-oauth/callback", params={"state": state.replace("%3D", "="),
                                                                           "code": "code-1"})
            forged = await browser.get("/api/app-oauth/callback", params={"state": "forged", "code": "code-1"})
        assert "owner@example.com" in page.text and "Not connected" in forged.text
        overview = (await client.get("/api/app-platform/access")).json()
    assert overview["google"] == {"client_configured": True, "redirect_error": None,
                                  "redirect_uri": "https://jarvis.example.ts.net/api/app-oauth/callback"}
    [mail] = overview["apps"]
    assert mail["missing"] == [] and mail["oauth"]["connection"]["account"] == "owner@example.com"
    assert mail["external_functions"] == [{"function": "send_mail", "does": "Send an email.", "mode": "ask_first"}]
    assert await secrets.get_secret("clippings", oauth.REFRESH_SECRET) == "refresh-1"

    # Ask first: the first call only describes the action; the confirmation runs exactly that input once.
    asked = await _app_tool("call_app_function", {"app": "clippings", "function": "send_mail",
                                                  "input": {"to": "b@example.com"}})
    assert asked["needs_confirmation"] and asked["ran"] is False and asked["action"]["does"] == "Send an email."
    other = await _app_tool("call_app_function", {"app": "clippings", "function": "send_mail",
                                                  "input": {"to": "evil@example.com"}, "confirmation": asked["confirmation"]})
    assert other["needs_confirmation"]  # a different input needs its own yes
    sent = await _app_tool("call_app_function", {"app": "clippings", "function": "send_mail",
                                                 "input": {"to": "b@example.com"}, "confirmation": asked["confirmation"]})
    assert sent["output"] == {"sent_to": "b@example.com", "key": "key-123", "token": "access-1"}
    again = await _app_tool("call_app_function", {"app": "clippings", "function": "send_mail",
                                                  "input": {"to": "b@example.com"}, "confirmation": asked["confirmation"]})
    assert again["needs_confirmation"]  # used once

    # A schedule can't ask: it runs an external function only when allowed.
    blocked = await app_platform.run_function("clippings", "send_mail", {"to": "c@example.com"}, trigger="schedule")
    assert not blocked.ok and "external effect" in blocked.error
    from app.app_platform.effects import set_mode
    await set_mode(await app_platform.get_active("clippings"), "send_mail", "allow")
    assert (await app_platform.run_function("clippings", "send_mail", {"to": "c@example.com"}, trigger="schedule")).ok
    await set_mode(await app_platform.get_active("clippings"), "send_mail", "disabled")
    refused = await _app_tool("call_app_function", {"app": "clippings", "function": "send_mail", "input": {"to": "d"}})
    assert "disabled" in refused["error"]

    # A refused refresh token asks the owner to sign in again.
    oauth._access.clear()
    await secrets.set_secret("clippings", oauth.REFRESH_SECRET, "revoked")
    with pytest.raises(oauth.OAuthError, match="connects it again"):
        await oauth.token("clippings", "google")
    assert (await oauth.connection("clippings"))["status"] == "needs_sign_in"

    # Uninstalling forgets its secrets and connection.
    await app_platform.uninstall("clippings")
    assert await secrets.secret_names("clippings") == set() and await oauth.connection("clippings") is None
