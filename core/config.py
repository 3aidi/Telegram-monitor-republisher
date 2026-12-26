"""Core runtime configuration and validation helpers."""

import logging
import os
from typing import Optional

logger = logging.getLogger("config")

try:
    from pydantic import Field, SecretStr, ValidationError, field_validator
    from pydantic_settings import BaseSettings, SettingsConfigDict
except ImportError:  # pragma: no cover - dependency normally installed
    BaseSettings = None  # type: ignore


if BaseSettings is not None:

    class Settings(BaseSettings):
        """Single typed view over every environment variable the bot reads.

        Field names are the env var names lower-cased; aliases keep the exact
        historical env names. Secrets are SecretStr so they never render in
        reprs/logs. Unknown env vars are ignored (the host has many).
        """

        model_config = SettingsConfigDict(
            env_file=None, extra="ignore", populate_by_name=True
        )

        api_id: int = Field(default=0, alias="API_ID")
        api_hash: SecretStr = Field(default=SecretStr(""), alias="API_HASH")
        bot_token: SecretStr = Field(default=SecretStr(""), alias="BOT_TOKEN")
        admin_user_id: int = Field(default=0, alias="ADMIN_USER_ID")
        dest_channel: str = Field(default="", alias="DEST_CHANNEL")
        contact_username: str = Field(default="", alias="CONTACT_USERNAME")
        source_channels: str = Field(default="", alias="SOURCE_CHANNELS")
        db_path: str = Field(default="monitor.db", alias="DB_PATH")

        groq_api_key: SecretStr = Field(default=SecretStr(""), alias="GROQ_API_KEY")
        groq_model: str = Field(default="openai/gpt-oss-120b", alias="GROQ_MODEL")
        groq_temperature: float = Field(default=0.1, alias="GROQ_TEMPERATURE")
        groq_max_tokens: int = Field(default=1024, alias="GROQ_MAX_TOKENS")
        groq_timeout: float = Field(default=15.0, alias="GROQ_TIMEOUT")
        groq_max_retries: int = Field(default=3, alias="GROQ_MAX_RETRIES")
        groq_max_concurrency: int = Field(default=4, alias="GROQ_MAX_CONCURRENCY")
        gemini_api_key: SecretStr = Field(
            default=SecretStr(""), alias="GEMINI_API_KEY"
        )
        gemini_model: str = Field(
            default="gemini-3.5-flash-lite", alias="GEMINI_MODEL"
        )
        gemini_timeout: float = Field(default=20.0, alias="GEMINI_TIMEOUT")
        gemini_cooldown_seconds: float = Field(
            default=60.0, alias="GEMINI_COOLDOWN_SECONDS"
        )
        openrouter_api_key: SecretStr = Field(
            default=SecretStr(""), alias="OPENROUTER_API_KEY"
        )
        openrouter_model: str = Field(
            default="nvidia/nemotron-3-super-120b-a12b:free", alias="OPENROUTER_MODEL"
        )
        openrouter_timeout: float = Field(default=15.0, alias="OPENROUTER_TIMEOUT")
        openrouter_cooldown_seconds: float = Field(
            default=60.0, alias="OPENROUTER_COOLDOWN_SECONDS"
        )
        ai_cache_ttl_hours: float = Field(default=48.0, alias="AI_CACHE_TTL_HOURS")

        publish_interval: float = Field(default=1.5, alias="PUBLISH_INTERVAL")
        publish_max_retries: int = Field(default=4, alias="PUBLISH_MAX_RETRIES")
        publish_claim_grace_seconds: int = Field(
            default=300, alias="PUBLISH_CLAIM_GRACE_SECONDS"
        )
        approve_floodwait_budget_seconds: float = Field(
            default=120.0, alias="APPROVE_FLOODWAIT_BUDGET_SECONDS"
        )
        dedup_hours: int = Field(default=8, alias="DEDUP_HOURS")
        dedup_ignore_price: bool = Field(default=True, alias="DEDUP_IGNORE_PRICE")
        retention_hours: float = Field(default=24.0, alias="RETENTION_HOURS")
        retention_sweep_minutes: float = Field(
            default=10.0, alias="RETENTION_SWEEP_MINUTES"
        )
        audit_retention_days: int = Field(default=30, alias="AUDIT_RETENTION_DAYS")
        pending_max_age_hours: float = Field(
            default=4.0, alias="PENDING_MAX_AGE_HOURS"
        )
        reject_memory_minutes: int = Field(default=180, alias="REJECT_MEMORY_MINUTES")
        quarantine_seconds: int = Field(default=0, alias="QUARANTINE_SECONDS")
        pre_filter_chatter: bool = Field(default=True, alias="PRE_FILTER_CHATTER")
        deterministic_fallback: bool = Field(
            default=True, alias="DETERMINISTIC_FALLBACK"
        )
        fallback_autopublish: bool = Field(default=True, alias="FALLBACK_AUTOPUBLISH")
        blocked_platform_categories: str = Field(
            default="", alias="BLOCKED_PLATFORM_CATEGORIES"
        )
        buyer_asleep_footer: str = Field(default="", alias="BUYER_ASLEEP_FOOTER")
        rephrase_sweep_limit: int = Field(default=50, alias="REPHRASE_SWEEP_LIMIT")
        rephrase_sweep_min_age_seconds: int = Field(
            default=120, alias="REPHRASE_SWEEP_MIN_AGE_SECONDS"
        )
        forward_floodwait_budget_seconds: float = Field(
            default=60.0, alias="FORWARD_FLOODWAIT_BUDGET_SECONDS"
        )
        forward_floodwait_max_deferral_seconds: int = Field(
            default=3600, alias="FORWARD_FLOODWAIT_MAX_DEFERRAL_SECONDS"
        )
        forward_worker_interval: float = Field(
            default=0.5, alias="FORWARD_WORKER_INTERVAL"
        )
        forward_pacing_seconds: float = Field(
            default=1.0, alias="FORWARD_PACING_SECONDS"
        )
        forward_peer_flood_cooldown_seconds: int = Field(
            default=21600, alias="FORWARD_PEER_FLOOD_COOLDOWN_SECONDS"
        )
        destination_pending_max_age_hours: float = Field(
            default=12.0, alias="DESTINATION_PENDING_MAX_AGE_HOURS"
        )
        forward_reconcile_interval_seconds: float = Field(
            default=60.0, alias="FORWARD_RECONCILE_INTERVAL_SECONDS"
        )
        forward_stale_claim_grace_seconds: int = Field(
            default=300, alias="FORWARD_STALE_CLAIM_GRACE_SECONDS"
        )
        forward_max_deferrals: int = Field(
            default=100, alias="FORWARD_MAX_DEFERRALS"
        )
        publish_confirm_scan_limit: int = Field(
            default=100, alias="PUBLISH_CONFIRM_SCAN_LIMIT"
        )
        forward_confirm_scan_limit: int = Field(
            default=100, alias="FORWARD_CONFIRM_SCAN_LIMIT"
        )
        publish_claim_heartbeat_seconds: float = Field(
            default=30.0, alias="PUBLISH_CLAIM_HEARTBEAT_SECONDS"
        )
        approved_publish_max_attempts: int = Field(
            default=5, alias="APPROVED_PUBLISH_MAX_ATTEMPTS"
        )
        approved_publish_retry_base_seconds: int = Field(
            default=30, alias="APPROVED_PUBLISH_RETRY_BASE_SECONDS"
        )
        approved_publish_retry_cap_seconds: int = Field(
            default=3600, alias="APPROVED_PUBLISH_RETRY_CAP_SECONDS"
        )
        forward_session_name: str = Field(default="", alias="FORWARD_SESSION_NAME")
        forward_session_names: str = Field(default="", alias="FORWARD_SESSION_NAMES")
        forward_session_destinations: str = Field(
            default="", alias="FORWARD_SESSION_DESTINATIONS"
        )
        forward_session_restrict: bool = Field(
            default=False, alias="FORWARD_SESSION_RESTRICT"
        )
        backfill_on_start: bool = Field(default=False, alias="BACKFILL_ON_START")
        backfill_max_per_supplier: int = Field(
            default=200, alias="BACKFILL_MAX_PER_SUPPLIER"
        )
        backup_interval_hours: float = Field(
            default=24.0, alias="BACKUP_INTERVAL_HOURS"
        )
        backup_retention_days: int = Field(default=7, alias="BACKUP_RETENTION_DAYS")
        healthcheck_ping_url: SecretStr = Field(
            default=SecretStr(""), alias="HEALTHCHECK_PING_URL"
        )
        healthcheck_interval_seconds: float = Field(
            default=300.0, alias="HEALTHCHECK_INTERVAL_SECONDS"
        )

        @field_validator("groq_max_concurrency", mode="after")
        @classmethod
        def _clamp_groq_max_concurrency(cls, v):
            # Same 1..8 clamp ai_rephraser applies: 0/negative would stall
            # the semaphore, huge values would blow past provider limits.
            return max(1, min(8, int(v)))

        @field_validator(
            "dedup_ignore_price",
            "pre_filter_chatter",
            "deterministic_fallback",
            "fallback_autopublish",
            "forward_session_restrict",
            "backfill_on_start",
            mode="before",
        )
        @classmethod
        def _parse_bool(cls, v):
            # Historical parsing: only 1/true/yes are True (BACKFILL_ON_START
            # accepted only "1"; true/yes now also work, a superset).
            if isinstance(v, bool):
                return v
            if isinstance(v, str):
                return v.strip().lower() in ("1", "true", "yes")
            return bool(v)

        @field_validator("*", mode="before")
        @classmethod
        def _empty_is_default(cls, v, info):
            # An empty env var (KEY=) historically meant "use the default".
            if isinstance(v, str) and v.strip() == "":
                return cls.model_fields[info.field_name].default
            return v

    _settings_cache: Optional[Settings] = None
    _settings_errors: list[str] = []

    def load_settings(*, reload: bool = False) -> Settings:
        """Return the cached Settings, re-reading env when reload=True.

        On invalid values, log a clear error and fall back to defaults so
        import never crashes; validate_startup_config() reports the errors
        and startup fails fast there instead.
        """
        global _settings_cache, _settings_errors
        if _settings_cache is None or reload:
            try:
                _settings_cache = Settings()
                _settings_errors = []
            except ValidationError as exc:
                _settings_errors = [
                    f"{'.'.join(str(p) for p in e.get('loc', []))}: {e.get('msg', 'invalid value')}"
                    for e in exc.errors()
                ]
                logger.error(
                    "Invalid environment configuration: %s",
                    "; ".join(_settings_errors),
                )
                # Keep every valid value; only the bad fields fall back.
                bad = {
                    str(e["loc"][0]).lower()
                    for e in exc.errors()
                    if e.get("loc")
                }
                values = {}
                for name, field in Settings.model_fields.items():
                    alias = field.alias or name.upper()
                    if name in bad or alias.lower() in bad:
                        values[name] = field.default
                    elif alias in os.environ:
                        values[name] = os.environ[alias]
                try:
                    _settings_cache = Settings(**values)
                except ValidationError:
                    _settings_cache = Settings(
                        **{
                            name: field.default
                            for name, field in Settings.model_fields.items()
                        }
                    )
        return _settings_cache

    def settings_errors() -> list[str]:
        load_settings()
        return list(_settings_errors)

else:  # pragma: no cover
    Settings = None  # type: ignore

    def load_settings(*, reload: bool = False):  # type: ignore
        return None

    def settings_errors() -> list[str]:
        return []


def enforce_process_umask() -> None:
    """Restrict newly created files (sessions, DB, logs) to owner-only on POSIX."""
    if os.name == "posix":
        try:
            os.umask(0o077)
        except OSError:
            pass


def secure_file_permissions(path: Optional[str]) -> None:
    """Restrict existing sensitive session, database, or log files to 0600 on POSIX."""
    if os.name != "posix" or not path:
        return
    for candidate in (path, f"{path}-wal", f"{path}-shm", f"{path}-journal"):
        if os.path.exists(candidate):
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass


def get_int_env(key: str, default: int = 0) -> int:
    """Retrieve an integer env var via Settings, with fallback.

    Re-reads the environment each call (tests and .env reloads rely on it);
    invalid values fall back to ``default`` and are reported by
    validate_startup_config().
    """
    settings = load_settings(reload=True)
    value = getattr(settings, key.lower(), None) if settings else None
    if isinstance(value, bool) or value is None:
        raw = os.environ.get(key)
        if not raw:
            return default
        try:
            return int(raw)
        except (ValueError, TypeError):
            return default
    return int(value)


def get_float_env(key: str, default: float = 0.0) -> float:
    """Retrieve a float env var via Settings, with fallback on bad values."""
    settings = load_settings(reload=True)
    value = getattr(settings, key.lower(), None) if settings else None
    if isinstance(value, bool) or value is None:
        raw = os.environ.get(key)
        if not raw:
            return default
        try:
            return float(raw)
        except (ValueError, TypeError):
            return default
    return float(value)


def validate_startup_config() -> list[str]:
    """Validate environment configuration on startup (fail fast, clearly).

    Returns human-readable errors (empty if valid): every unparsable env
    value from Settings, plus the required-credential checks.
    """
    errors = settings_errors()
    settings = load_settings(reload=True)
    errors = settings_errors()
    if settings is None:  # pragma: no cover
        if get_int_env("API_ID", 0) <= 0:
            errors.append("API_ID must be a positive integer")
        if not os.environ.get("API_HASH", "").strip():
            errors.append("API_HASH must not be empty")
        if get_int_env("ADMIN_USER_ID", 0) <= 0:
            errors.append("ADMIN_USER_ID must be a positive integer")
        return errors
    if settings.api_id <= 0:
        errors.append("API_ID must be a positive integer")
    if len(settings.api_hash.get_secret_value().strip()) < 10:
        errors.append("API_HASH must not be empty")
    if settings.admin_user_id <= 0:
        errors.append("ADMIN_USER_ID must be a positive integer")
    if settings.publish_interval < 0:
        errors.append("PUBLISH_INTERVAL must be >= 0")
    if not 1 <= settings.publish_max_retries <= 20:
        errors.append("PUBLISH_MAX_RETRIES must be between 1 and 20")
    if not 1 <= settings.dedup_hours <= 168:
        errors.append("DEDUP_HOURS must be between 1 and 168")
    return errors
