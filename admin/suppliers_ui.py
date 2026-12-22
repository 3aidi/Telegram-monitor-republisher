"""Supplier menus and add-supplier flow."""

import logging
import re
from typing import Optional, Tuple

from telethon import Button

import admin_bot as ab

logger = logging.getLogger("admin_bot")

def _supplier_ref_from_text(text: str) -> Tuple[Optional[str], Optional[int]]:
    """Parse a channel reference -> (username_str, numeric_id_or_None).

    Accepts '@handle', bare 'handle', 't.me/handle' links, private chat links like
    't.me/c/1234567890/123', and numeric ids like '-1001234567890'.
    Usernames are lowercased and stripped of '@'; numeric ids are returned as ints.
    """
    ref = (text or "").strip()
    if not ref:
        return None, None
    # Support t.me/c/1234567890/123 private channel links
    m_c = re.match(
        r"(?:https?://)?(?:t\.me|telegram\.me)/c/(\d+)(?:/\d+)?/?$",
        ref,
        re.IGNORECASE,
    )
    if m_c:
        bare_id = int(m_c.group(1))
        marked = ab.db.normalize_channel_id(bare_id)
        return str(marked), marked
    # Support t.me/+hash or t.me/joinchat/hash invite links
    m_inv = re.match(
        r"(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)([A-Za-z0-9_-]+)/?$",
        ref,
        re.IGNORECASE,
    )
    if m_inv:
        return ref, None
    m = re.match(
        r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]+)/?$",
        ref,
        re.IGNORECASE,
    )
    if m:
        ref = m.group(1)
    if ref.lstrip("-").isdigit():
        return str(int(ref)), int(ref)
    candidate = ref.lstrip("@").lower()
    if not re.fullmatch(r"[a-z0-9_]{1,64}", candidate):
        return None, None
    return candidate, None


def _source_status_icon(s: dict) -> str:
    """🟢 active · 🔴 paused · ⚠️ unresolved (so dead suppliers are never invisible again)."""
    if not s.get("channel_id"):
        return "⚠️"
    return "🟢" if s.get("active") else "🔴"


def _entity_display(entity, fallback: Optional[str] = None) -> str:
    """Friendly label for a resolved Telethon entity."""
    if entity is None:
        return fallback or "?"
    name = (
        (getattr(entity, "username", None) or "").strip()
        or (getattr(entity, "title", None) or "").strip()
    )
    return name or fallback or f"channel {getattr(entity, 'id', '?')}"


async def _edit_supplier_menu(event, s: dict) -> None:
    """Render the supplier detail menu (used by the detail view and after toggle)."""
    sid = s["id"]
    icon = _source_status_icon(s)
    handle = ab._esc_md(ab._pretty_source(s.get("channel_username"), s.get("display_name")))
    toggle_label = ab.texts.BTN_PAUSE_ITEM if s["active"] else ab.texts.BTN_RESUME_ITEM
    if not s.get("channel_id"):
        status_line = ab.texts.SOURCE_UNRESOLVED
    else:
        status_line = ab.texts.SOURCE_STATUS.format(state=ab.texts.STATE_ACTIVE if s["active"] else ab.texts.STATE_PAUSED)
    await ab._message_delete_send(
        event,
        ab.texts.SOURCE_DETAIL.format(
            icon=icon,
            name=handle,
            status=status_line,
            id=s['channel_id'] or ab.texts.ID_UNRESOLVED,
        ),
        buttons=[
            [Button.inline(toggle_label, data=f"suptoggle:{sid}")],
            [Button.inline(ab.texts.BTN_DELETE_PERM, data=f"supdel:{sid}", style="danger")],
            [Button.inline(ab.texts.BTN_BACK, data="menu:sources")],
        ],
    )


async def _run_add_supplier_flow(event, text: str, fwd=None) -> None:
    """Resolve-first, then-persist add flow used by /addsupplier and the wizard.

    - Attempts to resolve the reference to a real Telegram entity via the user
      client BEFORE any DB write.
    - Never inserts a silently-dead row: if resolution fails the admin is told
      why and given the "forward a message" alternative, or an explicit
      "Add anyway (retry later)" confirmation (handled by the supaddunresolved
      callback) — never an automatic NULL-channel_id insert.
    - Re-uses an existing supplier row by channel_id (no duplicate rows for the
      same real channel).
    """
    if fwd is not None:
        raw_channel_id = ab._channel_id_from_fwd(fwd)
        if raw_channel_id is None:
            await event.reply(
                ab.texts.SOURCE_BAD_FORWARD,
                buttons=ab._home_keyboard(),
            )
            return
        channel_id = ab.db.normalize_channel_id(raw_channel_id)
        entity = None
        if ab.user_client_ref and ab.user_client_ref.is_connected():
            try:
                entity = await ab.user_client_ref.get_entity(channel_id)
            except Exception:
                entity = None
        entity_username = (
            (getattr(entity, "username", None) or "").strip().lstrip("@") or None
        )
        display = _entity_display(entity, fallback=f"channel {channel_id}")
        sid = await ab.db.run_async(
            ab.db.add_supplier,
            entity_username or str(channel_id),
            channel_id=channel_id,
        )
        ab.notify_supplier_change()
        if display:
            await ab.db.run_async(ab.db.set_supplier_display_name, str(channel_id), display)
        await ab.db.run_async(
            ab.db.record_audit,
            "supplier_added",
            sid,
            actor_id=ab.ADMIN_USER_ID,
            detail=f"forwarded post -> {display} (id {channel_id})",
        )
        if entity is None:
            await event.reply(
                ab.texts.SOURCE_ADDED_BY_FWD_UNRESOLVED.format(id=channel_id),
                buttons=ab._home_keyboard(),
            )
        else:
            await event.reply(
                ab.texts.SOURCE_ADDED_BY_FWD.format(display=display, id=channel_id),
                buttons=ab._home_keyboard(),
            )
        return

    username, numeric = _supplier_ref_from_text(text)
    if not username:
        await event.reply(
            ab.texts.SOURCE_BAD_REF,
            buttons=ab._home_keyboard(),
        )
        return

    entity = None
    if ab.user_client_ref and ab.user_client_ref.is_connected():
        reference = int(numeric) if numeric is not None else username
        try:
            entity = await ab.user_client_ref.get_entity(reference)
        except Exception as exc:
            logger.warning("Could not resolve supplier reference %r: %s", username, exc)

    if entity is not None:
        entity_id = ab.db.normalize_channel_id(entity)
        entity_username = (
            (getattr(entity, "username", None) or "").strip().lstrip("@") or None
        )
        display = _entity_display(entity, fallback=username)
        store_username = entity_username or (str(entity_id) if entity_id else username)
        sid = await ab.db.run_async(
            ab.db.add_supplier,
            store_username,
            channel_id=entity_id,
        )
        ab.notify_supplier_change()
        if entity_id and display:
            await ab.db.run_async(ab.db.set_supplier_display_name, str(entity_id), display)
        await ab.db.run_async(
            ab.db.record_audit,
            "supplier_added",
            sid,
            actor_id=ab.ADMIN_USER_ID,
            detail=f"{text} -> {display} (id {entity_id})",
        )
        await event.reply(
            ab.texts.SOURCE_ADDED_RESOLVED.format(display=display, id=entity_id),
            buttons=ab._home_keyboard(),
        )
        return

    ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add_confirm_unresolved", "raw": text}
    await event.reply(
        ab.texts.SOURCE_UNRESOLVED_ASK.format(text=text[:60]),
        buttons=[
            [Button.inline(ab.texts.BTN_ADD_ANYWAY, data="supaddunresolved", style="success")],
            [Button.inline(ab.texts.BTN_CANCEL, data="wiz:cancel")],
        ],
        parse_mode=None,
    )
