"""Secrets for apps: API keys, passwords and OAuth tokens, encrypted with Windows DPAPI.

A value is encrypted for the current Windows user and stored in `apps.db`; there
is no key to manage. An app reads only the secrets its manifest grants
(`grants.secrets`) through the function host, never through its UI, a task or a
model prompt. The owner sets, replaces and deletes them in Settings. Platform
secrets (the Google OAuth client) belong to no app.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys

from sqlalchemy import delete, select

from app.app_platform.store import AppSecret, PlatformSecret, apps_session, utc_now

MAX_SECRET_BYTES = 16 * 1024


class SecretError(ValueError):
    """The secret cannot be stored or read."""


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    if sys.platform != "win32":
        raise SecretError("Secrets are encrypted with Windows DPAPI and need Windows")
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    source = _Blob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    target = _Blob()
    call = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    # No UI, no extra entropy: bound to this Windows user on this machine.
    if not call(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(target)):
        raise SecretError("Windows could not " + ("encrypt" if protect else "decrypt") + " the secret")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel32.LocalFree(target.data)


def encrypt(value: str) -> bytes:
    data = value.encode("utf-8")
    if not value or len(data) > MAX_SECRET_BYTES:
        raise SecretError("A secret is between 1 byte and 16 KiB")
    return _dpapi(data, protect=True)


def decrypt(value: bytes) -> str:
    return _dpapi(value, protect=False).decode("utf-8")


async def set_secret(slug: str, name: str, value: str) -> None:
    encrypted = encrypt(value)
    async with apps_session() as session:
        row = await session.get(AppSecret, (slug, name))
        if row is None:
            session.add(AppSecret(app_slug=slug, name=name, value=encrypted))
        else:
            row.value, row.updated_at = encrypted, utc_now()


async def get_secret(slug: str, name: str) -> str | None:
    async with apps_session() as session:
        row = await session.get(AppSecret, (slug, name))
    return None if row is None else decrypt(row.value)


async def delete_secret(slug: str, name: str) -> bool:
    async with apps_session() as session:
        result = await session.execute(delete(AppSecret).where(AppSecret.app_slug == slug, AppSecret.name == name))
    return bool(result.rowcount)


async def secret_names(slug: str) -> set[str]:
    async with apps_session() as session:
        return set((await session.execute(select(AppSecret.name).where(AppSecret.app_slug == slug))).scalars())


async def set_platform_secret(name: str, value: str) -> None:
    encrypted = encrypt(value)
    async with apps_session() as session:
        row = await session.get(PlatformSecret, name)
        if row is None:
            session.add(PlatformSecret(name=name, value=encrypted))
        else:
            row.value, row.updated_at = encrypted, utc_now()


async def get_platform_secret(name: str) -> str | None:
    async with apps_session() as session:
        row = await session.get(PlatformSecret, name)
    return None if row is None else decrypt(row.value)
