"""Generated pictures for apps: cockpit.images.generate (plan 23)."""
from __future__ import annotations

import io
from pathlib import Path

import httpx
from PIL import Image
import pytest
from sqlalchemy import select

from app import app_platform
from app.app_platform import images
from app.app_platform.function_host import MemoryServices, execute
from app.app_platform.store import AppImageGeneration, apps_session
from app.config import settings
from tests.test_app_functions import clippings, without_builtin_apps  # noqa: F401

MAKE = ("def handle(input, cockpit):\n"
        "    return cockpit.images.generate(input['name'], input['prompt'], style=input.get('style', 'product'))\n")


def _png(size: int = 1024) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (size, size), (200, 120, 40)).save(out, "PNG")
    return out.getvalue()


async def _run(tmp_path: Path, input: dict, *, images_grant: bool, has_files: bool = True):
    file = tmp_path / "functions" / "make.py"
    file.parent.mkdir(exist_ok=True)
    file.write_text(MAKE, encoding="utf-8")
    services = MemoryServices(grants=[], schemas={}, has_files=has_files, records={}, files={}, mocks=[],
                              images=images_grant)
    return await execute(file, input=input, app={"slug": "probe"}, trigger="test", timeout=20,
                         services=services), services


@pytest.mark.asyncio
async def test_checks_and_tests_get_a_placeholder_and_need_the_grant(tmp_path: Path) -> None:
    result, services = await _run(tmp_path, {"name": "images/kroket.jpg", "prompt": "two Dutch kroketten"},
                                  images_grant=True)
    assert result.ok, result.error
    assert result.output["model"] == "placeholder"
    data, content_type = services.files["images/kroket.jpg"]
    assert content_type == "image/jpeg" and Image.open(io.BytesIO(data)).size == (512, 512)
    assert services.generated == [{"name": "images/kroket.jpg", "prompt": "two Dutch kroketten", "style": "product"}]

    refused = {
        (False, "images/a.jpg", "x", "product"): "no grant to generate pictures",
        (True, "images/a.png", "x", "product"): "name ending in .jpg",
        (True, "images/a.jpg", " ", "product"): "Describe the picture",
        (True, "images/a.jpg", "x", "cartoon"): "Unknown style",
        (True, "../a.jpg", "x", "product"): "",
    }
    for (grant, name, prompt, style), message in refused.items():
        result, _ = await _run(tmp_path, {"name": name, "prompt": prompt, "style": style}, images_grant=grant)
        assert result.status == "error" and message in result.error, (name, result.error)
    no_store, _ = await _run(tmp_path, {"name": "a.jpg", "prompt": "x"}, images_grant=True, has_files=False)
    assert no_store.status == "error" and "file store" in no_store.error


@pytest.mark.asyncio
async def test_installed_apps_get_a_stored_picture_within_a_daily_limit(monkeypatch) -> None:
    calls: list[str] = []

    async def model(prompt):
        calls.append(prompt)
        return _png(), {"output_tokens": 196}

    monkeypatch.setattr(images, "_call_model", model)
    monkeypatch.setattr(settings, "app_image_daily_limit", 2)

    def edit(manifest, root):
        (root / "functions" / "make.py").write_text(MAKE, encoding="utf-8")
        manifest["functions"]["make"] = {"file": "functions/make.py", "trigger": {"http": "POST"},
                                         "description": "Generate a picture."}
        manifest["grants"]["images"] = True

    await app_platform.install_package(clippings(edit))
    try:
        result = await app_platform.run_function("clippings", "make", {"name": "pics/a.jpg", "prompt": "a banana."})
        assert result.ok, result.error
        assert calls == [f"a banana. {images.STYLES['product']}"]
        from app.app_platform.files import read_file
        found = await read_file("clippings", "pics/a.jpg")
        assert found[0]["content_type"] == "image/jpeg"
        assert Image.open(io.BytesIO(found[1])).size == (512, 512)
        async with apps_session() as session:
            row = (await session.execute(select(AppImageGeneration))).scalar_one()
        assert (row.app_slug, row.name, row.output_tokens, row.model) == (
            "clippings", "pics/a.jpg", 196, settings.app_image_model)
        assert row.cost_usd == pytest.approx(196 * 30 / 1_000_000, abs=1e-5)

        plain = await app_platform.run_function("clippings", "make", {"name": "pics/b.jpg", "prompt": "x", "style": "plain"})
        assert plain.ok and calls[-1] == "x."
        limited = await app_platform.run_function("clippings", "make", {"name": "pics/c.jpg", "prompt": "y"})
        assert limited.status == "error" and "daily limit" in limited.error
        assert len(calls) == 2
    finally:
        await app_platform.uninstall("clippings")


@pytest.mark.asyncio
async def test_the_model_call_uses_the_backend_key_and_reports_refusals(monkeypatch) -> None:
    import base64
    seen: list[httpx.Request] = []
    answers = [httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_png()).decode()}],
                                         "usage": {"output_tokens": 196}}),
               httpx.Response(400, json={"error": {"message": "Your request was rejected"}})]

    def handler(request):
        seen.append(request)
        return answers.pop(0)

    real = httpx.AsyncClient
    monkeypatch.setattr(images.httpx, "AsyncClient", lambda timeout: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(settings, "openai_api_key", "sk-test-images")
    data, usage = await images._call_model("a pear")
    assert data == _png() and usage == {"output_tokens": 196}
    assert seen[0].headers["authorization"] == "Bearer sk-test-images"
    assert seen[0].url.path.endswith("/images/generations")
    body = seen[0].read().decode()
    assert settings.app_image_model in body and '"quality":"low"' in body.replace(" ", "")
    with pytest.raises(images.ImageError, match="refused \\(400\\): Your request was rejected"):
        await images._call_model("a pear")
    monkeypatch.setattr(settings, "openai_api_key", "")
    with pytest.raises(images.ImageError, match="no OpenAI key"):
        await images._call_model("a pear")
