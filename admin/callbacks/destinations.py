"""Destinations callbacks."""

import logging
import os
import re

from telethon import Button

import admin_bot as ab

logger = logging.getLogger("admin_bot")


def _is_main_or_source(dest) -> bool:
    """True when this destination row is the main channel or a source (F11).

    Deleting such a row must never make accounts leave the chat: the main
    account leaving its own channel / a monitored source would break the
    bot. The row itself is still deleted (cleanup).
    """
    if not dest:
        return False
    if ab.db.destination_matches_ref(dest, ab.get_dest_channel()):
        return True
    try:
        for sup in ab.db.list_suppliers(active_only=False):
            if dest.get("peer_id") is not None and sup.get("channel_id") is not None:
                if ab.db.normalize_channel_id(sup["channel_id"]) == dest["peer_id"]:
                    return True
            sup_user = (sup.get("channel_username") or "").lstrip("@").lower()
            if dest.get("username") and sup_user == dest["username"]:
                return True
            if str(dest.get("chat_id") or "").lower() in (
                sup_user, f"@{sup_user}", str(sup.get("channel_id") or ""),
            ):
                return True
    except Exception:
        logger.exception("Could not check destination against sources")
    return False


async def _leave_as_forwarders(dest) -> bool:
    """Forward accounts leave the group; the main account never does (F11)."""
    if _is_main_or_source(dest):
        logger.warning(
            "Destination %s is the main/source channel; deleting the row "
            "without leaving the chat.", dest.get("chat_id"),
        )
        return False
    chat_ref = (
        str(dest["peer_id"]) if dest.get("peer_id") is not None
        else dest.get("chat_id")
    )
    left = False
    seen_clients = set()
    for cl in [*list(ab.forward_clients_ref or []), ab.forward_client_ref]:
        if cl is not None and id(cl) not in seen_clients:
            seen_clients.add(id(cl))
            if hasattr(cl, "is_connected") and cl.is_connected():
                if await ab.leave_destination_chat(cl, chat_ref):
                    left = True
    return left

async def handle(bot, event, data_str):
    # ---- Destinations submenu ------------------------------------------
    dest_match = re.match(r"^dest:(\d+)$", data_str)
    if dest_match:
        did = int(dest_match.group(1))
        d = ab.db.get_destination_by_id(did, with_health=True)
        if not d:
            await event.answer(ab.texts.DEST_NOT_FOUND, alert=True)
            return True
        await ab._edit_destination_menu(event, d)
        return True

    desttoggle_match = re.match(r"^desttoggle:(\d+)$", data_str)
    if desttoggle_match:
        did = int(desttoggle_match.group(1))
        d = ab.db.get_destination_by_id(did)
        if not d:
            await event.answer(ab.texts.DEST_NOT_FOUND, alert=True)
            return True
        resuming = not d["active"]
        queued_before = await ab.db.run_async(
            ab.db.count_pending_forwardings, did
        )
        updated = await ab.db.run_async(
            ab.db.set_destination_active, did, resuming
        )
        if not updated:
            await event.answer(
                "Cannot resume: this chat is the main/source channel.",
                alert=True,
            )
            return True
        queued_after = await ab.db.run_async(
            ab.db.count_pending_forwardings, did
        )
        # F21: tell the admin exactly what happens to the backlog.
        if resuming:
            skipped = max(0, queued_before - queued_after)
            note = f"Resumed — {queued_after} queued post(s) will deliver"
            if skipped:
                note += f", {skipped} stale one(s) skipped"
            await event.answer(note)
        else:
            await event.answer(
                f"Paused — {queued_before} queued post(s) will wait "
                "(stale ones expire instead of delivering late)"
            )
        await ab.db.run_async(
            ab.db.record_audit,
            "destination_toggle",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=str(did),
        )
        refreshed = ab.db.get_destination_by_id(did, with_health=True)
        if refreshed:
            await ab._edit_destination_menu(event, refreshed)
        return True

    destjoin_ask = re.match(r"^destjoin:(\d+)$", data_str)
    if destjoin_ask:
        did = int(destjoin_ask.group(1))
        d = ab.db.get_destination_by_id(did)
        if not d:
            await event.answer(ab.texts.DEST_NOT_FOUND, alert=True)
            return True
        label = ab._destination_label(d)
        await ab._message_delete_send(
            event,
            f"🚀 **Sync accounts into {ab._esc_md(label)}?**\n\nEvery connected forwarder will try to join this group now.",
            buttons=[
                [Button.inline("Yes, sync", data=f"destjoin_yes:{did}", style="success")],
                [Button.inline(ab.texts.BTN_CANCEL, data=f"dest:{did}")],
            ],
            parse_mode="markdown",
        )
        return True

    destlink_match = re.match(r"^destlink:(\d+)$", data_str)
    if destlink_match:
        did = int(destlink_match.group(1))
        d = ab.db.get_destination_by_id(did)
        if not d:
            await event.answer(ab.texts.DEST_NOT_FOUND, alert=True)
            return True
        label = ab._destination_label(d)
        ab._wizard_state[ab.ADMIN_USER_ID] = {
            "step": "dest_set_link",
            "dest_id": did,
            "dest_name": label,
        }
        prompt_text = (
            f"🔗 **Set Invite Link for {label}**\n\n"
            f"Send the Telegram invite link for this group:\n"
            f"Example: `https://t.me/+AbCdEf123` or `https://t.me/joinchat/...`\n\n"
            f"_💡 Connected forwarders (like @accept_Escrow) will automatically use this link to join._"
        )
        buttons = [[Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")]]
        await ab._message_delete_send(event, prompt_text, buttons=buttons, parse_mode="markdown")
        return True

    destjoin_match = re.match(r"^destjoin_yes:(\d+)$", data_str)
    if destjoin_match:
        did = int(destjoin_match.group(1))
        d = ab.db.get_destination_by_id(did)
        if not d:
            await event.answer(ab.texts.DEST_NOT_FOUND, alert=True)
            return True
        label = ab._destination_label(d)
        if not ab.forward_clients_ref:
            await event.answer("No forwarder accounts connected.", alert=True)
            return True
        await event.answer("🔄 Syncing forwarders for this group...", alert=True)
        import services.forwarders_manager as fwd_mgr
        # Sequential per account through the classified engine; the report
        # distinguishes joined / already / pending / cooling down / failed.
        outcomes = await fwd_mgr.join_destination_for_all_accounts(
            d, list(ab.forward_clients_ref), user_client=ab.user_client_ref
        )
        summary = (
            f"📋 **Sync Result for {label}:**\n\n"
            + fwd_mgr.format_join_report(outcomes)
        )
        await ab._message_edit_in_place(
            event,
            summary,
            buttons=[
                [Button.inline(ab.texts.BTN_BACK, data=f"dest:{did}")],
                [Button.inline(ab.texts.BTN_HOME, data="menu:home")],
            ],
            parse_mode="markdown",
        )
        return True

    destdel_match = re.match(r"^destdel:(\d+)$", data_str)
    if destdel_match:
        did = int(destdel_match.group(1))
        d = ab.db.get_destination_by_id(did)
        if not d:
            await event.answer(ab.texts.DEST_NOT_FOUND, alert=True)
            return True
        await ab._message_delete_send(
            event,
            ab.texts.DEST_DELETE_ASK.format(name=ab._destination_markup(ab._destination_label(d), d.get('chat_id'))),
            buttons=[
                [Button.inline(ab.texts.BTN_DELETE_YES, data=f"destdelyes:{did}", style="danger")],
                [Button.inline(ab.texts.BTN_CANCEL_X, data=f"dest:{did}")],
            ],
        )
        return True

    destdelyes_match = re.match(r"^destdelyes:(\d+)$", data_str)
    if destdelyes_match:
        did = int(destdelyes_match.group(1))
        d = ab.db.get_destination_by_id(did)
        if not d:
            await event.answer(ab.texts.DEST_NOT_FOUND, alert=True)
            return True
        await _leave_as_forwarders(d)
        await ab.db.run_async(ab.db.delete_destination, did)
        await ab.db.run_async(
            ab.db.record_audit,
            "destination_deleted",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=str(did),
        )
        destinations = await ab.db.run_async(ab.db.get_destination_health)
        deleted_note = ab.texts.DEST_DELETE_PERM.format(
            name=ab._destination_markup(ab._destination_label(d), d.get('chat_id'))
        )
        await ab._message_edit_in_place(
            event,
            f"{deleted_note}\n\n{ab._destinations_menu_text(destinations)}",
            buttons=ab._destinations_buttons(destinations),
            parse_mode="markdown",
        )
        return True

    if data_str == "destdel:all_dead":
        await event.answer()
        rows = await ab.db.run_async(ab.db.get_destination_health)
        dead = [r for r in rows if r.get("is_dead")]
        if not dead:
            await event.answer("No dead destinations found.", alert=True)
            return True
        count = len(dead)
        names = "\n".join(f"🔴 {ab._destination_label(r)}" for r in dead[:15])
        text = f"🗑 <b>Delete {count} red?</b>\n\n{names}"
        buttons = [
            [Button.inline(f"🗑 Delete all ({count})", data="destdel:confirm_dead", style="danger")],
            [Button.inline(ab.texts.BTN_CANCEL_X, data="desthealth:view")],
        ]
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="html")
        return True

    if data_str == "destdel:confirm_dead":
        await event.answer()
        rows = await ab.db.run_async(ab.db.get_destination_health)
        dead = [r for r in rows if r.get("is_dead")]
        deleted_count = 0
        left_count = 0
        for d in dead:
            chat_ref = d.get("chat_id")
            left = await _leave_as_forwarders(d)
            if left:
                left_count += 1
            await ab.db.run_async(ab.db.delete_destination, d["id"])
            await ab.db.run_async(
                ab.db.record_audit,
                "destination_deleted",
                None,
                actor_id=ab.ADMIN_USER_ID,
                detail=f"bulk_dead_delete id={d['id']} chat={chat_ref} left={left}",
            )
            deleted_count += 1
        await event.answer(f"🗑 Deleted {deleted_count} dead destination(s).")
        left_msg = f"\n🚪 Left {left_count} dead group(s) on the forwarding account." if left_count else ""
        await ab._message_delete_send(
            event,
            f"🗑 <b>Deleted {deleted_count} dead destination(s).</b>{left_msg}",
            buttons=[
                [Button.inline("🔄 Check Health Again", data="desthealth:view", style="primary")],
                [Button.inline("📤 Destinations", data="menu:destinations")],
            ],
            parse_mode="html",
        )
        return True

    if data_str == "desthealth:view":
        await event.answer()
        rows = await ab.db.run_async(ab.db.get_destination_health)
        text = ab.format_destination_health_report(rows)
        dead = [r for r in rows if r.get("is_dead")]
        health_btns = [
            [Button.inline("⬅️ Destinations", data="menu:destinations"),
             Button.inline("🔄 Refresh", data="desthealth:view")],
            [Button.inline(ab.texts.BTN_HOME, data="menu:home")],
        ]
        if not text:
            total_active = len([r for r in rows if r.get("active")])
            await ab._message_delete_send(
                event,
                f"📊 <b>Destination Health</b>\n"
                f"🟢 All healthy · {total_active} active · {len(rows)} total",
                buttons=health_btns,
                parse_mode="html",
            )
            return True
        buttons = []
        if dead:
            buttons.append([Button.inline(f"🗑 Delete all red ({len(dead)})", data="destdel:all_dead", style="danger")])
            row = []
            for i, r in enumerate(dead[:15], 1):
                row.append(Button.inline(f"🗑 {i}", data=f"destdel:{r['id']}", style="danger"))
                if len(row) == 5:
                    buttons.append(row); row = []
            if row:
                buttons.append(row)
            buttons.append([Button.inline("Keep", data="menu:destinations")])
        buttons.extend(health_btns)
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="html")
        return True

    if data_str == "destdiscover:toggle":
        enabled = not ab.db.auto_discover_enabled()
        await ab.db.run_async(ab.db.set_auto_discover_enabled, enabled)
        await event.answer(f"Auto-Discover {'ON' if enabled else 'OFF'}")
        destinations = await ab.db.run_async(ab.db.get_destination_health)
        await ab._message_delete_send(
            event, ab._destinations_menu_text(destinations),
            buttons=ab._destinations_buttons(destinations),
            parse_mode="markdown", rich_html=ab._destinations_rich(destinations),
        )
        return True

    if data_str == "destaddunresolved":
        state = ab._wizard_state.get(ab.ADMIN_USER_ID) or {}
        raw = (state.get("raw") or "").strip()
        ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
        if not raw:
            await event.answer(ab.texts.DEST_NOTHING, alert=True)
            return True
        try:
            did = await ab.db.run_async(ab.db.add_destination, raw, raw, True)
        except ValueError as exc:
            await ab._message_delete_send(
                event,
                ab.texts.DEST_ADD_ERROR.format(error=exc),
                buttons=ab._home_button_row(),
            )
            return True
        await ab.db.run_async(
            ab.db.record_audit,
            "destination_added",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=f"{raw} (unverified) -> {raw}",
        )
        import services.forwarders_manager as fwd_mgr

        outcomes = await fwd_mgr.join_destination_for_all_accounts(
            {"id": did, "chat_id": raw, "title": raw},
            list(ab.forward_clients_ref), user_client=ab.user_client_ref,
        )
        await ab._message_delete_send(
            event,
            ab.texts.DEST_ADDED_UNVERIFIED.format(name=ab._destination_markup(raw))
            + f"\n\n{fwd_mgr.format_join_report(outcomes)}",
            buttons=ab._home_button_row(),
            parse_mode="markdown",
        )
        return True

    if data_str == "reseed:yes":
        try:
            raw = os.environ.get("SOURCE_CHANNELS", "")
            channels = [ch.strip() for ch in raw.split(",") if ch.strip()]
            await ab.db.run_async(ab.db.clear_env_seed_completed)
            n = await ab.db.run_async(ab.db.seed_suppliers_from_env, channels)
            await ab.db.run_async(ab.db.mark_env_seed_completed)
            await ab.db.run_async(
                ab.db.record_audit,
                "env_reseed",
                None,
                actor_id=ab.ADMIN_USER_ID,
                detail=f"re-seeded {n} supplier(s)",
            )
            await ab._message_edit_in_place(
                event,
                ab.texts.RESEED_DONE.format(n=n),
                buttons=ab._home_button_row(),
                parse_mode="markdown",
            )
        except Exception:
            logger.exception("reseed_from_env failed")
            await event.answer(ab.texts.RESEED_FAIL, alert=True)
        return True

    if data_str == "supaddunresolved":
        state = ab._wizard_state.get(ab.ADMIN_USER_ID) or {}
        raw = state.get("raw") if state.get("step") == "add_confirm_unresolved" else None
        if not raw:
            await event.answer(ab.texts.SOURCE_EXPIRED, alert=True)
            return True
        ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
        username, _ = ab._supplier_ref_from_text(raw)
        if not username:
            await event.answer(ab.texts.INVALID_REF, alert=True)
            return True
        sid = await ab.db.run_async(
            ab.db.add_supplier,
            username,
            channel_id=None,
        )
        ab.notify_supplier_change()
        await ab.db.run_async(
            ab.db.record_audit,
            "supplier_added_unresolved",
            sid,
            actor_id=ab.ADMIN_USER_ID,
            detail=raw,
        )
        await ab._message_edit_in_place(
            event,
            ab.texts.SOURCE_STORED_UNRESOLVED.format(name=username),
            buttons=ab._home_button_row(),
            parse_mode="markdown",
        )
        return True

    if data_str == "supadd":
        await event.answer()
        if await ab._send_chat_picker(event, "source"):
            return True
        ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add"}
        await ab._message_delete_send(
            event,
            ab.texts.SOURCE_ADD_PROMPT,
            buttons=[Button.inline(ab.texts.BTN_CANCEL, data="wiz:cancel")],
            parse_mode="markdown",
        )
        return True

    if data_str == "destadd":
        await event.answer()
        if await ab._send_chat_picker(event, "destination"):
            return True
        ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "adddest"}
        await ab._message_delete_send(
            event,
            ab.texts.DEST_ADD_PROMPT,
            buttons=[Button.inline(ab.texts.BTN_CANCEL, data="wiz:cancel")],
            parse_mode="markdown",
        )
        return True

    if data_str == "mainchan:view":
        destinations = await ab.db.run_async(ab.db.get_destination_health)
        text = ab.texts.MAIN_CHANNEL_CARD.format(current=ab._main_channel_display(destinations))
        buttons = [
            [Button.inline("Change Main Channel", data="mainchan:edit", style="primary")],
            [Button.inline(ab.texts.BTN_BACK, data="menu:settings")],
        ]
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="markdown")
        return True

    if data_str == "mainchan:edit":
        await event.answer()
        if await ab._send_chat_picker(event, "main"):
            return True
        ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "set_main_channel"}
        text = ab.texts.MAIN_CHANNEL_PROMPT
        buttons = [[Button.inline(ab.texts.BTN_CANCEL, data="wiz:cancel")]]
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="markdown")
        return True
    return False
