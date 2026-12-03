"""Typed API contracts for the Jarvis daily-log lifecycle."""
from __future__ import annotations

from datetime import date as DateValue
from datetime import datetime, time as TimeValue
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.models.conversations import ConversationDetail, ConversationSummary, ConversationMessageView
from app.models.conversations import ConversationEventView
from app.models.tasks import AttentionState, TaskSummaryView, WorkerHealthView


class JarvisDomainCursors(BaseModel):
    conversation: int = 0
    task: int = 0
    session: int = 0


class JarvisSessionView(BaseModel):
    id: str
    conversation_id: str
    generation: int
    provider_adapter: str
    lifecycle_state: str
    controller_id: str | None = None
    activation_id: str | None = None
    activation_source: str | None = None
    workflow_catalog_revision: str | None = None
    floor_state: str
    last_event_sequence: int
    created_at: datetime
    ready_at: datetime | None = None
    disconnected_at: datetime | None = None
    client_time_zone: str | None = None
    client_utc_offset_minutes: int | None = None
    client_observed_at: datetime | None = None


class JarvisLiveSessionResponse(BaseModel):
    session: JarvisSessionView | None = None


class JarvisPendingQuestionView(BaseModel):
    task_id: str
    question_id: str
    question: str
    asked_at: datetime


class JarvisPresentationView(BaseModel):
    id: str
    task_id: str
    candidate_type: str
    importance: str
    state: AttentionState
    required_facts: dict[str, Any] | None = None
    created_at: datetime
    handled_at: datetime | None = None
    handled_by: str | None = None


class JarvisSessionEventView(BaseModel):
    id: str
    session_id: str
    sequence: int
    event_type: str
    payload: dict[str, Any] | None = None
    created_at: datetime


class JarvisConversationEventReplayResponse(BaseModel):
    conversation_id: str
    latest_sequence: int
    events: list[ConversationEventView] = Field(default_factory=list)


class JarvisSessionEventReplayResponse(BaseModel):
    session_id: str
    latest_sequence: int
    events: list[JarvisSessionEventView] = Field(default_factory=list)


class JarvisStateResponse(BaseModel):
    operational_day: DateValue
    state_revision: int
    situation_revision: int = 0
    live_event_cursor: int = 0
    current_log: ConversationDetail | None = None
    tasks: list[TaskSummaryView] = Field(default_factory=list)
    pending_questions: list[JarvisPendingQuestionView] = Field(default_factory=list)
    pending_presentations: list[JarvisPresentationView] = Field(default_factory=list)
    session: JarvisSessionView | None = None
    worker_health: WorkerHealthView = Field(default_factory=lambda: WorkerHealthView(status="offline"))
    component_health: dict[str, dict[str, Any]] = Field(default_factory=dict)
    cursors: JarvisDomainCursors = Field(default_factory=JarvisDomainCursors)
    focused_task_id: str | None = None
    recent_task_refs: list[str] = Field(default_factory=list)


class JarvisPastedImage(BaseModel):
    """An image pasted into the chat, as a data URL or bare base64 (JPEG, PNG or WebP)."""
    data: str = Field(min_length=16, max_length=7_200_000)


class JarvisTextTurnRequest(BaseModel):
    content: str = Field(default="", max_length=20_000)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=255)
    images: list[JarvisPastedImage] = Field(default_factory=list, max_length=4)


class JarvisTurnAcceptedResponse(BaseModel):
    conversation: ConversationSummary
    message: ConversationMessageView
    event_sequence: int


class JarvisFreshLogRequest(BaseModel):
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=255)


class JarvisFreshLogResponse(BaseModel):
    current_log: ConversationSummary


class JarvisLiveCallRequest(BaseModel):
    controller_id: str = Field(min_length=1, max_length=255)
    role: Literal["controller", "observer"] = "controller"
    provider_adapter: Literal["fake", "openai_live"] = "fake"
    sdp_offer: str | None = Field(default=None, min_length=1, max_length=1_000_000)
    # The pre-negotiated event data channel in the offer (OpenAI's WARP startup).
    data_channel_id: int | None = Field(default=None, ge=0, le=65_534)
    client_context: "JarvisClientContext | None" = None
    activation_context: "JarvisLiveActivationContext | None" = None
    # The calling phone's lock state, applied before the call starts so a
    # separate device update is not on the wake path.
    lock_state: Literal["locked", "unlocked", "unknown"] | None = None


class JarvisLiveCallResponse(BaseModel):
    role: Literal["controller", "observer"]
    request_id: str | None = None
    session: JarvisSessionView | None = None
    sdp_answer: str | None = None
    provider_capabilities: dict[str, bool] = Field(default_factory=dict)
    server_received_at: datetime
    server_responded_at: datetime


class JarvisFakeProviderEventRequest(BaseModel):
    generation: int = Field(gt=0)
    event_id: str = Field(min_length=1, max_length=255)
    kind: Literal[
        "ready",
        "user_speaking",
        "user_stopped",
        "user_input_committed",
        "user_transcript_delta",
        "user_transcript",
        "assistant_generating",
        "assistant_speaking",
        "assistant_transcript_delta",
        "assistant_transcript",
        "assistant_update_submitted",
        "assistant_response",
        "assistant_interrupted",
        "shell_call",
        "delegation_origin_resolved",
        "disconnected",
        "provider_error",
        "provider_protocol_warning",
    ]
    payload: dict[str, Any] = Field(default_factory=dict)


# Gemini Live's prebuilt voices with Google's own one-word style labels (plan 24).
GEMINI_VOICES: dict[str, str] = {
    "Zephyr": "Bright", "Puck": "Upbeat", "Charon": "Informative", "Kore": "Firm", "Fenrir": "Excitable",
    "Leda": "Youthful", "Orus": "Firm", "Aoede": "Breezy", "Callirrhoe": "Easy-going", "Autonoe": "Bright",
    "Enceladus": "Breathy", "Iapetus": "Clear", "Umbriel": "Easy-going", "Algieba": "Smooth", "Despina": "Smooth",
    "Erinome": "Clear", "Algenib": "Gravelly", "Rasalgethi": "Informative", "Laomedeia": "Upbeat",
    "Achernar": "Soft", "Alnilam": "Firm", "Schedar": "Even", "Gacrux": "Mature", "Pulcherrima": "Forward",
    "Achird": "Friendly", "Zubenelgenubi": "Casual", "Vindemiatrix": "Gentle", "Sadachbia": "Lively",
    "Sadaltager": "Knowledgeable", "Sulafat": "Warm",
}
GeminiVoice = Literal[tuple(GEMINI_VOICES)]  # type: ignore[valid-type]


class JarvisPreferencesView(BaseModel):
    voice: Literal["marin", "cedar"] = "marin"
    voice_model: Literal["gpt_live", "gemini_live"] = "gemini_live"
    gemini_voice: GeminiVoice = "Kore"
    concision: Literal["concise", "balanced"] = "concise"
    wake_behavior: Literal["manual", "wake_word", "follow_up"] = "follow_up"
    developer_mode: bool = False
    android_privacy: dict[str, Any] = Field(default_factory=dict)
    time_zone: str = "Europe/Amsterdam"
    updated_at: datetime | None = None


class JarvisPreferencesPatch(BaseModel):
    voice: Literal["marin", "cedar"] | None = None
    voice_model: Literal["gpt_live", "gemini_live"] | None = None
    gemini_voice: GeminiVoice | None = None
    concision: Literal["concise", "balanced"] | None = None
    wake_behavior: Literal["manual", "wake_word", "follow_up"] | None = None
    developer_mode: bool | None = None
    android_privacy: dict[str, Any] | None = None
    time_zone: str | None = Field(default=None, min_length=1, max_length=255)


class JarvisLiveEventView(BaseModel):
    id: str
    sequence: int
    event_type: str
    source_domain: str
    source_id: str | None = None
    source_sequence: int | None = None
    payload: dict[str, Any] | None = None
    created_at: datetime


class JarvisLiveEventReplayResponse(BaseModel):
    latest_sequence: int
    events: list[JarvisLiveEventView] = Field(default_factory=list)


class JarvisClientContext(BaseModel):
    time_zone: str = Field(min_length=1, max_length=255)
    utc_offset_minutes: int = Field(ge=-840, le=840)
    observed_at: datetime


class JarvisLiveActivationContext(BaseModel):
    source: Literal["wake_word", "system", "manual", "context_refresh"]
    wake_score: float | None = Field(default=None, ge=0.0, le=1.0)
    activation_id: str = Field(min_length=1, max_length=64)
    wake_detected_at: datetime | None = None
    local_speech_started_at: datetime | None = None
    gate_mode: Literal["transcript_rules", "immediate"] = "transcript_rules"
    benchmark_run_id: str | None = Field(default=None, max_length=64)
    benchmark_fixture: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def validate_wake_fields(self):
        if self.source == "wake_word" and self.wake_score is None:
            raise ValueError("Wake activation requires a score")
        if self.source != "wake_word" and self.wake_score is not None:
            raise ValueError("Wake score is only valid for wake-word activation")
        return self


class JarvisCaptureStatusRequest(BaseModel):
    activation_id: str = Field(min_length=1, max_length=64)
    capture_mode: Literal["activation", "fresh"] = "activation"
    status: Literal["pending", "captured", "unavailable", "expired"]
    revision: int = Field(ge=1)
    expires_at: datetime
    captured_at: datetime | None = None
    reason: str | None = Field(default=None, max_length=64)
    callback_monotonic_ms: float | None = Field(default=None, ge=0)
    session_id: str | None = Field(default=None, max_length=36)
    generation: int | None = Field(default=None, gt=0)
    foreground_app: str | None = Field(default=None, max_length=255)


class JarvisDisplayStatusRequest(BaseModel):
    status: Literal["opened", "notified"]


class JarvisCaptureStatusView(BaseModel):
    capture_id: str
    activation_id: str
    capture_mode: str
    status: str
    revision: int
    reason: str | None = None
    expires_at: datetime
    session_id: str | None = None
    generation: int | None = None


class JarvisLiveTelemetryEvent(BaseModel):
    trace_id: str = Field(min_length=1, max_length=64)
    client_sequence: int | None = Field(default=None, ge=1)
    activation_id: str | None = Field(default=None, min_length=1, max_length=64)
    session_id: str | None = Field(default=None, min_length=1, max_length=36)
    generation: int | None = Field(default=None, gt=0)
    request_id: str | None = Field(default=None, min_length=1, max_length=64)
    provider_response_id: str | None = Field(default=None, min_length=1, max_length=255)
    provider_input_item_id: str | None = Field(default=None, min_length=1, max_length=255)
    source: Literal["browser", "android", "backend", "provider"]
    event_type: str = Field(min_length=1, max_length=128)
    observed_at: datetime
    monotonic_ms: float | None = None
    duration_ms: float | None = Field(default=None, ge=0)
    detail: dict[str, Any] | None = None


class JarvisLiveTelemetryBatch(BaseModel):
    events: list[JarvisLiveTelemetryEvent] = Field(min_length=1, max_length=100)


class JarvisPlaybackInterval(BaseModel):
    model_config = {"extra": "forbid", "allow_inf_nan": False}
    track_id: str = Field(min_length=1, max_length=255)
    client_start_ms: float = Field(ge=0)
    client_end_ms: float = Field(ge=0)
    playback_start_ms: float = Field(ge=0)
    playback_end_ms: float = Field(ge=0)
    origin_lower_ms: float | None = None
    origin_upper_ms: float | None = None
    mapping_supported: bool = False
    paused: bool
    muted: bool
    volume: float = Field(ge=0, le=1)
    track_live: bool
    gap: bool = False
    received_audio: bool = False
    concealed_fraction: float = Field(default=0, ge=0, le=1)
    input_source_id: str | None = Field(default=None, max_length=255)
    input_audio_energy: float | None = Field(default=None, ge=0)
    input_audio_duration_ms: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def valid_interval(self):
        if (self.input_audio_energy is None) != (self.input_audio_duration_ms is None):
            raise ValueError("Input activity requires both measured energy and duration")
        if self.input_audio_energy is not None and not self.input_source_id:
            raise ValueError("Input activity requires a source identity")
        if self.client_end_ms <= self.client_start_ms or self.playback_end_ms < self.playback_start_ms:
            raise ValueError("Playback intervals must advance monotonically")
        if self.mapping_supported and (self.origin_lower_ms is None or self.origin_upper_ms is None
                or self.origin_upper_ms < self.origin_lower_ms):
            raise ValueError("Supported mapping requires ordered origin bounds")
        return self


class JarvisPlaybackBatch(BaseModel):
    generation: int = Field(gt=0)
    controller_id: str = Field(min_length=1, max_length=255)
    sequence: int = Field(gt=0)
    reports: list[JarvisPlaybackInterval] = Field(min_length=1, max_length=20)


class JarvisLiveTelemetryAccepted(BaseModel):
    accepted: int = Field(ge=0)


class ReminderAfterTiming(BaseModel):
    kind: Literal["after"]
    seconds: int = Field(ge=1, le=31_536_000)


class ReminderLocalTiming(BaseModel):
    kind: Literal["local"]
    date: DateValue | None = None
    time: TimeValue
    time_zone: str | None = Field(default=None, min_length=1, max_length=255)


class ReminderInstantTiming(BaseModel):
    kind: Literal["instant"]
    due_at: datetime


ReminderTiming = Annotated[
    ReminderAfterTiming | ReminderLocalTiming | ReminderInstantTiming,
    Field(discriminator="kind"),
]


class PairingCodeView(BaseModel):
    code: str
    expires_at: datetime
    server_url: str = ""
    link: str = ""
    qr_svg: str = ""


class DevicePairRequest(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")
    label: str = Field(min_length=1, max_length=255)


class DevicePairResponse(BaseModel):
    device_id: str
    credential: str
    event_cursor: int = Field(ge=0)


class DeviceStatePatch(BaseModel):
    lock_state: Literal["locked", "unlocked", "unknown"] | None = None
    event_cursor: int | None = Field(default=None, ge=0)
    privacy: dict[str, Any] | None = None
