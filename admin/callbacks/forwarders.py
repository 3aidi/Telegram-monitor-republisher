"""Forwarder callbacks."""

import logging
import re

from telethon import Button

import admin_bot as ab

logger = logging.getLogger("admin_bot")

async def handle(bot, event, data_str):
    if data_str == "forwarders:view":
        await event.answer()
        text, buttons = await ab._forwarders_menu_payload()
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="html", rich_html=await ab._forwarders_rich())
        return True

    # Variant A remove picker: "fwdremove" opens it, "fwdremove:page:<n>"
    # paginates (same shape as the other list nav rows). Rows reuse the
    # existing fwddel:<id> confirmation unchanged.
    picker_match = re.match(r"^fwdremove(?::page:(\d+))?$", data_str)
    if picker_match:
        await event.answer()
        page = int(picker_match.group(1) or 0)
        text, buttons = await ab._forwarders_remove_picker_payload(page)
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="html")
        return True

    if data_str == "fwdadd:start":
        text = ("👥 **Add Forwarder**\n\nLink another Telegram account to the forwarding pool. "
                "QR is safest: scan it from that account's Telegram app. Phone login asks for a code (and 2FA if set); codes are deleted from chat after use.")
        buttons = [
            [Button.inline("QR Code", data="fwdadd:qr", style="primary"), Button.inline("📱 Phone", data="fwdadd:phone")],
            [Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")],
        ]
        await ab._message_delete_send(
            event,
            text,
            buttons=buttons,
            parse_mode="markdown",
        )
        return True

    if data_str == "fwdadd:resendsms":
        import services.forwarders_manager as fwd_mgr
        ok, res_msg = await fwd_mgr.resend_login_code(ab.ADMIN_USER_ID)
        if ok:
            await event.answer("📩 Code requested via SMS!", alert=True)
        else:
            await event.answer(f"⚠️ {res_msg}", alert=True)
        return True

    if data_str == "fwdadd:phone":
        ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add_fwd_phone"}
        text = "Enter phone number (+1234567890):"
        await ab._message_delete_send(
            event,
            text,
            buttons=[[Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")]],
        )
        return True

    if data_str == "fwdadd:qr":
        import io
        import services.forwarders_manager as fwd_mgr
        await event.answer("Generating QR...", alert=False)
        ok, msg, png_bytes = await fwd_mgr.start_qr_login_flow(ab.ADMIN_USER_ID, ab.API_ID, ab.API_HASH)
        if not ok or not png_bytes:
            await event.respond(f"❌ {msg}", buttons=ab._home_keyboard())
            return True

        buf = io.BytesIO(png_bytes)
        buf.name = "qr_login.png"
        qr_msg = await event.client.send_file(
            ab.ADMIN_USER_ID,
            buf,
            caption="Scan in Telegram:\nSettings > Devices > Link Desktop",
            buttons=[[Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")]],
        )

        generation = fwd_mgr.current_login_generation(ab.ADMIN_USER_ID)

        async def _watch_qr():
            ok_qr, status_qr, cl_qr = await fwd_mgr.wait_for_qr_login(
                ab.ADMIN_USER_ID, timeout=120.0, generation=generation
            )
            if status_qr == "STALE":
                return  # superseded by a newer login; touch nothing
            try:
                await qr_msg.delete()
            except Exception:
                pass
            if status_qr == "2FA_REQUIRED":
                ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add_fwd_password"}
                await event.client.send_message(
                    ab.ADMIN_USER_ID,
                    "Enter 2FA password:",
                    buttons=[[Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")]],
                )
                return
            if not ok_qr:
                if status_qr == "EXPIRED":
                    await event.client.send_message(
                        ab.ADMIN_USER_ID,
                        "QR expired.",
                        buttons=[
                            [Button.inline("Retry QR", data="fwdadd:qr", style="primary")],
                            [Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")],
                        ],
                    )
                return
            disp = await ab._activate_authenticated_forwarder(
                bot, generation=generation
            )
            if disp:
                await event.client.send_message(
                    ab.ADMIN_USER_ID,
                    f"✅ Added forwarder: **{disp}**",
                    buttons=ab._home_keyboard(),
                    parse_mode="markdown",
                )

        ab._spawn_background(_watch_qr())
        return True

    if data_str == "fwdjoin:confirm":
        await ab._message_delete_send(
            event,
            "👥 **Auto-Join Groups?**\n\nEvery connected forwarder account will try to join every destination group it is not in yet. "
            "Joining many groups at once can trigger Telegram limits on those accounts.",
            buttons=[
                [Button.inline("Yes, auto-join", data="fwdjoin:all", style="success")],
                [Button.inline(ab.texts.BTN_CANCEL, data="forwarders:view")],
            ],
            parse_mode="markdown",
        )
        return True

    if data_str == "fwdjoin:all":
        conn_fcs = [
            fc
            for fc in ab.forward_clients_ref
            if fc and hasattr(fc, "is_connected") and fc.is_connected()
        ]
        if not conn_fcs:
            await event.answer("No connected forwarder accounts available.", alert=True)
            return True
        await event.answer("🔄 Starting destination sync across all accounts...", alert=True)
        status_msg = await event.client.send_message(
            ab.ADMIN_USER_ID,
            "🔄 **Auto-joining destination groups across all accounts in background...**",
            parse_mode="markdown",
        )
        import services.forwarders_manager as fwd_mgr
        shared_status = status_msg if len(conn_fcs) == 1 else None
        for fc in conn_fcs:
            ab._spawn_background(
                fwd_mgr.auto_join_destinations_for_client(
                    fc,
                    bot_client=event.client,
                    admin_user_id=ab.ADMIN_USER_ID,
                    status_message=shared_status,
                    user_client=ab.user_client_ref,
                )
            )
        return True

    fwddel_match = re.match(r"^fwddel:(\d+)$", data_str)
    if fwddel_match:
        aid = int(fwddel_match.group(1))
        accts = await ab.db.run_async(ab.db.list_forward_accounts)
        acct = next((a for a in accts if a["id"] == aid), None)
        if not acct:
            await event.answer("Account not found.", alert=True)
            return True
        disp = acct.get("display_name") or acct.get("phone") or acct.get("session_name")
        import services.forwarders_manager as fwd_mgr

        env_warning = fwd_mgr.env_readd_warning(acct.get("session_name"))
        text = (
            f"⚠️ **Remove Forwarder Account?**\n\n"
            f"Remove **{disp}** for real? It will be logged out, its "
            f"session files deleted, and any running join cancelled. "
            f"This cannot be undone without logging in again."
        )
        if env_warning:
            text += f"\n\n{env_warning}"
        pause_btn = (
            Button.inline("▶ Resume instead", data=f"fwdresume:{aid}", style="success")
            if not acct.get("active")
            else Button.inline("⏸ Pause instead", data=f"fwdpause:{aid}")
        )
        buttons = [
            [Button.inline("Yes, Remove", data=f"fwddelyes:{aid}", style="danger")],
            [pause_btn],
            [Button.inline(ab.texts.BTN_CANCEL_X, data="forwarders:view")],
        ]
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="markdown")
        return True

    fwdpause_match = re.match(r"^fwdpause:(\d+)$", data_str)
    fwdresume_match = re.match(r"^fwdresume:(\d+)$", data_str)
    if fwdpause_match or fwdresume_match:
        pausing = bool(fwdpause_match)
        aid = int((fwdpause_match or fwdresume_match).group(1))
        accts = await ab.db.run_async(ab.db.list_forward_accounts)
        acct = next((a for a in accts if a["id"] == aid), None)
        if not acct:
            await event.answer("Account not found.", alert=True)
            return True
        import services.forwarders_manager as fwd_mgr

        s_name = acct.get("session_name")
        disp = acct.get("display_name") or acct.get("phone") or s_name
        if pausing:
            fwd_mgr.cancel_join_tasks(s_name)
            for cl in list(ab.forward_clients_ref):
                if ab.forwarder_identity(cl) == s_name:
                    # Out of every pool, but kept connected for Resume.
                    fwd_mgr.register_paused_client(s_name, cl)
                    ab.remove_forward_client(cl)
                    main_mod = ab._get_main_module()
                    pool = getattr(main_mod, "forward_clients_pool", None)
                    if pool is not None and cl in pool:
                        pool.remove(cl)
            await ab.db.run_async(
                ab.db.set_forward_account_active, aid, False, "paused"
            )
            await event.answer(f"⏸ {disp} paused (session kept).", alert=True)
        else:
            await ab.db.run_async(
                ab.db.set_forward_account_active, aid, True, "unknown"
            )
            cl = fwd_mgr.pop_paused_client(s_name)
            if cl is not None and getattr(cl, "is_connected", lambda: False)():
                probe = await fwd_mgr.check_and_record_account_health(
                    cl, s_name, bot_client=event.client,
                    admin_user_id=ab.ADMIN_USER_ID,
                )
                if probe["status"] == "ok":
                    ab.add_forward_client(cl)
                    main_mod = ab._get_main_module()
                    pool = getattr(main_mod, "forward_clients_pool", None)
                    if pool is not None and cl not in pool:
                        pool.append(cl)
                    await event.answer(f"▶ {disp} resumed.", alert=True)
                else:
                    await event.answer(
                        f"⚠️ {disp} is {probe['status']} — not resumed.",
                        alert=True,
                    )
            else:
                await event.answer(
                    f"▶ {disp} will reconnect on next restart.", alert=True
                )
        text, buttons = await ab._forwarders_menu_payload()
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="html")
        return True

    fwddelyes_match = re.match(r"^fwddelyes:(\d+)$", data_str)
    if fwddelyes_match:
        aid = int(fwddelyes_match.group(1))
        accts = await ab.db.run_async(ab.db.list_forward_accounts)
        acct = next((a for a in accts if a["id"] == aid), None)
        if acct:
            import services.forwarders_manager as fwd_mgr

            s_name = acct.get("session_name")
            disp = acct.get("display_name") or acct.get("phone") or s_name
            client = fwd_mgr.peek_paused_client(s_name)
            for cl in list(ab.forward_clients_ref):
                if ab.forwarder_identity(cl) == s_name:
                    client = cl
                    ab.remove_forward_client(cl)
                    main_mod = ab._get_main_module()
                    pool = getattr(main_mod, "forward_clients_pool", None)
                    if pool is not None and cl in pool:
                        pool.remove(cl)
            # Cancel join work, log_out, delete session files — then the row.
            report = await fwd_mgr.remove_forward_account_session(client, s_name)
            await ab.db.run_async(ab.db.delete_forward_account, aid)
            notes = []
            notes.append(
                "logged out" if report["logged_out"] else "logout not confirmed"
            )
            notes.append(
                f"{len(report['session_files_deleted'])} session file(s) deleted"
            )
            if report["join_tasks_cancelled"]:
                notes.append(
                    f"{report['join_tasks_cancelled']} join task(s) cancelled"
                )
            text = f"🗑️ **{disp} removed** ({', '.join(notes)})."
            if report["env_warning"]:
                text += f"\n\n{report['env_warning']}"
            if report["errors"]:
                text += "\n⚠️ " + "; ".join(report["errors"])
            await event.client.send_message(
                ab.ADMIN_USER_ID, text, parse_mode="markdown"
            )
            await event.answer("🗑️ Forwarder account removed.")
        text, buttons = await ab._forwarders_menu_payload()
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="html")
        return True
    return False
