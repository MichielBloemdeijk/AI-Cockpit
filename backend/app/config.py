"""Application configuration loaded from environment variables."""
from __future__ import annotations

from ipaddress import ip_address
import os
from pathlib import Path
import socket
from typing import List, Literal
from urllib.parse import urlparse

from sqlalchemy.engine import make_url

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# The checkout that holds the owner's .env and data. A release runs its own code from
# .cockpit/releases/<commit> and points AI_COCKPIT_HOME back at that checkout.
HOME_ROOT = Path(os.environ.get("AI_COCKPIT_HOME") or Path(__file__).resolve().parents[2]).resolve()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # AI_COCKPIT_ENV_FILE lets tests and isolated hosts ignore the personal .env.
        env_file=os.environ.get("AI_COCKPIT_ENV_FILE") or HOME_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    @model_validator(mode="before")
    @classmethod
    def reject_obsolete_password_configuration(cls, values):
        if isinstance(values, dict) and any(str(key).casefold() == "auth_password_hash" and value for key, value in values.items()):
            raise ValueError("AUTH_PASSWORD_HASH is obsolete. Configure the optional AUTH_PASSWORD in the private .env file instead.")
        return values

    @model_validator(mode="after")
    def check_startup_preconditions(self):
        """Configuration preconditions every launch path shares (API, worker, personal host).
        Host-specific checks (session secret strength, Tailscale, listener ownership,
        the task pool) stay in personal_host."""
        if self.jarvis_access_mode == "password" and not self.auth_password.get_secret_value():
            raise ValueError("Password mode requires AUTH_PASSWORD in the private .env file.")
        return self

    # OpenRouter
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_prompt_caching_enabled: bool = True
    openrouter_prompt_cache_ttl: Literal["5m", "1h"] = "5m"
    openrouter_explicit_cache_breakpoint_min_bytes: int = 4096

    # OpenAI Live (standard keys remain backend-only)
    openai_api_key: str = ""
    # Pictures apps generate (`cockpit.images.generate`, plan 23): the cheapest model that still looks right.
    app_image_model: str = "gpt-image-2.5-flare"
    app_image_quality: Literal["low", "medium", "high"] = "low"
    app_image_daily_limit: int = 300
    anthropic_api_key: str = ""
    openai_live_base_url: str = "https://api.openai.com/v1"
    openai_live_model: str = "gpt-live-1"
    # Typed Jarvis turns without a voice session: the voice router answering in text.
    jarvis_typed_adapter: str = "jarvis_text"
    openai_live_voice: str = "marin"
    # Gemini Live as the voice model (plan 24, a trial chosen in Settings); AI_STUDIO_KEY is its API key.
    ai_studio_key: str = ""
    gemini_live_model: str = "gemini-4-live"
    gemini_live_voice: str = "Kore"
    openai_live_responses_model: str = "gpt-6-luna"
    pages_model: str = "gpt-6.1-terra"
    pages_reasoning_effort: str = "low"
    pages_edit_reasoning_effort: str = "none"
    openai_live_reasoning_effort: Literal["low", "medium", "high"] = "low"
    openai_live_diagnostics_dir: str = ""
    openai_live_reasoning_summary: bool = False
    openai_live_idle_timeout_seconds: int = 60
    openai_live_connect_timeout_seconds: float = 12.0
    # How often a free model lookup keeps the provider connection open, so a
    # wake does not wait for a new TCP and TLS connection. 0 disables it.
    openai_live_keep_warm_seconds: float = 45.0
    jarvis_update_poll_seconds: float = 0.2
    jarvis_notification_floor_stale_seconds: float = 30.0
    jarvis_component_stale_after_seconds: float = 30.0
    jarvis_watchdog_poll_seconds: float = 1.0

    # Local OpenAI-compatible model server (for example llama.cpp)
    local_llm_enabled: bool = True
    local_llm_base_url: str = "http://127.0.0.1:8080/v1"
    local_llm_api_key: str = "local"
    local_llm_alias: str = "local/gemma-4-12b"
    local_llm_model: str = "google/gemma-4-12B-it-qat-q4_0-gguf:Q4_0"
    local_llm_max_concurrency: int = 1

    # Auth
    jarvis_access_mode: Literal["personal", "password"] = "personal"
    auth_password: SecretStr = SecretStr("")
    jarvis_public_url: str = ""
    session_secret_key: str = "dev-secret-change-me"
    session_cookie_secure: bool = False

    @field_validator("jarvis_public_url")
    @classmethod
    def public_url_is_origin(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlparse(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            raise ValueError("JARVIS_PUBLIC_URL must be an HTTP/HTTPS origin without credentials, page path, query or fragment")
        return value.rstrip("/")

    # LLM Council
    available_models: str = (
        "openai/gpt-6-luna,"
        "openai/gpt-6.1-terra,"
        "openai/gpt-6.1-sol,"
        "google/gemini-3.8-flash,"
        "google/gemini-4-argon,"
        "anthropic/claude-sonnet-5.5,"
        "anthropic/claude-opus-5.5,"
        "x-ai/grok-4.7"
    )
    council_models: str = (
        "openai/gpt-6.1-terra,"
        "google/gemini-3.8-flash,"
        "anthropic/claude-sonnet-5.5"
    )
    synthesizer_model: str = "anthropic/claude-sonnet-5.5"
    task_agent_model: str = "local/gemma-4-12b"
    task_pool_enabled: bool = False
    task_orchestration_enabled: bool = False
    task_orchestration_live_enabled: bool = False
    task_orchestration_model: str = "gpt-5.6-luna"
    task_orchestration_effort: Literal["low", "medium", "high"] = "low"
    task_orchestration_profile: str = "data/codex-orchestration-profile"
    task_orchestration_context_dir: str = "data/orchestration-context"
    codex_task_model: str = "gpt-5.6-luna"
    task_reasoning_effort: Literal["low", "medium", "high"] = "medium"  # The normal tier's; see tasks/model_tiers.py.
    task_harness_order: str = "codex"  # Comma-separated preference; subscriptions are tried before API keys.
    claude_task_model: str = "claude-sonnet-5-5"
    claude_orchestration_model: str = "claude-haiku-5-5"
    task_execution_model_allowlist: str = ""  # Empty: only the default model of each ordered harness.
    task_project_roots: str = ""  # Comma-separated authorized filesystem project roots.
    task_workflow_allowlist: str = ""
    task_research_enabled: bool = False
    codex_profiles_dir: str = "data/codex-task-profiles"
    codex_subscription_enabled: bool = False
    codex_subscription_profile: str = "data/codex-subscription-profile"
    claude_profiles_dir: str = "data/claude-task-profiles"
    claude_subscription_enabled: bool = False
    claude_oauth_token: str = ""  # From `claude setup-token`; lasts a year and allows parallel work.
    claude_subscription_profile: str = "data/claude-subscription-profile"
    claude_orchestration_profile: str = "data/claude-orchestration-profile"
    task_command_mode: Literal["native", "trusted"] = "native"
    # Comma-separated extra paths workers never read or write, next to the built-in
    # credential stores (`services/tasks/worker_access.py`).
    task_deny_paths: str = ""
    task_windows_sandbox: Literal["elevated", "unelevated"] = "elevated"

    # File browser

    # Notifications
    web_push_enabled: bool = False
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:admin@localhost"
    notification_retry_limit: int = 3

    # Tailscale
    tailscale_host: str = ""

    # App
    debug: bool = False
    host: str = "0.0.0.0"
    port: int = 8000

    # Persistence. Relative paths below are relative to backend/ (see backend_path).
    database_url: str = "sqlite+aiosqlite:///./data/ai_cockpit_jarvis.db"
    alembic_ini_path: str = "alembic.ini"
    conversation_workspaces_dir: str = "../.cockpit/conversations"
    knowledge_notes_dir: str = "../knowledge/notes"
    knowledge_preferences_file: str = "../knowledge/preferences.yaml"
    task_workspaces_dir: str = "data/task-workspaces"
    task_context_blobs_dir: str = "data/task-context-blobs"
    android_releases_dir: str = "data/android-releases"
    # App platform: installed packages, their data store and apps' file stores.
    # Empty means next to the core SQLite database (apps.db, apps/, app-files/), so a backend with its own
    # database (a test or emulator harness) never touches another's app data.
    apps_database_url: str = ""
    # FULL keeps commits across a power loss. Tests use OFF: their flushes stall the owner's database (plan 21).
    sqlite_synchronous: Literal["FULL", "OFF"] = "FULL"
    apps_dir: str = ""
    # Install the packages in backend/apps (Recipes, Documents) on start.
    app_builtin_install: bool = True
    app_files_dir: str = ""
    # Run scheduled and event functions and start repairs (in the API process).
    app_runtime_enabled: bool = True
    # Start a fix on its own when an app reports new errors (at most once a day per app).
    app_auto_repair: bool = True
    # Imports incidents and starts fixes for them (services/healer.py); off on a test instance.
    healer_enabled: bool = True
    # "test": a worker's test instance (services/test_instance.py). Nothing reaches the owner or the outside world.
    jarvis_instance: Literal["personal", "test"] = "personal"
    # Workflows (paid agent tasks) an app may start itself from its functions and UI per 24 hours.
    app_workflow_daily_limit: int = 10
    # Folder whose node_modules provide Playwright for the app package UI check.
    app_check_playwright_dir: str = "../frontend"
    worker_heartbeat_interval_seconds: float = 5.0
    worker_stale_after_seconds: float = 20.0
    worker_hung_after_seconds: float = 300.0  # a busy worker whose process runs but which writes nothing this long
    worker_lease_ttl_seconds: float = 30.0
    worker_poll_interval_seconds: float = 0.5
    worker_max_busy: int = 8
    worker_standby_count: int = 1
    supervisor_lease_ttl_seconds: float = 15.0
    reminder_poll_interval_seconds: float = 1.0
    conversation_context_message_limit: int = 24
    conversation_compaction_enabled: bool = True
    conversation_compaction_trigger_messages: int = 18
    conversation_compaction_keep_tail_messages: int = 8
    conversation_microcompact_keep_recent_messages: int = 6
    conversation_microcompact_max_chars: int = 1200
    conversation_compaction_summary_max_tokens: int = 700
    conversation_cache_cold_keep_recent_messages: int = 2
    conversation_cache_cold_message_limit: int = 12
    conversation_compaction_guardrail_max_chars: int = 4000
    llm_transport_retry_attempts: int = 2
    llm_transport_retry_base_delay_ms: int = 400

    @property
    def council_model_list(self) -> List[str]:
        return [m.strip() for m in self.council_models.split(",") if m.strip()]

    @property
    def available_model_list(self) -> List[str]:
        values = [m.strip() for m in self.available_models.split(",") if m.strip()]
        if self.local_llm_enabled and self.local_llm_alias.strip():
            values.insert(0, self.local_llm_alias.strip())
        return list(dict.fromkeys(values))

    @property
    def backend_root(self) -> Path:
        """The running code's backend/ (a release's own copy when deployed)."""
        return Path(__file__).resolve().parent.parent

    @property
    def home_root(self) -> Path:
        return HOME_ROOT

    @property
    def data_root(self) -> Path:
        """The home checkout's backend/, where relative data settings resolve."""
        return HOME_ROOT / "backend"

    def backend_path(self, configured: str) -> Path:
        """Every relative data path setting is relative to the home backend/, never the process cwd."""
        path = Path(configured)
        return (path if path.is_absolute() else self.data_root / path).resolve()

    def code_path(self, configured: str) -> Path:
        path = Path(configured)
        return (path if path.is_absolute() else self.backend_root / path).resolve()

    @property
    def alembic_config_path(self) -> Path:
        return self.code_path(self.alembic_ini_path)

    @property
    def knowledge_notes_path(self) -> Path:
        return self.backend_path(self.knowledge_notes_dir)

    @property
    def knowledge_preferences_path(self) -> Path:
        return self.backend_path(self.knowledge_preferences_file)

    @property
    def conversation_workspaces_path(self) -> Path:
        return self.backend_path(self.conversation_workspaces_dir)

    @property
    def task_workspaces_path(self) -> Path:
        return self.backend_path(self.task_workspaces_dir)

    @property
    def task_context_blobs_path(self) -> Path:
        return self.backend_path(self.task_context_blobs_dir)

    @property
    def android_releases_path(self) -> Path:
        return self.backend_path(self.android_releases_dir)

    @property
    def codex_profiles_path(self) -> Path:
        return self.backend_path(self.codex_profiles_dir)

    @property
    def codex_subscription_profile_path(self) -> Path:
        return self.backend_path(self.codex_subscription_profile)

    @property
    def claude_profiles_path(self) -> Path:
        return self.backend_path(self.claude_profiles_dir)

    @property
    def claude_subscription_profile_path(self) -> Path:
        return self.backend_path(self.claude_subscription_profile)

    @property
    def claude_orchestration_profile_path(self) -> Path:
        return self.backend_path(self.claude_orchestration_profile)

    @property
    def task_orchestration_profile_path(self) -> Path:
        return self.backend_path(self.task_orchestration_profile)

    @property
    def task_orchestration_context_path(self) -> Path:
        return self.backend_path(self.task_orchestration_context_dir)

    @property
    def app_check_playwright_path(self) -> Path:
        return self.code_path(self.app_check_playwright_dir)

    @property
    def openai_live_diagnostics_path(self) -> Path | None:
        return self.backend_path(self.openai_live_diagnostics_dir) if self.openai_live_diagnostics_dir else None

    @property
    def database_path(self) -> Path | None:
        url = make_url(self.resolved_database_url)
        if not url.drivername.startswith("sqlite"):
            return None
        if url.database in (None, "", ":memory:"):
            return None

        return Path(url.database)

    def resolve_database_url(self, database_url: str) -> str:
        """SQLite files belong to the home backend, independent of a worker's cwd or release."""
        url = make_url(database_url)
        if not url.drivername.startswith("sqlite") or url.database in (None, "", ":memory:"):
            return database_url
        path = Path(url.database)
        if not path.is_absolute():
            path = self.data_root / path
        return url.set(database=path.resolve().as_posix()).render_as_string(hide_password=False)

    @property
    def resolved_database_url(self) -> str:
        return self.resolve_database_url(self.database_url)

    @property
    def app_data_root(self) -> Path:
        """Where app platform data goes unless configured: the core database's folder."""
        database = self.database_path
        return database.parent if database is not None else self.data_root / "data"

    def _app_path(self, configured: str, default: str) -> Path:
        return self.backend_path(configured) if configured else self.app_data_root / default

    @property
    def apps_path(self) -> Path:
        return self._app_path(self.apps_dir, "apps")

    @property
    def app_files_path(self) -> Path:
        return self._app_path(self.app_files_dir, "app-files")

    @property
    def resolved_apps_database_url(self) -> str:
        if not self.apps_database_url:
            return f"sqlite+aiosqlite:///{(self.app_data_root / 'apps.db').resolve().as_posix()}"
        return self.resolve_database_url(self.apps_database_url)

    @property
    def tailscale_host_list(self) -> List[str]:
        if not self.tailscale_host:
            return []

        hosts: list[str] = []
        seen: set[str] = set()
        for raw_value in self.tailscale_host.split(","):
            candidate = raw_value.strip()
            if not candidate:
                continue

            if "://" in candidate:
                parsed = urlparse(candidate)
                normalized_host = parsed.hostname or ""
            else:
                normalized_host = candidate.split("/", 1)[0]
                if normalized_host.startswith("[") and "]" in normalized_host:
                    normalized_host = normalized_host[1:].split("]", 1)[0]
                elif normalized_host.count(":") == 1:
                    normalized_host = normalized_host.rsplit(":", 1)[0]

            normalized_host = normalized_host.strip()
            if normalized_host and normalized_host not in seen:
                hosts.append(normalized_host)
                seen.add(normalized_host)

        return hosts

    @property
    def local_ipv4_host_list(self) -> List[str]:
        """Return non-loopback IPv4 addresses currently assigned to this host."""
        try:
            address_info = socket.getaddrinfo(
                socket.gethostname(),
                None,
                family=socket.AF_INET,
            )
        except OSError:
            return []

        hosts: list[str] = []
        seen: set[str] = set()
        for entry in address_info:
            host = entry[4][0]
            try:
                address = ip_address(host)
            except ValueError:
                continue
            if address.version != 4 or address.is_loopback or address.is_unspecified:
                continue
            if host not in seen:
                hosts.append(host)
                seen.add(host)
        return hosts

    @property
    def cors_origins(self) -> List[str]:
        origins = ["http://localhost:3000", "http://127.0.0.1:3000"]
        remote_hosts = [*self.tailscale_host_list, *self.local_ipv4_host_list]
        for host in remote_hosts:
            origins.extend(
                [
                    f"http://{host}",
                    f"http://{host}:3000",
                    f"https://{host}",
                    f"https://{host}:3000",
                ]
            )
        origins = list(dict.fromkeys(origins))
        return origins

    @property
    def cors_origin_regex(self) -> str:
        """Allow credentialed direct API requests from localhost and tailnet origins."""
        tailscale_ipv4 = r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2}"
        tailscale_dns = r"(?:[a-zA-Z0-9-]+\.)+ts\.net"
        return rf"^https?://(?:localhost|127\.0\.0\.1|{tailscale_ipv4}|{tailscale_dns})(?::\d+)?$"


settings = Settings()
