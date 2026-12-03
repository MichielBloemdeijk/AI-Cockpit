"""Durable Jarvis preferences shared by browser and native clients."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.db.session import session_scope
from app.db.tables import JarvisPreference
from app.services.jarvis.clock import canonical_time_zone


@dataclass(frozen=True, slots=True)
class JarvisPreferences:
    voice: str
    voice_model: str
    gemini_voice: str
    concision: str
    wake_behavior: str
    developer_mode: bool
    android_privacy: dict
    time_zone: str
    updated_at: datetime | None


class JarvisPreferencesService:
    async def get(self) -> JarvisPreferences:
        async with session_scope() as session:
            row = await session.get(JarvisPreference, "current")
            if row is None:
                row = JarvisPreference(id="current")
                session.add(row)
                await session.flush()
            return self._view(row)

    async def patch(self, values: dict[str, object]) -> tuple[JarvisPreferences, bool]:
        async with session_scope() as session:
            row = await session.get(JarvisPreference, "current")
            if row is None:
                row = JarvisPreference(id="current")
                session.add(row)
                await session.flush()
            old_voice = row.voice
            for key in ("voice", "voice_model", "gemini_voice", "concision", "wake_behavior", "developer_mode"):
                if key in values and values[key] is not None:
                    setattr(row, key, values[key])
            if values.get("time_zone") is not None:
                row.time_zone = canonical_time_zone(str(values["time_zone"]))
            if isinstance(privacy := values.get("android_privacy"), dict):
                row.android_privacy_json = dict(privacy)
            await session.flush()
            await session.refresh(row)
            return self._view(row), old_voice != row.voice

    @staticmethod
    def _view(row: JarvisPreference) -> JarvisPreferences:
        return JarvisPreferences(
            voice=row.voice,
            voice_model=row.voice_model,
            gemini_voice=row.gemini_voice,
            concision=row.concision,
            wake_behavior=row.wake_behavior,
            developer_mode=row.developer_mode,
            android_privacy=dict(row.android_privacy_json or {}),
            time_zone=row.time_zone,
            updated_at=row.updated_at,
        )


jarvis_preferences_service = JarvisPreferencesService()
