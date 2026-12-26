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


# Whether the last picker for a purpose actually requested bot admin
# rights. The no-rights fallback used to be silent while the success
# message still claimed "The bot is admin there now".
_picker_admin_rights: dict = {}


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
            _picker_admin_rights[purpose] = admin_rights
            return True
        except Exception:
            logger.warning(
                "Chat picker send failed (admin_rights=%s)", admin_rights,
                exc_info=True,
            )
    return False


def _bot_admin_note(purpose: str) -> str:
    rights = _picker_admin_rights.pop(purpose, None)
    if rights:
        return "The bot was added with admin rights (post/edit/delete)."
    if rights is False:
        return (
            "⚠️ The picker was sent WITHOUT admin rights, so the bot may "
            "not be admin there. Forwarding is done by the forwarder "
            "accounts below."
        )
    return "Forwarding is done by the forwarder accounts below."


async def _main_membership_note(ref) -> str:
    """Can the publishing (main) account actually post in the new main?"""
    client = ab.user_client_ref
    if not client or not getattr(client, "is_connected", lambda: False)():
        return "⚠️ Main account is offline — membership there is unverified."
    try:
        entity = await client.get_entity(ref)
    except Exception:
        return (
            "⚠️ The main (publishing) account could not resolve this chat "
            "— it may not be a member, so publishing may fail."
        )
    get_permissions = getattr(client, "get_permissions", None)
    if callable(get_permissions):
        try:
            perms = await get_permissions(entity, "me")
            if getattr(perms, "has_left", False):
                return (
                    "⚠️ The main (publishing) account is NOT a member of "
                    "this chat — add it there or publishing will fail."
                )
        except Exception:
            return (
                "⚠️ Could not verify the main account's membership in "
                "this chat — publishing may fail."
            )
    return "Main (publishing) account can access this chat."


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
        if {str(marked), f"@{(shared['username'] or '').lower()}"} & {
            (ab.get_dest_channel() or "").strip().lower()
        }:
            await event.reply(
                "⚠️ That chat is the main channel — it cannot also be a "
                "destination.",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        store_ref = f"@{shared['username'].lower()}" if shared["username"] else str(marked)
        existing = await ab.db.run_async(
            ab.db.find_destination, store_ref, peer_id=marked,
            username=shared["username"],
        )
        try:
            # Re-picking an existing (possibly paused) destination
            # reactivates + refreshes its identity (F19), same as manual add.
            did = await ab.db.run_async(
                ab.db.add_destination, store_ref, title, True,
                peer_id=marked, username=shared["username"],
            )
        except ValueError as exc:
            await event.reply(
                f"⚠️ **Could not add destination:** {exc}",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        if existing is not None:
            await event.reply(
                f"ℹ️ **Already added:** {title} is already a destination "
                "(now active).",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        await ab.db.run_async(
            ab.db.record_audit, "destination_added", None,
            actor_id=ab.ADMIN_USER_ID, detail=f"picker -> {title} ({marked})",
        )
        # The bot being admin does not deliver posts — forwarder accounts
        # do. Join them now and report honestly who can actually deliver.
        import services.forwarders_manager as fwd_mgr

        outcomes = await fwd_mgr.join_destination_for_all_accounts(
            {"id": did if isinstance(did, int) else None,
             "chat_id": store_ref, "title": title, "peer_id": marked},
            list(ab.forward_clients_ref), user_client=ab.user_client_ref,
        )
        await event.reply(
            f"✅ **Destination added:** {title}\n{_bot_admin_note(purpose)}"
            f"\n\n{fwd_mgr.format_join_report(outcomes)}",
            buttons=ab._home_keyboard(), parse_mode="markdown",
        )
        return

    # main
    current = ab.get_dest_channel()
    target = f"@{shared['username'].lower()}" if shared["username"] else str(marked)
    if await ab.db.run_async(
        ab.db.find_destination, target, peer_id=marked,
        username=shared["username"],
    ) is not None:
        await event.reply(
            "⚠️ That chat is already a destination — delete it from "
            "Destinations before making it the main channel.",
            buttons=ab._home_keyboard(), parse_mode="markdown",
        )
        return
    if current in (target, str(marked)):
        await event.reply(
            f"ℹ️ **Already main:** {title} is already the main channel.",
            buttons=ab._home_keyboard(), parse_mode="markdown",
        )
        return
    ok, error, warnings, _entity = await ab._precheck_main_channel(target)
    if not ok:
        await event.reply(
            error, buttons=ab._home_keyboard(), parse_mode="markdown"
        )
        return
    ab.set_dest_channel(target)
    await ab.db.run_async(
        ab.db.record_audit, "main_channel_changed", None,
        actor_id=ab.ADMIN_USER_ID, detail=f"{current} -> {target} (picker {title})",
    )
    note = await _main_membership_note(shared["username"] or marked)
    reply_text = (
        f"✅ **Main channel updated:** {title}\n{_bot_admin_note(purpose)}"
        f"\nThe publishing account can post there (verified).\n{note}"
    )
    if warnings:
        reply_text += "\n\n" + "\n".join(warnings)
    await event.reply(
        reply_text,
        buttons=ab._home_keyboard(), parse_mode="markdown",
    )
