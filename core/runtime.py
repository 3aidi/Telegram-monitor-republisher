"""Shared runtime metrics, health reporting, and worker state coordination.

Centralizes runtime state shared between ingestion, worker tasks, and the admin bot,
preventing circular imports between main.py and admin_bot.py.
"""

import asyncio
import collections
import html
import logging
import re
import time
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)





def destination_username(chat_ref: Any) -> str:
    """Public @handle of a destination peer, or '' when it has no public username."""
    ref = str(chat_ref or "").strip()
    if not ref.startswith("@"):
        return ""
    handle = ref[1:]
    if not handle or not all(c.isalnum() or c == "_" for c in handle):
        return ""
    return handle


def destination_open_url(chat_ref: Any) -> Optional[str]:
    """t.me URL that opens a destination chat, or None when it isn't public."""
    handle = destination_username(chat_ref)
    return f"https://t.me/{handle}" if handle else None


def destination_health_handle(chat_ref: Any) -> str:
    """HTML for one destination reference in the health DM."""
    ref = str(chat_ref or "").strip()
    if not ref:
        return "id ?"
    if ref.startswith("@"):
        url = destination_open_url(ref)
        if url:
            return f'<a href="{html.escape(url, quote=True)}">{html.escape(ref)}</a>'
        return html.escape(ref)
    return f"id {html.escape(ref)}"


def format_destination_health_report(rows: list) -> str:
    """Render a DM listing every destination that is not fully healthy.

    Safely caps output under Telegram's 4096 character limit when large batches
    (e.g. 100+ channels) fail.
    """
    dead = [r for r in rows if r.get("is_dead")]
    flapping = [r for r in rows if r.get("is_flapping")]
    throttled = [r for r in rows if r.get("is_throttled")]

    if not dead and not flapping and not throttled:
        return ""

    lines = [
        "📊 <b>Destination health</b>",
        "",
    ]
    if dead:
        lines.append(f"<b>🔴 Not delivering at all ({len(dead)})</b>")
        sorted_dead = sorted(dead, key=lambda x: -x["failures"])
        shown_dead = sorted_dead[:15]
        for r in shown_dead:
            handle = destination_health_handle(r["chat_id"])
            last = html.escape(
                (r.get("last_error") or "unknown error").split(" (caused by")[0][:90],
                quote=False,
            )
            lines.append(
                f"• {handle}\n"
                f"   {r['failures']}/{r['attempts']} failed · {r['fail_pct']:.0f}%\n"
                f"   {last}"
            )
        if len(sorted_dead) > 15:
            lines.append(
                f"<i>...and {len(sorted_dead) - 15} more failing destination(s). "
                f"Use the delete button below to remove all {len(dead)} dead channels.</i>"
            )
        lines.append("")
    if flapping:
        lines.append(f"<b>⚠️ Intermittent ({len(flapping)})</b>")
        sorted_flapping = sorted(flapping, key=lambda x: -x["consecutive_failures"])
        shown_flapping = sorted_flapping[:15]
        for r in shown_flapping:
            handle = destination_health_handle(r["chat_id"])
            lines.append(
                f"• {handle} — {r['fail_pct']:.0f}% fail, "
                f"{r['consecutive_failures']} in a row (still succeeds sometimes)"
            )
        if len(sorted_flapping) > 15:
            lines.append(f"<i>...and {len(sorted_flapping) - 15} more intermittent destination(s).</i>")
        lines.append("")
    if throttled:
        lines.append(f"<b>🟡 Waiting on Telegram rate limit ({len(throttled)})</b>")
        for r in sorted(throttled, key=lambda x: -x.get("deferred", 0)):
            handle = destination_health_handle(r["chat_id"])
            lines.append(
                f"• {handle} — {r.get('deferred', 0)} queued, "
                f"waiting for the rate limit to clear"
            )
        lines.append("")

    if dead or flapping:
        lines.append(
            "Banned or private groups can never be delivered to. Disable or delete "
            "them in Destinations so they stop being retried."
        )
    if throttled:
        lines.append(
            "Rate-limit waits are the forwarding account's fault, not the "
            "group's — these will deliver on their own. Raise "
            "FORWARD_PACING_SECONDS to queue fewer at once."
        )
    return "\n".join(lines)


async def leave_destination_chat(client: Any, chat_ref: Any) -> bool:
    """Safely leaves a chat/channel and deletes the dialog on a Telethon client."""
    if not client:
        return False
    if hasattr(client, "is_connected") and not client.is_connected():
        return False
    try:
        entity = chat_ref
        if isinstance(chat_ref, (int, str)):
            try:
                peer = int(chat_ref)
            except (ValueError, TypeError):
                peer = str(chat_ref or "").strip()
            if not peer:
                return False
            entity = peer
            if hasattr(client, "get_input_entity") and callable(client.get_input_entity):
                try:
                    entity = await client.get_input_entity(peer)
                except Exception:
                    entity = peer
        elif not entity:
            return False

        # 1. Try delete_dialog to clear from active dialogs
        if hasattr(client, "delete_dialog") and callable(client.delete_dialog):
            try:
                await client.delete_dialog(entity)
                return True
            except Exception:
                pass

        # 2. Try LeaveChannelRequest for channels/supergroups
        try:
            from telethon.tl.functions.channels import LeaveChannelRequest
            await client(LeaveChannelRequest(entity))
            return True
        except Exception:
            pass

        return False
    except Exception as exc:
        logger.debug("Failed leaving destination chat %s: %s", chat_ref, exc)
        return False


def is_group_chat(entity: Any) -> bool:
    """Check if an entity is a group (small group or megagroup/supergroup), NOT a broadcast channel."""
    if entity is None:
        return False
    # If broadcast flag is True, it's definitely a broadcast channel
    if getattr(entity, "broadcast", False):
        return False
    # If megagroup is True, it's a supergroup
    if getattr(entity, "megagroup", False):
        return True
    # Telethon Chat (legacy/basic group) or objects flagged is_group
    type_name = type(entity).__name__
    if type_name == "Chat" or getattr(entity, "is_group", False):
        return True
    # If it's a Channel where megagroup is explicitly False, it's a channel
    if hasattr(entity, "megagroup") and not getattr(entity, "megagroup", False):
        return False
    if hasattr(entity, "broadcast") and not getattr(entity, "broadcast", False):
        return True
    return False


async def check_can_write_to_destination(client: Any, entity: Any) -> Tuple[bool, str]:
    """Check if client has write/send permission in entity.
    
    Returns (True, '') if client can send messages, or (False, reason) if write forbidden,
    banned, read-only, or member posting is disabled.
    """
    if client is None:
        return True, ""
    try:
        if not is_group_chat(entity):
            return False, "Destination must be a group, not a broadcast channel"

        # Check group-level default restricted permissions (e.g. read-only group)
        default_banned = getattr(entity, "default_banned_rights", None)
        has_admin_rights = bool(getattr(entity, "admin_rights", None) or getattr(entity, "creator", False))
        if default_banned and getattr(default_banned, "send_messages", False) and not has_admin_rights:
            return False, "Group has send messages disabled for members (read-only)"

        # Check client participant permissions if supported
        if hasattr(client, "get_permissions") and callable(client.get_permissions):
            try:
                perms = await client.get_permissions(entity, "me")
            except Exception as e:
                err_name = type(e).__name__
                if "ChatWriteForbidden" in err_name or "UserBanned" in err_name:
                    return False, f"Write forbidden ({err_name})"
                if "ChannelPrivate" in err_name or "UserKicked" in err_name:
                    return False, f"Access denied ({err_name})"
                perms = None

            if perms:
                if getattr(perms, "send_messages", None) is False or getattr(perms, "can_send_messages", None) is False:
                    return False, "Account is restricted from sending messages in this group"
                if getattr(perms, "is_banned", False):
                    return False, "Account is banned or muted in this group"
                if getattr(perms, "has_left", False):
                    return False, "Account is not a member of this group"

                participant = getattr(perms, "participant", None)
                banned_rights = getattr(participant, "banned_rights", None)
                if banned_rights and getattr(banned_rights, "send_messages", False):
                    return False, "Account is restricted from sending messages in this group"

        return True, ""
    except Exception as exc:
        logger.debug("Permission check error on destination %s: %s", entity, exc)
        return True, ""


# ---------------------------------------------------------------------------
# Telegram Error Alerting Handler (wctse design pattern)
# ---------------------------------------------------------------------------
_SECRET_REDACT_RE = re.compile(
    r"(Bearer\s+)\S+|"
    r'((?:api[_-]?key|bot_token|token|password|secret|hash)["\s:=]+)\S+|'
    r"\b\d{8,11}:AA[A-Za-z0-9_-]{30,}\b|"
    r"\bgsk_[A-Za-z0-9]{20,}\b|"
    r"\bsk-or-v1-[A-Za-z0-9]{20,}\b",
    re.IGNORECASE,
)


_PHONE_REDACT_RE = re.compile(r"\+\d(?:[\s-]?\d){9,14}\b|\b0\d(?:[\s-]?\d){9,10}\b")


def redact_secrets(text: str) -> str:
    """Redact credentials, bearer tokens, bot tokens, and API keys from log text."""
    return _PHONE_REDACT_RE.sub("[PHONE]", _SECRET_REDACT_RE.sub(r"\1\2[REDACTED]", text))


class SecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs credentials before log records hit disk."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            if _SECRET_REDACT_RE.search(rendered) or _PHONE_REDACT_RE.search(rendered):
                record.msg = redact_secrets(rendered)
                record.args = ()
        except Exception:
            pass
        return True


class TelegramErrorHandler(logging.Handler):
    """Logging handler that dispatches ERROR+ log records directly to ADMIN_USER_ID.

    Features:
    - Rate-limited via a sliding window (max 5 alerts per minute).
    - Secret redaction (removes API keys, bot tokens, auth hashes, passwords).
    - Debouncing: identical errors are silenced and a count is appended to the next message.
    - Loop safety: handles both synchronous and asynchronous contexts safely.
    - Recursion protection: ignores Telethon logging records to prevent infinite loops.
    """

    MAX_PER_MINUTE = 5
    WINDOW_SECONDS = 60.0
    _REDACT_PATTERNS = _SECRET_REDACT_RE

    def __init__(self, bot_client: Any, admin_chat_id: int):
        super().__init__(level=logging.ERROR)
        self.bot_client = bot_client
        self.admin_chat_id = admin_chat_id
        self._send_times: collections.deque = collections.deque()
        self._seen: Dict[str, int] = {}
        self._suppressed_total: int = 0

    def _redact(self, text: str) -> str:
        return redact_secrets(text)

    def emit(self, record: logging.LogRecord) -> None:
        # Prevent recursion if Telethon, asyncio, or transport logs an error
        if record.name.startswith("telethon") or record.name.startswith("asyncio"):
            return
        if not self.bot_client or not self.admin_chat_id:
            return

        now = time.monotonic()
        msg_template = record.getMessage()
        msg_key = f"{record.name}:{msg_template[:80]}"

        # Debounce identical errors
        if msg_key in self._seen:
            self._seen[msg_key] += 1
            self._suppressed_total += 1
            return
        self._seen[msg_key] = 0

        # Enforce sliding-window rate limit
        while self._send_times and self._send_times[0] <= now - self.WINDOW_SECONDS:
            self._send_times.popleft()
        if len(self._send_times) >= self.MAX_PER_MINUTE:
            self._suppressed_total += 1
            return

        self._send_times.append(now)
        formatted = self.format(record) if self.formatter else f"[{record.levelname}] {record.name}: {record.getMessage()}"
        redacted = self._redact(formatted)

        suppressed = self._suppressed_total
        self._suppressed_total = 0
        self._seen.clear()
        self._seen[msg_key] = 0

        escaped = html.escape(redacted[:1200], quote=False)
        alert_text = f"🚨 <b>Application Error Alert</b>\n<code>{escaped}</code>"
        if suppressed > 0:
            alert_text += f"\n\n<i>(+{suppressed} similar error(s) silenced)</i>"

        try:
            loop = asyncio.get_running_loop()
            if loop.is_running():
                loop.create_task(self._send_alert(alert_text))
        except RuntimeError:
            pass

    async def _send_alert(self, text: str) -> None:
        try:
            await self.bot_client.send_message(self.admin_chat_id, text, parse_mode="html")
        except Exception:
            pass


_INSTALLED_ERROR_HANDLER: Optional[TelegramErrorHandler] = None


def setup_telegram_error_handler(bot_client: Any, admin_chat_id: int) -> Optional[TelegramErrorHandler]:
    """Register TelegramErrorHandler on the root logger so uncaught errors alert the admin."""
    global _INSTALLED_ERROR_HANDLER
    if not bot_client or not admin_chat_id:
        return None
    if _INSTALLED_ERROR_HANDLER is not None:
        return _INSTALLED_ERROR_HANDLER
    handler = TelegramErrorHandler(bot_client, admin_chat_id)
    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    handler.setFormatter(formatter)
    logging.getLogger().addHandler(handler)
    _INSTALLED_ERROR_HANDLER = handler
    logger.info("Telegram error logging handler attached to admin chat %s.", admin_chat_id)
    return handler

