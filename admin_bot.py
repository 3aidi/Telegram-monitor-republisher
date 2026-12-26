"""Admin Bot for managing suppliers, checking status, and approving ambiguous listings."""

import asyncio
import logging
import os
import re
import sys
import time
from typing import Dict, List, Optional

from dotenv import load_dotenv
from telethon import TelegramClient, events

import storage.db as db
import pipeline.parser as parser  # noqa: F401  (re-export for admin handlers)
import services.publish_guard as publish_guard  # noqa: F401  (re-export for admin.callbacks)
import core.texts as texts
from core.config import enforce_process_umask, secure_file_permissions
from core.config import get_float_env, get_int_env

load_dotenv()

logger = logging.getLogger("admin_bot")

API_ID = get_int_env("API_ID", 0)
API_HASH = os.environ.get("API_HASH", "")
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
ADMIN_USER_ID = get_int_env("ADMIN_USER_ID", 0)
DEST_CHANNEL = db.get_dest_channel() or os.environ.get("DEST_CHANNEL", "")
CONTACT_USERNAME = os.environ.get("CONTACT_USERNAME", "")


def sync_dest_channel_to_env(channel: str, env_path: Optional[str] = None) -> bool:
    """Update or append DEST_CHANNEL in .env file if it exists."""
    clean_channel = str(channel or "").replace("\r", "").replace("\n", "").strip()
    if not clean_channel:
        return False
    if env_path is None:
        if getattr(db, "DEFAULT_DB_PATH", "monitor.db") != "monitor.db":
            return False
        env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        if not os.path.isfile(env_path):
            return False
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        found = False
        new_lines = []
        for line in lines:
            if re.match(r"^\s*DEST_CHANNEL\s*=", line):
                new_lines.append(f"DEST_CHANNEL={clean_channel}\n")
                found = True
            else:
                new_lines.append(line)
        if not found:
            new_lines.append(f"\nDEST_CHANNEL={clean_channel}\n")
        with open(env_path, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
        return True
    except Exception as exc:
        logger.warning("Could not sync DEST_CHANNEL to %s: %s", env_path, exc)
        return False


def get_dest_channel() -> str:
    """Return the currently configured main destination channel."""
    global DEST_CHANNEL
    return DEST_CHANNEL or db.get_dest_channel() or os.environ.get("DEST_CHANNEL", "")


def _get_main_module():
    """Return the live main orchestrator module without re-importing __main__."""
    mod = sys.modules.get("main")
    if mod is not None:
        return mod
    main_cand = sys.modules.get("__main__")
    if main_cand is not None and hasattr(main_cand, "forward_clients_pool"):
        return main_cand
    import main as main_mod
    return main_mod


def set_dest_channel(channel: str, update_db: bool = True) -> str:
    """Update main destination channel in-memory, in db, and in .env."""
    global DEST_CHANNEL
    clean = str(channel).strip()
    # F18: refuse before mutating any global/env/db state.
    if clean and db.find_destination(clean) is not None:
        raise ValueError(
            "that chat is already a destination — delete it from "
            "Destinations before making it the main channel"
        )
    DEST_CHANNEL = clean
    os.environ["DEST_CHANNEL"] = clean
    if update_db:
        try:
            db.set_dest_channel(clean)
        except Exception as e:
            logger.warning("Could not persist destination channel to db: %s", e)
    for cand in (sys.modules.get("main"), sys.modules.get("__main__")):
        if cand is not None and hasattr(cand, "forward_clients_pool"):
            if getattr(cand, "DEST_CHANNEL", None) != clean:
                cand.DEST_CHANNEL = clean
    sync_dest_channel_to_env(clean)
    return clean

# Statuses in which a listing may still be edited / approved / skipped. Once a
# Event callbacks to notify main workers of actions without polling delay
_on_approve_callback = None
_on_forward_callback = None
_on_supplier_change_callback = None


def set_on_approve_callback(cb) -> None:
    """Register a callback invoked whenever a listing is queued/marked approved."""
    global _on_approve_callback
    _on_approve_callback = cb


def notify_approved() -> None:
    """Instantly wake the approved-listings worker."""
    if _on_approve_callback:
        try:
            _on_approve_callback()
        except Exception:
            pass


def set_on_forward_callback(cb) -> None:
    """Register a callback invoked whenever destination forwardings are enqueued."""
    global _on_forward_callback
    _on_forward_callback = cb


def notify_forward() -> None:
    """Instantly wake the destination-forwarding worker."""
    if _on_forward_callback:
        try:
            _on_forward_callback()
        except Exception:
            pass


def set_on_supplier_change_callback(cb) -> None:
    """Register a callback invoked whenever suppliers are added/updated/deleted."""
    global _on_supplier_change_callback
    _on_supplier_change_callback = cb


def notify_supplier_change() -> None:
    """Invalidate in-memory supplier cache."""
    if _on_supplier_change_callback:
        try:
            _on_supplier_change_callback()
        except Exception:
            pass

# listing leaves this set (published, failed, skipped...) any in-flight admin
# action (edit wizard, Approve tap) must be refused, not silently applied.
EDITABLE_LISTING_STATUSES = ("pending_approval", "pending_review")

# Same dedup window main.py publishes with. Duplicated here (rather than
# imported) because admin_bot is a separate entry point that reads its config
# from the environment directly; the two MUST agree or an approve could apply a
# different duplicate window than the pipeline that queued the listing.
DEDUP_HOURS = get_int_env("DEDUP_HOURS", 8)

# Skip digest: at most once per 10-minute window, only when there are NEW
# skipped messages since the last digest marker (SKIP-1). Each newly-skipped
# message goes out as ONE send_published_alert-style card (with its own
# Re-review + source-link buttons), capped per window so a burst of skips never
# floods the admin. The marker is persisted in app_settings so a restart never
# re-alerts old skips.
SKIP_DIGEST_MIN_INTERVAL = 10 * 60
SKIP_DIGEST_MAX_CARDS = 10
_skip_digest_last_sent = 0.0
_skip_digest_task: Optional[asyncio.Task] = None

# TASK-1: fire-and-forget jobs (QR-login watchers, destination auto-join runs)
# keep a strong reference here so the event loop can never drop them early and
# shutdown can cancel whatever is still running instead of leaking orphans.
_background_tasks: "set[asyncio.Task]" = set()


def _spawn_background(coro) -> asyncio.Task:
    """Create a tracked background task.

    Unlike a bare ``asyncio.create_task`` the task is referenced by a module
    set until it finishes, and ``cancel_tracked_background_tasks`` cancels
    anything still running at shutdown (TASK-1).
    """
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def cancel_tracked_background_tasks() -> List[asyncio.Task]:
    """Cancel every still-running tracked background task.

    Returns the cancelled tasks so the caller (main shutdown) can await them
    and their cleanup code runs before the clients disconnect (TASK-1).
    """
    pending = [t for t in list(_background_tasks) if not t.done()]
    for t in pending:
        t.cancel()
    return pending


# Inbox review session: the card currently on screen shows its position as
# "1/4", "2/4", … where the total is snapshotted when the inbox opens (/pending)
# and "done" counts cards already shown. Falls back to "N remaining" when a new
# listing arrives mid-session or no inbox session is active
_review_session_total: Optional[int] = None
_review_session_done: int = 0

# Pending count last shown on the reply keyboard; None = never sent this run.
# Lets _refresh_home_keyboard skip no-op refreshes.
_pending_label_count = None

# FloodWait budget for interactive admin send/edit actions (shared helper in
# publish_guard). Capped so a large flood can never hang the
# admin bot's event loop indefinitely — on exhaustion the action fails through
# into its existing error path (e.g. re-queue for the worker).
APPROVE_FLOODWAIT_BUDGET_SECONDS = get_float_env("APPROVE_FLOODWAIT_BUDGET_SECONDS", 120)


def listing_is_editable(status: str) -> bool:
    return status in EDITABLE_LISTING_STATUSES

# Global reference to user_client if running unified under main.py
user_client_ref: Optional[TelegramClient] = None
forward_client_ref: Optional[TelegramClient] = None
forward_clients_ref: List[TelegramClient] = []


def set_user_client(client: TelegramClient) -> None:
    """Set reference to the Telethon user client for immediate publishing on approval."""
    global user_client_ref
    user_client_ref = client


def set_forward_clients(clients: List[TelegramClient]) -> None:
    """Set references to the pool of forward-dedicated Telethon clients."""
    global forward_clients_ref, forward_client_ref
    forward_clients_ref = [c for c in clients if c is not None]
    forward_client_ref = forward_clients_ref[0] if forward_clients_ref else None


def add_forward_client(client: TelegramClient) -> None:
    """Add a newly connected forward client to the active pool."""
    global forward_clients_ref, forward_client_ref
    if client and client not in forward_clients_ref:
        forward_clients_ref.append(client)
    if not forward_client_ref and forward_clients_ref:
        forward_client_ref = forward_clients_ref[0]


def remove_forward_client(client: TelegramClient) -> None:
    """Remove a forward client from the active pool."""
    global forward_clients_ref, forward_client_ref
    if client in forward_clients_ref:
        forward_clients_ref.remove(client)
    forward_client_ref = forward_clients_ref[0] if forward_clients_ref else None


def forwarder_identity(client) -> Optional[str]:
    """Stable identity for a forwarder account: its Telethon session name.

    Recorded on each forwarding row (forwardings.forwarded_by) by the forward
    worker, so SOLD cleanup can delete a copy with the account that sent it.
    Returns None when the name cannot be read (mocks, anonymous clients); the
    caller then falls back to the first pool account.
    """
    if client is None:
        return None
    try:
        filename = getattr(getattr(client, "session", None), "filename", None)
    except Exception:
        filename = None
    if filename:
        name = os.path.splitext(os.path.basename(str(filename)))[0]
        if name:
            return name
    for attr in ("session_name", "name"):
        try:
            value = getattr(client, attr, None)
        except Exception:
            value = None
        if isinstance(value, str) and value:
            return value
    return None


def _forward_client_for_identity(identity: Optional[str]) -> Optional[TelegramClient]:
    """Return the live forwarder client whose session name is ``identity``."""
    if not identity:
        return None
    for client in list(forward_clients_ref):
        if client is not None and forwarder_identity(client) == identity:
            return client
    return None




# Home reply keyboard — persistent 1-tap UI. Labels reflect current state.
# Destinations is a reply-keyboard BUTTON, so its tap arrives as plain text that
# must be caught by a text-tap router (exactly like 📋 Sources). The label and
# the router share one constant, so a rename on either side can't silently break
# the button again. The legacy '📤' label is also routed so keyboards rendered
# before the label swap keep working.
DESTINATIONS_BTN = "📥 Destinations"
DESTINATIONS_BTN_LEGACY = "📤 Destinations"
DESTINATIONS_ROUTE_RE = (
    r"^(?:/destinations|"
    + DESTINATIONS_BTN
    + r"|"
    + DESTINATIONS_BTN_LEGACY
    + r")$"
)

# ---------------------------------------------------------------------------
# Custom-emoji headers.
#
# The post header is a short run of custom emoji the admin supplies from this
# bot (currently three, spelling WTB). Headers live in a pool: /headers manages
# it, and each post draws one at random (see db.resolve_header_for_listing,
# which pins the draw to the listing so the preview always matches what
# publishes).
# ---------------------------------------------------------------------------
# Deliberately NOT on any home keyboard, and there is no /addheader: /headers is
# the ONLY entry point, and the ➕ row inside that list is what arms the capture.
# So the Home screen stays the short list of things that get touched constantly,
# and adding a header never needs a command to be remembered.
# The label is kept as a constant because the router still accepts it (a tap from
# an old message, or a keyboard that was cached client-side before the button was
# removed) and because the wizard menu-tap allowlist references it.
HEADERS_BTN = "🅰 Headers"
# Same pattern as Destinations: the label is shared by the router and the
# allowlist, so a rename on one side can't silently break the other.
HEADERS_ROUTE_RE = r"^(?:/headers|" + HEADERS_BTN + r")$"
# Exactly how many custom emoji make up one header. Validated on capture so a
# mis-sent message can never become a half-header.
HEADER_EMOJI_COUNT = 3

# The Menu button contents, as (command, description). Module-level so the list
# is testable — the request below only runs at startup, which never happens in
# tests, so an entry removed here would otherwise be invisible to them.
# Keep in sync with the NewMessage handlers: listing a command here that has no
# handler leaves a dead entry in Telegram's menu.
BOT_MENU = texts.BOT_MENU




from services.fsm import PersistentDict

# Wizard state: sender_id -> {"step": "add" | "edit", ...}
_wizard_state: Dict[int, dict] = PersistentDict(prefix="wiz:")
# Listing drafts: listing_id -> content lines typed by the admin via ✏️ Edit.
_drafts: Dict[int, str] = PersistentDict(prefix="draft:")
# Header undo memory for safe 1-tap recovery
_last_deleted_header: Optional[dict] = None






_PAGE_SIZE = 6
# Published/Skipped: 8/page (Mahmoud, 25 Dec) — compact number grids below
# the table keep 8 rows short.
_LIST_PAGE_SIZE = 8
# Destinations match Sources/Skipped at 6/page: at 15 the list ran to
# ~19 buttons/screen, the last crowded list left in the admin bot.
_DEST_PAGE_SIZE = 6






from core.runtime import (  # noqa: F401  (re-exported for handlers)
    format_destination_health_report,
    leave_destination_chat,
)
# Lazy re-exports (PEP 562): the split modules import this hub for shared
# state/config, so importing them here at top level would be circular and
# crash when a submodule is imported first. Names resolve on first access.
_LAZY_REEXPORTS = {
    "send_approval_prompt": ("admin.notifications", "send_approval_prompt"),
    "_send_listing_card": ("admin.notifications", "_send_listing_card"),
    "send_review_notification": ("admin.notifications", "send_review_notification"),
    "send_edit_rejected_alert": ("admin.notifications", "send_edit_rejected_alert"),
    "send_published_alert": ("admin.notifications", "send_published_alert"),
    "_build_preview_text": ("admin.notifications", "_build_preview_text"),
    "send_skipped_alert": ("admin.notifications", "send_skipped_alert"),
    "skip_digest_worker": ("admin.notifications", "skip_digest_worker"),
    "_listing_with_draft": ("admin.notifications", "_listing_with_draft"),
    "_edit_prompt": ("admin.notifications", "_edit_prompt"),
    "_custom_emoji_spans": ("admin.ui", "_custom_emoji_spans"),
    "_non_emoji_residue": ("admin.ui", "_non_emoji_residue"),
    "_headers_menu_payload": ("admin.ui", "_headers_menu_payload"),
    "_headers_buttons": ("admin.ui", "_headers_buttons"),
    "_headers_delete_picker_payload": ("admin.ui", "_headers_delete_picker_payload"),
    "_home_keyboard": ("admin.ui", "_home_keyboard"),
    "_refresh_home_keyboard": ("admin.ui", "_refresh_home_keyboard"),
    "_source_url": ("admin.ui", "_source_url"),
    "_tgram_chat_link": ("admin.ui", "_tgram_chat_link"),
    "_destination_url": ("admin.ui", "_destination_url"),
    "_channel_view_buttons": ("admin.ui", "_channel_view_buttons"),
    "_message_delete_send": ("admin.ui", "_message_delete_send"),
    "_message_edit_in_place": ("admin.ui", "_message_edit_in_place"),
    "_answer_callback": ("admin.ui", "_answer_callback"),
    "_listing_action_buttons": ("admin.ui", "_listing_action_buttons"),
    "_esc_md": ("admin.ui", "_esc_md"),
    "_esc_html": ("admin.ui", "_esc_html"),
    "_pretty_source": ("admin.ui", "_pretty_source"),
    "_channel_id_from_fwd": ("admin.ui", "_channel_id_from_fwd"),
    "_supplier_ref_from_text": ("admin.suppliers_ui", "_supplier_ref_from_text"),
    "_source_status_icon": ("admin.suppliers_ui", "_source_status_icon"),
    "_entity_display": ("admin.suppliers_ui", "_entity_display"),
    "_edit_supplier_menu": ("admin.suppliers_ui", "_edit_supplier_menu"),
    "_run_add_supplier_flow": ("admin.suppliers_ui", "_run_add_supplier_flow"),
    "_page_window": ("admin.destinations_ui", "_page_window"),
    "_nav_row": ("admin.destinations_ui", "_nav_row"),
    "_page_footer": ("admin.destinations_ui", "_page_footer"),
    "_sources_menu_text": ("admin.destinations_ui", "_sources_menu_text"),
    "_sources_buttons": ("admin.destinations_ui", "_sources_buttons"),
    "_destination_label": ("admin.destinations_ui", "_destination_label"),
    "_destination_markup": ("admin.destinations_ui", "_destination_markup"),
    "_destinations_menu_text": ("admin.destinations_ui", "_destinations_menu_text"),
    "_destinations_buttons": ("admin.destinations_ui", "_destinations_buttons"),
    "_edit_destination_menu": ("admin.destinations_ui", "_edit_destination_menu"),
    "_forwarders_menu_payload": ("admin.destinations_ui", "_forwarders_menu_payload"),
    "_forwarders_remove_picker_payload": ("admin.destinations_ui", "_forwarders_remove_picker_payload"),
    "_run_add_destination_flow": ("admin.destinations_ui", "_run_add_destination_flow"),
    "_run_set_main_channel_flow": ("admin.destinations_ui", "_run_set_main_channel_flow"),
    "_precheck_main_channel": ("admin.destinations_ui", "_precheck_main_channel"),
    "_home_button_row": ("admin.destinations_ui", "_home_button_row"),
    "_home_text": ("admin.destinations_ui", "_home_text"),
    "_home_rich": ("admin.destinations_ui", "_home_rich"),
    "_sources_manage_buttons": ("admin.destinations_ui", "_sources_manage_buttons"),
    "_destinations_manage_buttons": ("admin.destinations_ui", "_destinations_manage_buttons"),
    "_home_inline_keyboard": ("admin.destinations_ui", "_home_inline_keyboard"),
    "_help_text": ("admin.destinations_ui", "_help_text"),
    "_status_report_text": ("admin.destinations_ui", "_status_report_text"),
    "_settings_payload": ("admin.destinations_ui", "_settings_payload"),
    "_status_buttons": ("admin.destinations_ui", "_status_buttons"),
    "_main_channel_display": ("admin.destinations_ui", "_main_channel_display"),
    "_relative_time": ("admin.review", "_relative_time"),
    "_skipped_digest": ("admin.review", "_skipped_digest"),
    "_published_digest": ("admin.review", "_published_digest"),
    "_advance_review": ("admin.review", "_advance_review"),
    "_send_pending_page": ("admin.review", "_send_pending_page"),
    "_post_card": ("admin.review", "_post_card"),
    "_execute_sold": ("admin.review", "_execute_sold"),
    "_reply_rich_or_text": ("admin.ui", "_reply_rich_or_text"),
    "_headers_rich": ("admin.ui", "_headers_rich"),
    "_sources_rich": ("admin.destinations_ui", "_sources_rich"),
    "_destinations_rich": ("admin.destinations_ui", "_destinations_rich"),
    "_forwarders_rich": ("admin.destinations_ui", "_forwarders_rich"),
    "_status_rich": ("admin.destinations_ui", "_status_rich"),
    "_published_rich": ("admin.review", "_published_rich"),
    "_skipped_rich": ("admin.review", "_skipped_rich"),
    "_send_chat_picker": ("admin.chat_picker_ui", "_send_chat_picker"),
    "_handle_shared_peer": ("admin.chat_picker_ui", "_handle_shared_peer"),
    "_activate_authenticated_forwarder": ("admin.review", "_activate_authenticated_forwarder"),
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


def setup_admin_handlers(bot: TelegramClient) -> None:
    """Register command and callback handlers for the admin bot."""

    _unauth_reply_ts: Dict[int, float] = {}

    async def check_admin(event) -> bool:
        # The bot's own outgoing messages also reach these handlers
        # (Telethon NewMessage defaults to incoming+outgoing), notably rich
        # table screens sent via the Bot API from a separate session.
        # sender_id is then the bot itself, which must never be answered
        # with ACCESS_DENIED in the admin's chat.
        _msg = getattr(event, "message", None)
        if getattr(event, "out", None) or getattr(_msg, "out", None):
            raise events.StopPropagation
        if event.sender_id != ADMIN_USER_ID:
            logger.warning(
                "Message received from unauthorized sender_id %s (configured ADMIN_USER_ID is %s)",
                event.sender_id,
                ADMIN_USER_ID,
            )
            now = time.monotonic()
            # Missing entry = never replied; do not default to 0.0, or a
            # process started <60s after boot (monotonic < 60) would
            # suppress the very first ACCESS_DENIED reply.
            last = _unauth_reply_ts.get(event.sender_id)
            if last is None or now - last >= 60.0:
                if len(_unauth_reply_ts) > 500:
                    _unauth_reply_ts.clear()
                _unauth_reply_ts[event.sender_id] = now
                await event.reply(texts.ACCESS_DENIED)
            raise events.StopPropagation
        return True

    from admin import commands as _commands
    from admin import wizard as _wizard

    _commands.register(bot, check_admin)


    @bot.on(events.CallbackQuery)
    async def handle_callback(event):
        from admin.destinations_ui import _home_inline_keyboard, _home_rich, _home_text
        from admin.ui import _message_delete_send
        # Answer each callback at most once: branches that answer with a
        # toast/alert win; _message_edit_in_place answers the rest before
        # rendering, so no button leaves a spinner. (Telethon also guards
        # this, but the flag lets the helper know an answer already went.)
        _orig_answer = event.answer

        async def _answer_once(message=None, alert=False, **kwargs):
            if getattr(event, "_callback_answered", False):
                return None
            event._callback_answered = True
            if message is None:
                return await _orig_answer(alert=alert, **kwargs)
            return await _orig_answer(message, alert=alert, **kwargs)

        event.answer = _answer_once
        logger.info(
            "CallbackQuery received: sender=%s data=%r",
            event.sender_id,
            (event.data or b"").decode("utf-8", "replace")[:64],
        )
        # Validate admin via sender_id (callback queries can't use event.reply)
        if event.sender_id != ADMIN_USER_ID:
            await event.answer()
            await db.run_async(
                db.record_audit,
                "unauthorized_callback",
                None,
                actor_id=event.sender_id,
                detail=f"data: {(event.data or b'').decode('utf-8', 'replace')[:100]}",
            )
            return

        data_str = event.data.decode("utf-8")

        # Stale V2 token fallback: reset to original menu
        if any(data_str.startswith(p) for p in ("nav:", "rev:", "dlv:", "src:", "skp:", "sys:", "post:")):
            await event.answer("Restoring menu...")
            await _message_delete_send(event, _home_text(), buttons=_home_inline_keyboard(), parse_mode="html", rich_html=_home_rich())
            return

        # Domain callback handlers (admin/callbacks/); listings last because
        # its approve/skip fallback answers UNKNOWN_ACTION for anything else.
        from admin.callbacks import destinations as _cb_dest
        from admin.callbacks import forwarders as _cb_fwd
        from admin.callbacks import listings as _cb_list
        from admin.callbacks import settings as _cb_set
        from admin.callbacks import suppliers as _cb_sup

        for _handler in (_cb_set.handle, _cb_sup.handle, _cb_dest.handle, _cb_fwd.handle, _cb_list.handle):
            if await _handler(bot, event, data_str):
                return

    _wizard.register(bot, check_admin)


async def create_admin_bot_client() -> TelegramClient:
    """Initialize and start the Telethon bot client.

    This is the ONLY documented way to run the admin bot: as part of main.py
    (unified mode) or `python main.py --manual` (manual mode). The legacy
    `python admin_bot.py` standalone entry point was removed: without a user
    client its approve taps could only queue listings, never publish them.
    """
    from admin.notifications import skip_digest_worker
    enforce_process_umask()
    db.init_db()
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN is required in .env for admin bot")
    if not API_ID or not API_HASH:
        raise ValueError("API_ID and API_HASH are required in .env")

    bot = TelegramClient("admin_bot_session", API_ID, API_HASH)
    await bot.start(bot_token=BOT_TOKEN)
    secure_file_permissions("admin_bot_session.session")
    setup_admin_handlers(bot)

    # Register command menu with Telegram so it appears in the Menu button
    try:
        from telethon.tl.functions.bots import SetBotCommandsRequest
        from telethon.tl.types import BotCommand, BotCommandScopeDefault
        await bot(SetBotCommandsRequest(
            scope=BotCommandScopeDefault(),
            lang_code="",
            commands=[BotCommand(command=c, description=d) for c, d in BOT_MENU],
        ))
    except Exception as e:
        logger.warning("Could not set bot commands menu: %s", e)

    # Skip digest: at most once per window, one card per newly-skipped message
    # (capped at SKIP_DIGEST_MAX_CARDS); the marker persists across restarts.
    global _skip_digest_task
    _skip_digest_task = asyncio.create_task(skip_digest_worker(bot))

    logger.info("Admin bot started successfully.")
    return bot
