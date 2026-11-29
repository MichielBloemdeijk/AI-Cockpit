"""Generated images for apps (plan 23): `cockpit.images.generate` in an app function.

An app with `"grants": {"images": true}` may ask for a picture from a prompt. The
platform calls the image model with the backend's OpenAI key (the app never sees
it), downsizes the result to a JPEG in the app's file store and records the call,
so cost stays visible and a per-app daily limit stops a runaway loop. Package
checks and `app_try` get a placeholder instead (`placeholder`), so they cost
nothing.
"""
from __future__ import annotations

import base64
from datetime import timedelta
import io
from typing import Any

import httpx
from PIL import Image
from sqlalchemy import func, select

from app.app_platform import files as app_files
from app.app_platform.lifecycle import get_active
from app.app_platform.store import AppImageGeneration, apps_session, utc_now
from app.config import settings

PROMPT_LIMIT = 2_000
SIZES = (256, 512, 1024)
# Image output price of the gpt-image-2.x models ($ per output token), for the usage record only.
OUTPUT_PRICE = 30 / 1_000_000
STYLES = {
    # The look of a Dutch supermarket webshop (the owner's choice for food pictures).
    "product": ("Product photo for a Dutch supermarket webshop: the subject alone, centred, on a pure white "
                "background, soft even studio light, slight top-down three-quarter angle, realistic, appetising, "
                "sharp. No text, no logos, no brand names, no hands, no props or table."),
    "plain": "",
}


class ImageError(ValueError):
    """The picture could not be made: no grant, bad input, the daily limit, or the image service failed."""


def check_request(name: Any, prompt: Any, style: Any, size: Any) -> tuple[str, str, str, int]:
    name, prompt, style = str(name or ""), str(prompt or "").strip(), str(style or "product")
    if not prompt:
        raise ImageError("Describe the picture in prompt")
    if len(prompt) > PROMPT_LIMIT:
        raise ImageError(f"The prompt is longer than {PROMPT_LIMIT} characters")
    if style not in STYLES:
        raise ImageError(f"Unknown style {style!r}; use one of {', '.join(STYLES)}")
    if not name.lower().endswith((".jpg", ".jpeg")):
        raise ImageError("The image is a JPEG: give a name ending in .jpg")
    app_files.check_name(name)
    try:
        size = int(size or 512)
    except (TypeError, ValueError):
        size = 0
    if size not in SIZES:
        raise ImageError(f"size is one of {', '.join(map(str, SIZES))}")
    return name, prompt, style, size


def full_prompt(prompt: str, style: str) -> str:
    return f"{prompt.rstrip('. ')}. {STYLES[style]}".strip()


def jpeg(data: bytes, size: int) -> bytes:
    image = Image.open(io.BytesIO(data)).convert("RGB")
    if image.width != size or image.height != size:
        image = image.resize((size, size), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=82, optimize=True)
    return out.getvalue()


def placeholder(size: int) -> bytes:
    """A plain grey square: what tests and app_try get instead of a real picture."""
    out = io.BytesIO()
    Image.new("RGB", (size, size), (225, 225, 225)).save(out, "JPEG", quality=70)
    return out.getvalue()


async def generated_today(slug: str) -> int:
    since = utc_now() - timedelta(days=1)
    async with apps_session() as session:
        return int((await session.execute(select(func.count()).select_from(AppImageGeneration).where(
            AppImageGeneration.app_slug == slug, AppImageGeneration.created_at >= since))).scalar_one())


async def _call_model(prompt: str) -> tuple[bytes, dict[str, Any]]:
    if not settings.openai_api_key.strip():
        raise ImageError("Image generation is not set up: the backend has no OpenAI key")
    body = {"model": settings.app_image_model, "prompt": prompt, "size": "1024x1024",
            "quality": settings.app_image_quality, "n": 1, "output_format": "jpeg", "output_compression": 90}
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(f"{settings.openai_live_base_url.rstrip('/')}/images/generations", json=body,
                                         headers={"Authorization": f"Bearer {settings.openai_api_key}"})
    except httpx.HTTPError as exc:
        raise ImageError(f"The image service could not be reached: {type(exc).__name__}") from exc
    if response.status_code >= 400:
        try:
            reason = response.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            reason = response.text
        raise ImageError(f"The image service refused ({response.status_code}): {str(reason)[:300]}")
    found = response.json()
    try:
        data = base64.b64decode(found["data"][0]["b64_json"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ImageError("The image service returned no picture") from exc
    return data, found.get("usage") or {}


async def generate(slug: str, *, name: Any, prompt: Any, style: Any = "product", size: Any = 512) -> dict[str, Any]:
    """Make a picture for an app and store it as `name` in its files."""
    name, prompt, style, size = check_request(name, prompt, style, size)
    if not (await get_active(slug)).manifest.get("files"):
        raise ImageError("The app has no file store for the picture; declare \"files\" in its manifest")
    limit = settings.app_image_daily_limit
    if await generated_today(slug) >= limit:
        raise ImageError(f"The app made {limit} pictures in the last 24 hours, its daily limit; try again later")
    data, usage = await _call_model(full_prompt(prompt, style))
    stored = await app_files.put_file(slug, name, jpeg(data, size), "image/jpeg")
    tokens = int(usage.get("output_tokens") or 0)
    async with apps_session() as session:
        session.add(AppImageGeneration(app_slug=slug, name=name, prompt=prompt[:PROMPT_LIMIT], style=style,
                                       model=settings.app_image_model, quality=settings.app_image_quality,
                                       output_tokens=tokens, cost_usd=round(tokens * OUTPUT_PRICE, 5)))
    return {"name": stored["name"], "size": stored["size"], "content_type": "image/jpeg",
            "model": settings.app_image_model}
