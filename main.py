"""Telegram Channel Monitor & Auto-Republisher — Main Orchestrator.

Wires together Telethon user client, SQLite persistence, parser,
keyword blocklist, duplicate detection, and admin approval bot.
"""

import asyncio
import logging
import os
import sys

if __name__ == "__main__":
    sys.modules.setdefault("main", sys.modules[__name__])
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import List, Optional

from dotenv import load_dotenv

load_dotenv()

from telethon import TelegramClient, events
from telethon.errors import (
    ChannelInvalidError,
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatIdInvalidError,
    ChatWriteForbiddenError,
    PeerIdInvalidError,
    UserBannedInChannelError,
    UserKickedError,
    UsernameNotOccupiedError,
)

import admin_bot
import services.ai_rephraser as ai_rephraser
import storage.db as db
import services.publish_guard as publish_guard
import core.texts as texts
from core.config import enforce_process_umask, get_float_env, get_int_env, secure_file_permissions
from core.runtime import SecretRedactingFilter

logger = logging.getLogger("monitor")

_background_tasks: set = set()


def _spawn_background(coro):
    """Create a tracked background task; failures are logged, not lost."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _done(t):
        _background_tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            logger.exception("Background task failed", exc_info=t.exception())

    task.add_done_callback(_done)
    return task


def cancel_tracked_background_tasks() -> List[asyncio.Task]:
    """Cancel every still-running tracked background task."""
    pending = [t for t in list(_background_tasks) if not t.done()]
    for t in pending:
        t.cancel()
    return pending


# ---------------------------------------------------------------------------
# Configuration from .env
# ---------------------------------------------------------------------------
API_ID = admin_bot.API_ID
API_HASH = admin_bot.API_HASH
DEST_CHANNEL = admin_bot.DEST_CHANNEL
BOT_TOKEN = admin_bot.BOT_TOKEN


def get_dest_channel() -> str:
    """Return the currently configured main destination channel."""
    global DEST_CHANNEL
    return (
        DEST_CHANNEL
        or getattr(admin_bot, "DEST_CHANNEL", "")
        or db.get_dest_channel()
        or os.environ.get("DEST_CHANNEL", "")
    )


ADMIN_USER_ID = admin_bot.ADMIN_USER_ID
CONTACT_USERNAME = admin_bot.CONTACT_USERNAME
PUBLISH_INTERVAL = get_float_env("PUBLISH_INTERVAL", 1.5)
PUBLISH_MAX_RETRIES = get_int_env("PUBLISH_MAX_RETRIES", 4)
# Inline FloodWait sleep budget for one publish: short waits sleep in place
# (without eating a retry); longer waits defer the listing to
# publish_retry_at so the approved queue is never parked for hours (F29).
PUBLISH_FLOODWAIT_INLINE_BUDGET_SECONDS = get_float_env(
    "PUBLISH_FLOODWAIT_INLINE_BUDGET_SECONDS", 120
)
# F3: once a listing is claimed ('publishing'), how long before a crashed/stuck
# claim is considered abandoned. The approved-listings worker then verifies the
# destination channel and either records the (actually-landed) message or
# releases the claim for a clean retry.
PUBLISH_CLAIM_GRACE_SECONDS = get_int_env("PUBLISH_CLAIM_GRACE_SECONDS", 300)
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
# Free-tier reliability toggles: the chatter pre-filter saves AI quota, and the
# deterministic fallback keeps real listings publishing when every AI path is down.
PRE_FILTER_CHATTER = os.environ.get("PRE_FILTER_CHATTER", "1").strip().lower() in ("1", "true", "yes")
DETERMINISTIC_FALLBACK = os.environ.get("DETERMINISTIC_FALLBACK", "1").strip().lower() in ("1", "true", "yes")
FALLBACK_AUTOPUBLISH = os.environ.get("FALLBACK_AUTOPUBLISH", "1").strip().lower() in ("1", "true", "yes")
BLOCKED_PLATFORM_CATEGORIES = [
    c.strip().lower()
    for c in os.environ.get("BLOCKED_PLATFORM_CATEGORIES", "").split(",")
    if c.strip()
]
AI_CACHE_TTL_HOURS = get_float_env("AI_CACHE_TTL_HOURS", 48)
# How long identical content stays blocked as a duplicate: a re-post of the
# same listing within DEDUP_HOURS is skipped (content fingerprint + price).
DEDUP_HOURS = admin_bot.DEDUP_HOURS
# RETENTION: rolling window. Every listing (published, skipped, pending review,
# rejected, ...), skip entry, audit row, forward record and AI cache row older
# than this is deleted, so the DB and every admin list only hold the last N
# hours. Default is 24h, must be >= DEDUP_HOURS + 2.
_raw_retention = get_float_env("RETENTION_HOURS", 24)
if _raw_retention < float(DEDUP_HOURS) + 2:
    logger.warning(
        "RETENTION_HOURS (%.1f) must be >= DEDUP_HOURS (%d) + 2; raising to %.1f",
        _raw_retention,
        DEDUP_HOURS,
        float(DEDUP_HOURS) + 2,
    )
    RETENTION_HOURS = float(DEDUP_HOURS) + 2
else:
    RETENTION_HOURS = _raw_retention

RETENTION_SWEEP_MINUTES = max(
    1.0, get_float_env("RETENTION_SWEEP_MINUTES", 10)
)
# PENDING-MAX-AGE: Maximum lifetime for pending approval/review listings (4 hours default).
PENDING_MAX_AGE_HOURS = get_float_env("PENDING_MAX_AGE_HOURS", 4)
# QUARANTINE: nothing is decided on arrival. A listing is inserted as 'held' and
# the held-listings worker evaluates it. In fast mode (QUARANTINE_SECONDS=0, default),
# the listing is immediately due upon arrival (<1ms) and processed in real time.
# Setting QUARANTINE_SECONDS > 0 restores the hold buffer (e.g. 100s for burst dedup).
QUARANTINE_SECONDS = get_int_env("QUARANTINE_SECONDS", 0)
# Stand-in text stored for a media-only post (no caption). It is a marker, not
# content: the held-listings worker re-detects media-only posts by this prefix
# long after the original Telegram event is gone, so it must stay in one place.
MEDIA_ONLY_MARKER = "[📷 Media-only post — no text caption]"
# Startup stale-body rephrase sweep (REPHR-1): bounded to a small batch of
# listings older than a few minutes, so restart recovery never becomes an
# unbounded AI batch and never races messages the live pipeline is still
# holding in-flight. AI results are cached per fingerprint anyway (ai_cache).
REPHRASE_SWEEP_LIMIT = get_int_env("REPHRASE_SWEEP_LIMIT", 50)
REPHRASE_SWEEP_MIN_AGE_SECONDS = get_int_env("REPHRASE_SWEEP_MIN_AGE_SECONDS", 120)
# Destination forwarding (DEST-1): the worker runs independently of the publish
# path so a slow/flooded destination never slows main-channel publishing. The
# flood budget bounds how long ONE destination may sleep before the worker
# defers it (marked transient-failed with backoff) and moves on to the rest.
FORWARD_FLOODWAIT_BUDGET_SECONDS = get_float_env("FORWARD_FLOODWAIT_BUDGET_SECONDS", 60)
# DEST-2: ceiling on a throttle deferral. A FloodWait can ask for hours; the row
# simply waits for the account to cool down, and is never charged a retry for it.
FORWARD_FLOODWAIT_MAX_DEFERRAL_SECONDS = get_int_env("FORWARD_FLOODWAIT_MAX_DEFERRAL_SECONDS", 3600)
FORWARD_WORKER_INTERVAL = get_float_env("FORWARD_WORKER_INTERVAL", 0.5)
# Pause between each destination forward within one drain pass. Keeps a single
# listing from burst-forwarding to every destination back-to-back, which is what
# triggers Telegram flood-limits / spam restrictions on the acting account.
FORWARD_PACING_SECONDS = get_float_env("FORWARD_PACING_SECONDS", 1.0)
# PEER_FLOOD circuit breaker: a spam-restricted forwarder is skipped entirely
# for this long (Telegram gives no duration; @SpamBot is the source of truth),
# while healthy forwarders keep delivering. The main account never silently
# takes over when forwarders are configured but none is healthy.
FORWARD_PEER_FLOOD_COOLDOWN_SECONDS = get_int_env(
    "FORWARD_PEER_FLOOD_COOLDOWN_SECONDS", 21600
)
# F21: queued forwards older than this expire on resume/sweep instead of
# exploding a stale backlog into a group. 0 disables expiry.
DESTINATION_PENDING_MAX_AGE_HOURS = get_float_env(
    "DESTINATION_PENDING_MAX_AGE_HOURS", 12
)
# F7/F8: how often the forwarding worker reconciles (missing fan-out rows,
# stale forwarding claims, sold/expired queue cleanup).
FORWARD_RECONCILE_INTERVAL_SECONDS = get_float_env(
    "FORWARD_RECONCILE_INTERVAL_SECONDS", 60
)
FORWARD_STALE_CLAIM_GRACE_SECONDS = get_int_env(
    "FORWARD_STALE_CLAIM_GRACE_SECONDS", 300
)
# Periodic destination auto-discovery + auto-join check: inventory groups
# forwarder accounts are in, register writable ones as destinations and
# cascade-join the other forwarders. Every 12 hours (plus once at startup).
# The main/admin account is never a sync subject.
DESTINATION_DISCOVER_INTERVAL_SECONDS = get_float_env(
    "DESTINATION_DISCOVER_INTERVAL_SECONDS", 43200
)
# Poison-row bound for approved publishes: exponential backoff between
# attempts, then quarantine in the failed queue + admin alert.
APPROVED_PUBLISH_MAX_ATTEMPTS = get_int_env("APPROVED_PUBLISH_MAX_ATTEMPTS", 5)
APPROVED_PUBLISH_RETRY_BASE_SECONDS = get_int_env(
    "APPROVED_PUBLISH_RETRY_BASE_SECONDS", 30
)
APPROVED_PUBLISH_RETRY_CAP_SECONDS = get_int_env(
    "APPROVED_PUBLISH_RETRY_CAP_SECONDS", 3600
)
# Optional dedicated forward-only account (DEST-ROUTE): a second Telethon session
# that forwards messages to destinations. By default, when active, it forwards to
# ALL active destinations so newly joined groups are handled automatically without
# having to wait for the main account.
# Empty FORWARD_SESSION_NAME disables the second account entirely.
FORWARD_SESSION_NAME = os.environ.get("FORWARD_SESSION_NAME", "").strip() or None
FORWARD_SESSION_NAMES = [
    s.strip() for s in os.environ.get("FORWARD_SESSION_NAMES", "").split(",")
    if s.strip()
]
# Runtime pool of active forwarder accounts for cascading delivery
forward_clients_pool: List[TelegramClient] = []

FORWARD_SESSION_DESTINATIONS = {
    chat.strip() for chat in os.environ.get("FORWARD_SESSION_DESTINATIONS", "").split(",")
    if chat.strip()
}
FORWARD_SESSION_RESTRICT = os.environ.get("FORWARD_SESSION_RESTRICT", "0").strip().lower() in (
    "1", "true", "yes"
)

# Errors that will never succeed on retry: reporting them as the queue's final
# state (failed) beats grinding retries forever (DEST-1).
PERMANENT_FORWARD_ERRORS = (
    ChatWriteForbiddenError,
    ChatAdminRequiredError,
    UserBannedInChannelError,
    UserKickedError,
    ChatIdInvalidError,
    PeerIdInvalidError,
    UsernameNotOccupiedError,
    ChannelInvalidError,
    ChannelPrivateError,
)

# ---------------------------------------------------------------------------
# Event-driven worker triggers: replaces 3-5s polling with instant wakeups (<1ms)
# ---------------------------------------------------------------------------
_wake_held_worker: Optional[asyncio.Event] = None
_wake_approved_worker: Optional[asyncio.Event] = None
_wake_forward_worker: Optional[asyncio.Event] = None




# Manual mode (`python main.py --manual`): start the admin bot + user client
# ONLY. No listener, no auto-publish, no backfill, no supplier resolution —
# the admin reviews and publishes everything. Approvals drain the queue worker.
MANUAL_MODE = "--manual" in sys.argv

# BACKFILL-1: optional startup sweep re-ingesting supplier messages that
# arrived after each supplier's high-water mark (downtime / dropped-handler
# recovery, per docs/ONBOARDING.md). Off unless BACKFILL_ON_START=1.
BACKFILL_ON_START = os.environ.get("BACKFILL_ON_START", "") == "1"
try:
    BACKFILL_MAX_PER_SUPPLIER = get_int_env("BACKFILL_MAX_PER_SUPPLIER", 200)
except (TypeError, ValueError):
    BACKFILL_MAX_PER_SUPPLIER = 200

# Parse source channels list from comma-separated string
SOURCE_CHANNELS_RAW = os.environ.get("SOURCE_CHANNELS", "")
SOURCE_CHANNELS = [
    ch.strip() for ch in SOURCE_CHANNELS_RAW.split(",") if ch.strip()
]

SESSION_NAME = "monitor_session"
LOG_FILE = "monitor.log"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logger = logging.getLogger("monitor")
logger.setLevel(logging.INFO)
logger.handlers = []

formatter = logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")

console_handler = logging.StreamHandler(sys.stdout)
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)

file_handler = RotatingFileHandler(
    LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
)
file_handler.setFormatter(formatter)
file_handler.addFilter(SecretRedactingFilter())
secure_file_permissions(LOG_FILE)
logger.addHandler(file_handler)

# Route admin_bot logs to file and console (also fixes the admin_bot INFO level)
admin_bot_logger = logging.getLogger("admin_bot")
admin_bot_logger.setLevel(logging.INFO)
admin_bot_logger.handlers = []
admin_bot_logger.addHandler(console_handler)
admin_bot_logger.addHandler(file_handler)

# Route ai_rephraser logs to file and console so AI failures (timeouts,
# empty returns, JSON validation errors) are visible in monitor.log.
ai_logger = logging.getLogger("ai_rephraser")
ai_logger.setLevel(logging.INFO)
ai_logger.handlers = []
ai_logger.addHandler(console_handler)
ai_logger.addHandler(file_handler)

# ---------------------------------------------------------------------------
# Single-instance guard (Windows named mutex)
# ---------------------------------------------------------------------------
# The venv launcher shim (venv\Scripts\python.exe) spawns the real base
# interpreter without ever executing this module's body, so the guard only runs
# inside the actual bot process. It therefore never falsely flags the normal
# shim -> interpreter pair as a duplicate.
_INSTANCE_MUTEX_NAME = "AidikycTeleMonitorRepublisher_1"
_instance_mutex_handle = None
_INSTANCE_LOCK_FILE = ".monitor.lock"


def _arm_posix_instance_guard() -> None:
    """Take an exclusive flock on a lock file (the production Linux host)."""
    global _instance_mutex_handle
    import fcntl

    lock_path = os.path.join(os.path.dirname(os.path.abspath(LOG_FILE)), _INSTANCE_LOCK_FILE)
    handle = open(lock_path, "a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        logger.error(
            "Another monitor instance already holds %s. "
            "This duplicate launch will exit to avoid double-processing.",
            lock_path,
        )
        raise SystemExit(1)
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    # The fd must stay open for the life of the process: closing it drops the
    # lock, so it is intentionally never closed and lives on the module.
    _instance_mutex_handle = handle
    logger.info("Single-instance guard armed (%s).", lock_path)


def arm_single_instance_guard() -> None:
    """Exit immediately if another real bot instance is already running."""
    global _instance_mutex_handle
    if os.name != "nt":
        try:
            _arm_posix_instance_guard()
        except SystemExit:
            raise
        except (ImportError, AttributeError, OSError):
            logger.warning("Single-instance guard unavailable; continuing without it.")
        return
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ERROR_ALREADY_EXISTS = 183
        _instance_mutex_handle = kernel32.CreateMutexW(None, False, _INSTANCE_MUTEX_NAME)
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            logger.error(
                "Another monitor instance is already running. "
                "This duplicate launch will exit to avoid double-processing."
            )
            raise SystemExit(1)
        logger.info("Single-instance guard armed (only one bot may run).")
    except (ImportError, AttributeError, OSError):
        logger.warning("Single-instance guard unavailable; continuing without it.")


class PublishError(Exception):
    """Raised when a listing could not be published after all retries."""


# F5: publish landed-or-not could not be verified; claim stays for recovery.
PublishUnknownError = publish_guard.PublishUnknownError
# Shared with pipeline.publish / admin approve: defer, never fail (F29).
PublishFloodWaitError = publish_guard.PublishFloodWaitError


# All destination publishes (auto-publish, worker, admin-approve) go through
# publish_guard.throttle() so they are serialized + rate-limited by ONE lock.
# The legacy module-level _publish_lock/_throttle_publish were removed in favor
# of publish_guard (fixes CONC-1: the lock was defined but never used).


def _validate_config() -> None:
    """Fail fast with clear messages when critical env vars are missing."""
    errors: List[str] = []
    publish_guard.set_publish_interval(PUBLISH_INTERVAL)
    try:
        from core.config import validate_startup_config
        schema_errors = validate_startup_config()
        if schema_errors:
            errors.extend(schema_errors)
    except Exception as exc:
        logger.debug("Schema config validation check error: %s", exc)
    if not API_ID:
        errors.append("API_ID is missing/0 (get it from https://my.telegram.org)")
    if not API_HASH:
        errors.append("API_HASH is missing in .env")
    if not (DEST_CHANNEL or db.get_dest_channel()):
        errors.append("DEST_CHANNEL is missing in .env")
    # PRIC-1: no price multiplier exists anymore; nothing to validate.
    if errors:
        for err in errors:
            logger.error("Configuration error: %s", err)
        raise SystemExit(
            "Fatal: critical environment configuration missing. Fix .env and restart."
        )

    warnings = []
    if not BOT_TOKEN:
        warnings.append("BOT_TOKEN missing — admin bot disabled (auto-publish still works)")
    if not ADMIN_USER_ID:
        warnings.append("ADMIN_USER_ID missing — approval prompts won't be delivered")
    if not CONTACT_USERNAME:
        warnings.append("CONTACT_USERNAME missing — posts will ship without an order line")
    for w in warnings:
        logger.warning("Configuration warning: %s", w)






# ---------------------------------------------------------------------------
# Publish helpers (retry + flood-wait + throttle)
# ---------------------------------------------------------------------------


_in_flight_group_joins: set = set()






# ---------------------------------------------------------------------------
# Background workers
# ---------------------------------------------------------------------------


# Lazy re-exports (PEP 562): the split modules import this hub for shared
# state/config, so importing them here at top level would be circular and
# crash when a submodule is imported first. Names resolve on first access.
_LAZY_REEXPORTS = {
    "_supplier_cache_by_chat_id": ("pipeline.ingest", "_supplier_cache_by_chat_id"),
    "_supplier_cache_by_username": ("pipeline.ingest", "_supplier_cache_by_username"),
    "get_wake_held_worker": ("pipeline.health", "get_wake_held_worker"),
    "wake_held_worker": ("pipeline.health", "wake_held_worker"),
    "get_wake_approved_worker": ("pipeline.health", "get_wake_approved_worker"),
    "wake_approved_worker": ("pipeline.health", "wake_approved_worker"),
    "get_wake_forward_worker": ("pipeline.health", "get_wake_forward_worker"),
    "wake_forward_worker": ("pipeline.health", "wake_forward_worker"),
    "_wait_or_wake": ("pipeline.health", "_wait_or_wake"),
    "_mark_activity": ("pipeline.health", "_mark_activity"),
    "_mark_publish": ("pipeline.health", "_mark_publish"),
    "_record_failure": ("pipeline.health", "_record_failure"),
    "_mark_worker_heartbeat": ("pipeline.health", "_mark_worker_heartbeat"),
    "_note_worker_failure": ("pipeline.health", "_note_worker_failure"),
    "_clear_worker_failure": ("pipeline.health", "_clear_worker_failure"),
    "_stuck_workers": ("pipeline.health", "_stuck_workers"),
    "_alert_stuck_workers": ("pipeline.health", "_alert_stuck_workers"),
    "_report_destination_health": ("pipeline.health", "_report_destination_health"),
    "_runtime_health_suffix": ("pipeline.health", "_runtime_health_suffix"),
    "_supplier_label": ("pipeline.evaluate", "_supplier_label"),
    "_evaluate_listing": ("pipeline.evaluate", "_evaluate_listing"),
    "process_edited_message": ("pipeline.evaluate", "process_edited_message"),
    "process_deleted_message": ("pipeline.evaluate", "process_deleted_message"),
    "resolve_listing_header": ("pipeline.publish", "resolve_listing_header"),
    "_handle_unclaimed_auto_publish": ("pipeline.publish", "_handle_unclaimed_auto_publish"),
    "publish_to_destination": ("pipeline.publish", "publish_to_destination"),
    "_alert_admin_on_skip": ("pipeline.publish", "_alert_admin_on_skip"),
    "_alert_admin_duplicate_at_publish": ("pipeline.publish", "_alert_admin_duplicate_at_publish"),
    "_alert_admin_on_published": ("pipeline.publish", "_alert_admin_on_published"),
    "enqueue_destination_forwardings": ("pipeline.publish", "enqueue_destination_forwardings"),
    "_drain_forward_queue": ("pipeline.publish", "_drain_forward_queue"),
    "_warn_if_zero_suppliers_resolved": ("pipeline.ingest", "_warn_if_zero_suppliers_resolved"),
    "resolve_supplier_entities": ("pipeline.ingest", "resolve_supplier_entities"),
    "invalidate_supplier_cache": ("pipeline.ingest", "invalidate_supplier_cache"),
    "resolve_supplier_for_event": ("pipeline.ingest", "resolve_supplier_for_event"),
    "handle_joined_destination_group": ("pipeline.ingest", "handle_joined_destination_group"),
    "sync_destinations_from_forward_client": ("pipeline.ingest", "sync_destinations_from_forward_client"),
    "forwarding_worker": ("pipeline.ingest", "forwarding_worker"),
    "process_supplier_message": ("pipeline.ingest", "process_supplier_message"),
    "run_backfill": ("pipeline.ingest", "run_backfill"),
    "supplier_resolution_worker": ("pipeline.workers", "supplier_resolution_worker"),
    "held_listings_worker": ("pipeline.workers", "held_listings_worker"),
    "approved_listings_worker": ("pipeline.workers", "approved_listings_worker"),
    "health_check_worker": ("pipeline.workers", "health_check_worker"),
    "retention_worker": ("pipeline.workers", "retention_worker"),
    "backup_worker": ("pipeline.workers", "backup_worker"),
    "rephrase_unpublished": ("pipeline.workers", "rephrase_unpublished"),
    "attach_forward_client_listeners": ("pipeline.workers", "attach_forward_client_listeners"),
    "_prewarm_dialogs_cache": ("pipeline.workers", "_prewarm_dialogs_cache"),
}


def __getattr__(name):
    try:
        module_name, attr = _LAZY_REEXPORTS[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    import importlib

    value = getattr(importlib.import_module(module_name), attr)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY_REEXPORTS))

from core.runtime import check_can_write_to_destination, leave_destination_chat  # noqa: F401

_LAST_DEST_HEALTH_REPORT: float = 0.0

async def main() -> None:
    from pipeline.evaluate import _evaluate_listing
    from pipeline.ingest import _supplier_cache_by_chat_id, _supplier_cache_by_username, _warn_if_zero_suppliers_resolved, forwarding_worker, resolve_supplier_entities, run_backfill
    from pipeline.workers import approved_listings_worker, backup_worker, health_check_worker, held_listings_worker, rephrase_unpublished, retention_worker, supplier_resolution_worker
    enforce_process_umask()
    _validate_config()
    # MIGRATION-1: init_db is the only startup step that is not individually
    # guarded. If it raises, the process dies before the listener connects and
    # systemd reports an opaque restart loop. Fail loudly, but keep the explicit
    # log so the cause is obvious in the journal.
    try:
        db.init_db()
    except Exception:
        logger.exception("Database initialization failed at startup")
        raise
    # The version marker can agree with the code while the schema disagrees with
    # both, so verify the columns the workers depend on instead of trusting it.
    missing = db.verify_schema()
    if missing:
        logger.error(
            "LISTINGS SCHEMA OUT OF SYNC: missing column(s) %s after migration. "
            "Ingest and the held-listings worker will fail. Check the init_db "
            "traceback above.",
            ", ".join(missing),
        )
    else:
        logger.info("Listings schema verified (hold_until, duplicate_of present).")
    try:
        norm_result = db.normalize_supplier_channel_ids()
        if norm_result["normalized"] or norm_result["merged"]:
            logger.warning(
                "Supplier channel-id normalization: re-marked %d bare id(s), "
                "merged %d row(s) into canonical rows (legacy bare ids fixed "
                "to -100... marked form).",
                norm_result["normalized"],
                norm_result["merged"],
            )
    except Exception:
        logger.exception("Could not normalize legacy supplier channel ids at startup")
    try:
        db.prune_ai_cache(AI_CACHE_TTL_HOURS)
    except Exception:
        logger.exception("Could not prune AI analysis cache at startup")
    try:
        unresolved_reset = db.reset_unresolved_forwardings()
        if unresolved_reset:
            logger.info("Reset %d forwardings with resolution errors for immediate retry.", unresolved_reset)
    except Exception:
        logger.exception("Could not reset unresolved forwardings at startup")
    try:
        stale_forward_reset = db.reset_stale_forward_claims()
        if stale_forward_reset:
            logger.info(
                "Reset %d stale forwarding claims (crash-recovered); they will be "
                "verified against their destinations before any re-forward.",
                stale_forward_reset,
            )
    except Exception:
        logger.exception("Could not reset stale forwarding claims at startup")
    try:
        # F7: a crash between 'published' and fan-out queueing must not lose
        # the forwards; reconcile once at startup, then periodically in the
        # forwarding worker.
        reconcile_counts = db.reconcile_forwardings(
            max_age_hours=DESTINATION_PENDING_MAX_AGE_HOURS,
            stale_claim_grace_seconds=FORWARD_STALE_CLAIM_GRACE_SECONDS,
        )
        if any(reconcile_counts.values()):
            logger.info("Startup forwarding reconciliation: %s", reconcile_counts)
    except Exception:
        logger.exception("Startup forwarding reconciliation failed")
    env_seed_notice = db.validate_env_seed_config(SOURCE_CHANNELS_RAW)
    if env_seed_notice:
        logger.warning("%s", env_seed_notice)
    env_seed_result = db.ensure_env_seed(SOURCE_CHANNELS)
    logger.info(
        "Env seeding: state=%s seeded=%s migrated=%s — .env is NOT consulted again "
        "unless /reseed_from_env is run manually.",
        env_seed_result["state"],
        env_seed_result["seeded"],
        env_seed_result.get("migrated", False),
    )
    ai_rephraser.init_groq(GROQ_API_KEY)

    stop_event = asyncio.Event()

    # User client for monitoring and publishing
    user_client = TelegramClient(
        SESSION_NAME,
        API_ID,
        API_HASH,
        connection_retries=None,
        retry_delay=2,
        auto_reconnect=True,
    )
    user_client.flood_sleep_threshold = 0

    # Optional admin bot client
    bot_client: Optional[TelegramClient] = None

    # Register user client event handlers — skipped entirely in manual mode,
    # where ingestion / auto-publish must not run (the admin publishes only).
    if not MANUAL_MODE:
        @user_client.on(events.NewMessage)
        async def on_new_message(event):
            from pipeline.ingest import process_supplier_message, resolve_supplier_for_event
            try:
                supplier = await resolve_supplier_for_event(event)
                if supplier:
                    await db.run_async(
                        db.set_setting, "last_inbound_at", datetime.now(timezone.utc).isoformat()
                    )
                    await process_supplier_message(user_client, bot_client, supplier, event.message)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error processing new message %s", getattr(event.message, "id", None))

        @user_client.on(events.MessageEdited)
        async def on_message_edited(event):
            from pipeline.evaluate import process_edited_message
            try:
                await process_edited_message(user_client, event, bot_client)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error processing edited message %s", getattr(event.message, "id", None))

        @user_client.on(events.MessageDeleted)
        async def on_message_deleted(event):
            from pipeline.evaluate import process_deleted_message
            try:
                await process_deleted_message(event)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error processing deleted message")

    async def _start_admin_bot() -> None:
        from pipeline.health import wake_approved_worker, wake_forward_worker
        nonlocal bot_client
        if BOT_TOKEN:
            try:
                def _on_supplier_changed() -> None:
                    from pipeline.ingest import invalidate_supplier_cache
                    invalidate_supplier_cache()

                bot_client = await admin_bot.create_admin_bot_client()
                admin_bot.set_user_client(user_client)
                admin_bot.set_on_approve_callback(wake_approved_worker)
                admin_bot.set_on_forward_callback(wake_forward_worker)
                admin_bot.set_on_supplier_change_callback(_on_supplier_changed)
                logger.info("Admin bot integrated successfully.")
                from core.runtime import setup_telegram_error_handler
                setup_telegram_error_handler(bot_client, ADMIN_USER_ID)
            except Exception:
                logger.exception("Failed to start integrated admin bot; continuing with user listener only.")

    # Start bot and user clients concurrently for instant connection
    await asyncio.gather(_start_admin_bot(), user_client.start())
    secure_file_permissions(f"{SESSION_NAME}.session")

    # Task 8 & 7: Concurrent checks (Telegram Premium + Groq model)
    async def _check_user_premium() -> None:
        try:
            me = await user_client.get_me()
            is_premium = bool(getattr(me, "premium", False))
            if not is_premium:
                logger.warning("=" * 65)
                logger.warning("WARNING: Telethon user client is NOT Telegram Premium!")
                logger.warning("Custom emoji headers and flags may not render properly.")
                logger.warning("=" * 65)
            await db.run_async(db.set_setting, "user_client_premium", "1" if is_premium else "0")
        except Exception as exc:
            logger.warning("Could not check user client premium status: %s", exc)

    async def _check_groq_model() -> None:
        if GROQ_API_KEY:
            try:
                await ai_rephraser.verify_model_available()
            except Exception as exc:
                logger.warning("Groq model check failed: %s", exc)

    await asyncio.gather(_check_user_premium(), _check_groq_model())

    # Task 5: Startup crash recovery sweep for stale 'received' listings
    try:
        startup_stale = await db.run_async(db.claim_stale_received_listing, 120, 10)
        for stale in startup_stale:
            logger.info("Startup crash recovery for received listing #%s", stale["id"])
            await _evaluate_listing(user_client, bot_client, stale)
    except Exception as exc:
        logger.warning("Startup crash recovery sweep failed: %s", exc)

    # BACKFILL-1: optional startup recovery sweep for supplier messages missed
    # while the monitor was down (docs/ONBOARDING.md documents BACKFILL_ON_START).
    if BACKFILL_ON_START and not MANUAL_MODE:
        try:
            backfill_summary = await run_backfill(user_client, bot_client)
            logger.info("Startup backfill finished: %s", backfill_summary)
        except Exception:
            logger.exception("Startup backfill sweep failed")

    # Cascading Forwarder Accounts Pool (DEST-ROUTE): Telethon sessions
    # whose job is forwarding posts to destination groups.
    global forward_clients_pool
    forward_clients_pool = []

    try:
        all_db_accounts = await db.run_async(db.list_forward_accounts)
    except Exception:
        all_db_accounts = []
    known_sessions = {a["session_name"] for a in all_db_accounts}
    active_sessions = [
        a["session_name"] for a in all_db_accounts if a.get("active")
    ]

    env_sessions = list(FORWARD_SESSION_NAMES)
    if FORWARD_SESSION_NAME and FORWARD_SESSION_NAME not in env_sessions:
        env_sessions.append(FORWARD_SESSION_NAME)

    for env_s in env_sessions:
        if env_s == SESSION_NAME:
            logger.warning(
                "FORWARD_SESSION_NAMES contains the main session %s; "
                "refusing to add the main account as a forwarder.", env_s,
            )
            continue
        if env_s in known_sessions:
            # DB state wins: a paused/removed-from-pool account that env
            # still lists must not silently reactivate on restart. (A
            # fully removed account has no row, so env re-adds it — the
            # remove flow warns about exactly that.)
            continue
        active_sessions.append(env_s)
        try:
            await db.run_async(db.add_forward_account, env_s, None, None, None, True)
        except Exception:
            pass

    forward_client: Optional[TelegramClient] = None
    main_user_id = None
    try:
        _main_me = await user_client.get_me()
        main_user_id = getattr(_main_me, "id", None)
    except Exception:
        main_user_id = None
    seen_forwarder_user_ids: set = set()

    async def _init_forward_client(s_name: str) -> Optional[TelegramClient]:
        from pipeline.workers import _prewarm_dialogs_cache, attach_forward_client_listeners
        import services.forwarders_manager as fwd_mgr
        try:
            fc = TelegramClient(s_name, API_ID, API_HASH)
            await fc.connect()
            secure_file_permissions(f"{s_name}.session")
            # Identity/health gate: unauthorized/dead sessions, duplicates
            # of an account already in the pool, and the main account
            # itself are recorded, alerted, and kept OUT of the pool.
            probe = await fwd_mgr.check_and_record_account_health(
                fc, s_name, bot_client=bot_client,
                admin_user_id=ADMIN_USER_ID, main_user_id=main_user_id,
                seen_user_ids=seen_forwarder_user_ids,
            )
            if probe["status"] != "ok":
                logger.warning(
                    "Forward client %s is %s (%s); skipping.",
                    s_name, probe["status"], probe["reason"],
                )
                await fc.disconnect()
                return None
            if probe["user_id"]:
                seen_forwarder_user_ids.add(probe["user_id"])
            _spawn_background(_prewarm_dialogs_cache(fc, 200, f"forward-client {s_name}"))
            attach_forward_client_listeners(fc, bot_client)
            logger.info("Forward-dedicated client connected (%s); added to cascading pool.", s_name)
            return fc
        except Exception:
            logger.exception("Could not start forward-dedicated client %s", s_name)
            try:
                await db.run_async(
                    db.set_forward_account_status, s_name, "offline",
                    reason="startup connect failed",
                )
            except Exception:
                pass
            return None

    # Sequential: duplicate detection needs each identity before the next.
    for s_name in active_sessions:
        fc = await _init_forward_client(s_name)
        if fc is not None:
            forward_clients_pool.append(fc)

    if forward_clients_pool:
        forward_client = forward_clients_pool[0]
        admin_bot.set_forward_clients(forward_clients_pool)
    else:
        admin_bot.set_forward_clients([])

    # Ensure user client dialogs/pts are synchronized before message ingestion
    try:
        import services.forwarders_manager as _fwd_mgr_dialogs

        await _fwd_mgr_dialogs.all_dialogs(user_client)
        logger.info("Warmed up user client dialogs cache.")
    except Exception as exc:
        logger.warning("Could not pre-warm user client dialogs cache: %s", exc)

    if MANUAL_MODE:
        # Manual mode: no supplier resolution, no ingestion, no auto-publish —
        # just the user client + admin bot ready for approval work.
        logger.info(
            "MANUAL MODE active: admin bot + user client online. "
            "Ingestion/auto-publish disabled. Publishing to %s",
            DEST_CHANNEL,
        )
        if bot_client and ADMIN_USER_ID:
            try:
                await bot_client.send_message(
                    ADMIN_USER_ID,
                    texts.MANUAL_MODE_ONLINE,
                )
            except Exception:
                logger.exception("Could not send manual-mode notice")
    else:
        # Pre-populate fast supplier lookup cache from SQLite
        active_suppliers = db.list_suppliers(active_only=True, db_path=db.DEFAULT_DB_PATH)
        for s in active_suppliers:
            cid = s.get("channel_id")
            if cid is not None:
                _supplier_cache_by_chat_id[cid] = s
                norm = db.normalize_channel_id(cid)
                if norm is not None:
                    _supplier_cache_by_chat_id[norm] = s
            uname = s.get("channel_username")
            if uname and not db.is_numeric_identifier(uname):
                _supplier_cache_by_username[uname.strip().lstrip("@").lower()] = s

        # Fast startup resolution: resolve only suppliers lacking a numeric channel_id.
        # Known channels already stored with a channel_id are verified instantly from SQLite,
        # avoiding dozens of sequential MTProto RPC calls that stall restarts for 30+ seconds.
        unresolved_suppliers = db.get_unresolved_suppliers(active_only=True)
        if unresolved_suppliers:
            await resolve_supplier_entities(user_client, only_unresolved=True)

        active_total = len(active_suppliers)
        resolved_ok = sum(1 for s in active_suppliers if s.get("channel_id") is not None)
        await _warn_if_zero_suppliers_resolved(
            bot_client, active_total, resolved_ok
        )

        # In background, lazily refresh display names and validate all suppliers
        _spawn_background(resolve_supplier_entities(user_client, only_unresolved=False))

        try:
            dedupe_result = await asyncio.get_running_loop().run_in_executor(
                None, db.dedupe_suppliers
            )
            if dedupe_result.get("merges") and bot_client and ADMIN_USER_ID:
                try:
                    await bot_client.send_message(
                        ADMIN_USER_ID,
                        texts.STARTUP_DEDUPE.format(
                            merges=len(dedupe_result['merges']),
                            removed=dedupe_result['rows_removed'],
                        ),
                    )
                except Exception:
                    logger.exception("Could not DM admin about supplier dedupe")
        except Exception:
            logger.exception("Startup supplier dedupe failed")

        logger.info(
            "User listener connected. Monitoring %s configured suppliers, publishing to %s",
            active_total,
            DEST_CHANNEL,
        )

        # Startup ping: an immediate DM proves the bot is online AND that it can send.
        # Kept best-effort so a failure here never blocks the monitor.
        if bot_client and ADMIN_USER_ID:
            try:
                await bot_client.send_message(
                    ADMIN_USER_ID,
                    texts.BOT_ONLINE,
                    buttons=admin_bot._home_keyboard(),
                )
                logger.info("Sent online notice to admin %s", ADMIN_USER_ID)
            except Exception:
                logger.exception("Could not send startup online notice")

    # Start background workers
    # The held worker is registered FIRST and unconditionally: it is what makes
    # dedup correct, so it must be running whenever the pipeline is.
    held_task = asyncio.create_task(
        held_listings_worker(user_client, stop_event, bot_client)
    )
    worker_task = asyncio.create_task(approved_listings_worker(user_client, stop_event, bot_client))
    forward_task = asyncio.create_task(
        forwarding_worker(
            user_client, stop_event,
            forward_client=forward_clients_pool or forward_client,
            bot_client=bot_client,
        )
    )
    retention_task = asyncio.create_task(retention_worker(stop_event))
    backup_task = asyncio.create_task(backup_worker(stop_event))
    from services.healthcheck import healthcheck_worker

    ping_task = asyncio.create_task(healthcheck_worker(stop_event))
    health_task = None
    resolve_task = None
    rephrase_task = None
    if not MANUAL_MODE:
        health_task = asyncio.create_task(health_check_worker(stop_event, bot_client))
        resolve_task = asyncio.create_task(
            supplier_resolution_worker(user_client, bot_client, stop_event)
        )
        rephrase_task = asyncio.create_task(rephrase_unpublished())

    # Reconnect loop with capped backoff
    backoff = 10
    try:
        while not stop_event.is_set():
            try:
                await user_client.run_until_disconnected()
                if stop_event.is_set():
                    break
                logger.warning(
                    "Listener client disconnected cleanly. Reconnecting in %ss...",
                    backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)
                if not user_client.is_connected():
                    try:
                        await user_client.connect()
                    except Exception as conn_err:
                        logger.warning("Reconnect attempt error: %s", conn_err)
            except asyncio.CancelledError:
                break
            except Exception:
                if stop_event.is_set():
                    break
                logger.exception(
                    "Listener client disconnected unexpectedly. Reconnecting in %ss...",
                    backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 120)
                try:
                    if not user_client.is_connected():
                        await user_client.connect()
                except Exception as conn_err:
                    logger.warning("Reconnect attempt error: %s", conn_err)
    finally:
        logger.info("Shutting down workers and clients...")
        stop_event.set()
        held_task.cancel()
        worker_task.cancel()
        forward_task.cancel()
        retention_task.cancel()
        backup_task.cancel()
        ping_task.cancel()
        for task in (health_task, resolve_task, rephrase_task):
            if task is not None:
                task.cancel()
        # SHUT-1: actually await the cancelled tasks so their finally-blocks and
        # DB connection check-ins complete instead of leaking as orphans.
        pending_tasks = [held_task, worker_task, forward_task, retention_task, backup_task]
        for task in (health_task, resolve_task, rephrase_task):
            if task is not None:
                pending_tasks.append(task)
        # SHUT-2 / TASK-1: the skip-digest worker and the admin bot's tracked
        # fire-and-forget jobs (QR-login watchers, destination auto-join runs)
        # are cancelled here too; without this they outlived the monitor and
        # kept the disconnected bot client busy as orphan tasks.
        digest_task = getattr(admin_bot, "_skip_digest_task", None)
        if digest_task is not None:
            digest_task.cancel()
            pending_tasks.append(digest_task)
        pending_tasks.extend(cancel_tracked_background_tasks())
        pending_tasks.extend(admin_bot.cancel_tracked_background_tasks())
        try:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        except Exception:
            logger.exception("Error awaiting background task shutdown")
        if bot_client:
            try:
                await bot_client.disconnect()
            except Exception:
                logger.exception("Error disconnecting admin bot client")
        for fc in forward_clients_pool:
            try:
                await fc.disconnect()
            except Exception:
                logger.exception("Error disconnecting forward-dedicated client")
        if forward_client and forward_client not in forward_clients_pool:
            try:
                await forward_client.disconnect()
            except Exception:
                pass
        try:
            await user_client.disconnect()
        except Exception:
            logger.exception("Error disconnecting user client")


if __name__ == "__main__":
    arm_single_instance_guard()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Monitor stopped by user.")
    except SystemExit:
        raise
    except Exception:
        logger.exception("Fatal error in monitor execution")
