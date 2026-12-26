"""Chat-picker screens + selection handling for Add Source/Destination/Main."""

import logging

import admin_bot as ab
from services.chat_picker import picker_keyboard

logger = logging.getLogger("admin_bot")

_PROMPTS = {
    "source": (
        "📋 **Add Source**\n\nTap **Choose Channel** or **Choose Group** and pick "
        "from your chats — or type a public @username / link manually "
        "(for channels you're not a member of)."
    ),
    "destination": (
        "📥 **Add Destination**\n\nTap **Choose Channel** or **Choose Group** "
        "and pick where posts should go. The bot becomes admin there "
        "(post/edit/delete) automatically. Or type @username / ID manually."
    ),
    "main": (
        "🏠 **Change Main Channel**\n\nTap **Choose Channel** or **Choose Group** "
        "to pick the new main channel — the bot becomes admin there "
        "automatically. Or type @username / ID manually."
    ),
}

_STEPS = {"source": "add", "destination": "adddest", "main": "set_main_channel"}


async def _send_chat_picker(event, purpose: str) -> bool:
    """Show picker keyboard; False if sending failed (caller falls back)."""
    ab._wizard_state[ab.ADMIN_USER_ID] = {"step": _STEPS[purpose], "picker": purpose}
    for admin_rights in (True, False):
        try:
            await event.client.send_message(
                ab.ADMIN_USER_ID, _PROMPTS[purpose],
                buttons=picker_keyboard(purpose, admin_rights=admin_rights),
                parse_mode="markdown",
            )
            return True
        except Exception:
            logger.warning(
                "Chat picker send failed (admin_rights=%s)", admin_rights,
                exc_info=True,
            )
    return False


async def _handle_shared_peer(event, shared: dict) -> None:
    """Persist a picker selection, with duplicate/unsuitable messages.

    Always restores the normal reply keyboard in the reply."""
    purpose = shared["purpose"]
    title = shared["title"] or shared["username"] or str(shared["raw_id"])
    # Channels/supergroups take the -100 marked form; a basic group
    # (RequestedPeerChat) is marked as plain -chat_id, matching event.chat_id.
    if shared.get("is_channel"):
        marked = ab.db.normalize_channel_id(shared["raw_id"])
    else:
        marked = -abs(int(shared["raw_id"]))

    if purpose == "source":
        existing = [
            s for s in ab.db.list_suppliers(active_only=False)
            if s.get("channel_id") == marked
            or (shared["username"] and (s.get("channel_username") or "").lower()
                == shared["username"].lower())
        ]
        if existing:
            await event.reply(
                f"ℹ️ **Already added:** {title} is already a source.",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        # Source must be readable by the listener account.
        entity = None
        if ab.user_client_ref and ab.user_client_ref.is_connected():
            ref = shared["username"] or marked
            try:
                entity = await ab.user_client_ref.get_entity(ref)
            except Exception:
                entity = None
        if entity is None and not shared["username"]:
            await event.reply(
                f"⚠️ **Can't use {title}:** the listener account can't access "
                "this private chat. Add the listener account to it first, "
                "then pick it again.",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        sid = await ab.db.run_async(
            ab.db.add_supplier, shared["username"] or str(marked), channel_id=marked
        )
        ab.notify_supplier_change()
        if title:
            await ab.db.run_async(ab.db.set_supplier_display_name, str(marked), title)
        await ab.db.run_async(
            ab.db.record_audit, "supplier_added", sid,
            actor_id=ab.ADMIN_USER_ID, detail=f"picker -> {title} (id {marked})",
        )
        await event.reply(
            f"✅ **Source added:** {title}", buttons=ab._home_keyboard(),
            parse_mode="markdown",
        )
        return

    if purpose == "destination":
        refs = {str(marked), f"@{shared['username'].lower()}"} if shared["username"] else {str(marked)}
        existing = [
            d for d in ab.db.list_destinations(active_only=False)
            if str(d.get("chat_id")) in refs
        ]
        if existing:
            await event.reply(
                f"ℹ️ **Already added:** {title} is already a destination.",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        store_ref = f"@{shared['username'].lower()}" if shared["username"] else str(marked)
        await ab.db.run_async(ab.db.add_destination, store_ref, title, True)
        await ab.db.run_async(
            ab.db.record_audit, "destination_added", None,
            actor_id=ab.ADMIN_USER_ID, detail=f"picker -> {title} ({marked})",
        )
        await event.reply(
            f"✅ **Destination added:** {title}\nThe bot is admin there now "
            "(post/edit/delete).",
            buttons=ab._home_keyboard(), parse_mode="markdown",
        )
        return

    # main
    current = ab.get_dest_channel()
    target = f"@{shared['username'].lower()}" if shared["username"] else str(marked)
    if current in (target, str(marked)):
        await event.reply(
            f"ℹ️ **Already main:** {title} is already the main channel.",
            buttons=ab._home_keyboard(), parse_mode="markdown",
        )
        return
    ab.set_dest_channel(target)
    await ab.db.run_async(
        ab.db.record_audit, "main_channel_changed", None,
        actor_id=ab.ADMIN_USER_ID, detail=f"{current} -> {target} (picker {title})",
    )
    await event.reply(
        f"✅ **Main channel updated:** {title}\nThe bot is admin there now "
        "(post/edit/delete).",
        buttons=ab._home_keyboard(), parse_mode="markdown",
    )
