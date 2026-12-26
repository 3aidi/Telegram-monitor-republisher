"""Admin command handlers (slash commands and reply-keyboard buttons)."""

import logging
import os

from telethon import Button, events

import admin_bot as ab

logger = logging.getLogger("admin_bot")

def register(bot, check_admin):
    @bot.on(events.NewMessage(pattern=r"^(?:/start|/home|/menu|🏠 Home)$"))
    async def handle_start(event):
        if not await check_admin(event):
            return
        await ab._reply_rich_or_text(
            event, ab._home_rich(), ab._home_text(),
            buttons=ab._home_inline_keyboard(), parse_mode="html",
        )

    @bot.on(events.NewMessage(pattern=r"^(?:/help|❓ Help)$"))
    async def handle_help(event):
        if not await check_admin(event):
            return
        await event.reply(
            ab._help_text(), buttons=ab._home_button_row(), parse_mode="markdown"
        )

    @bot.on(events.NewMessage(pattern=r"^/cancel$"))
    async def handle_cancel(event):
        if not await check_admin(event):
            return
        wiz = ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
        if wiz and wiz.get("prompt_message_id"):
            try:
                await bot.delete_messages(ab.ADMIN_USER_ID, [wiz["prompt_message_id"]])
            except Exception:
                pass
        if wiz and wiz.get("step") == "edit" and wiz.get("listing_id"):
            ab._drafts.pop(wiz["listing_id"], None)
        await event.reply(
            ab.texts.CANCELLED + "\n\n" + ab._home_text(),
            buttons=ab._home_inline_keyboard(), parse_mode="html",
        )

    @bot.on(events.NewMessage(pattern=r"^(?:/suppliers|/sources|📋 Sources)"))
    async def handle_suppliers(event):
        if not await check_admin(event):
            return
        suppliers = ab.db.list_suppliers(active_only=False)
        text = ab._sources_menu_text(suppliers)
        if not suppliers:
            text += "\nTap ➕ Add Source to configure your first one."
        await ab._reply_rich_or_text(
            event, ab._sources_rich(suppliers), text,
            buttons=ab._sources_buttons(suppliers), parse_mode=None,
        )

    @bot.on(events.NewMessage(pattern=ab.HEADERS_ROUTE_RE))
    async def handle_headers(event):
        if not await check_admin(event):
            return
        headers = ab.db.list_headers()
        text, entities = ab._headers_menu_payload(headers)
        await ab._reply_rich_or_text(
            event, ab._headers_rich(headers), text,
            buttons=ab._headers_buttons(headers), parse_mode="markdown",
            formatting_entities=entities or None,
        )

    @bot.on(events.NewMessage(pattern=r"^(?:/pause|/resume|⏸ All Stop|▶ All Start|🟡 Pause|⏸ Pause|▶ Resume)$"))
    async def handle_pause_toggle(event):
        if not await check_admin(event):
            return
        # /pause and /resume are explicit states, not toggles: repeating
        # /pause must never resume. Legacy keyboard labels keep toggle.
        text_in = (getattr(event, "raw_text", "") or "").strip()
        if text_in == "/pause":
            target = True
        elif text_in == "/resume":
            target = False
        else:
            target = not ab.db.is_paused()
        await ab.db.run_async(ab.db.set_paused, target)
        state_label = ab.texts.PAUSE_ON if target else ab.texts.PAUSE_OFF
        await event.reply(
            state_label,
            buttons=ab._home_inline_keyboard(),
            parse_mode="markdown",
        )

    @bot.on(events.NewMessage(pattern=r"^(?:💤 I'm Asleep|☀️ I'm Awake|💤 Sleep|☀️ Wake)$"))
    async def handle_asleep_toggle(event):
        if not await check_admin(event):
            return
        text_in = (getattr(event, "raw_text", "") or "").strip()
        if "Asleep" in text_in or text_in.endswith("Sleep"):
            target = True
        elif "Awake" in text_in or text_in.endswith("Wake"):
            target = False
        else:
            target = not ab.db.is_buyer_asleep()
        await ab.db.run_async(ab.db.set_buyer_asleep, target)
        state_label = ab.texts.ASLEEP_ON if target else ab.texts.ASLEEP_OFF
        await event.reply(state_label, buttons=ab._home_inline_keyboard(), parse_mode="markdown")

    @bot.on(events.NewMessage(pattern=r"^/addsupplier(?:\s+(.+))?"))
    async def handle_add_supplier(event):
        if not await check_admin(event):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        if not arg:
            ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "add"}
            await event.reply(
                ab.texts.SOURCE_ADD_PROMPT,
                buttons=ab._home_keyboard(),
            )
            return
        await ab._run_add_supplier_flow(event, arg)

    @bot.on(events.NewMessage(pattern=r"^/adddestination(?:\s+(.+))?"))
    async def handle_add_destination(event):
        if not await check_admin(event):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        if not arg:
            await event.reply(
                ab.texts.DEST_ADD_USAGE,
                buttons=ab._home_keyboard(),
            )
            return
        await ab._run_add_destination_flow(event, arg)

    @bot.on(events.NewMessage(pattern=r"^(?:/setchannel|/setmainchannel|/mainchannel)(?:\s+(.+))?"))
    async def handle_set_main_channel(event):
        if not await check_admin(event):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        if not arg:
            ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "set_main_channel"}
            current = ab.get_dest_channel()
            await event.reply(
                ab.texts.MAIN_CHANNEL_CARD.format(current=current or "(None)"),
                buttons=[[Button.inline(ab.texts.BTN_CANCEL, data="wiz:cancel")]],
                parse_mode="markdown",
            )
            return
        await ab._run_set_main_channel_flow(event, arg)

    @bot.on(events.NewMessage(pattern=ab.DESTINATIONS_ROUTE_RE))
    async def handle_destinations(event):
        if not await check_admin(event):
            return
        destinations = await ab.db.run_async(ab.db.get_destination_health)
        await ab._reply_rich_or_text(
            event, ab._destinations_rich(destinations),
            ab._destinations_menu_text(destinations),
            buttons=ab._destinations_buttons(destinations), parse_mode="markdown",
        )

    @bot.on(events.NewMessage(pattern=r"^/syncdestinations\b"))
    async def handle_sync_destinations(event):
        if not await check_admin(event):
            return
        # Forwarders ONLY. Sync registers writable groups as destinations
        # and LEAVES unwritable ones — running it on the main account
        # could make main leave its own groups and turn every group it
        # can write in into a destination.
        connected = [
            fc for fc in ab.forward_clients_ref
            if fc and hasattr(fc, "is_connected") and fc.is_connected()
            and fc is not ab.user_client_ref
        ]
        if not connected:
            await event.reply(
                "⚠️ Cannot sync: no forwarder account is connected. "
                "The main account is never used for destination sync.",
                buttons=ab._home_keyboard(),
            )
            return
        status_msg = await event.reply(ab.texts.SYNC_SCANNING)
        main_mod = ab._get_main_module()
        try:
            added = 0
            for cl in connected:
                added += await main_mod.sync_destinations_from_forward_client(cl, bot)
            if added:
                await status_msg.edit(
                    ab.texts.SYNC_ADDED.format(n=added),
                    buttons=ab._home_keyboard(),
                )
            else:
                await status_msg.edit(
                    ab.texts.SYNC_NONE,
                    buttons=ab._home_keyboard(),
                )
        except Exception as exc:
            logger.exception("Error running /syncdestinations")
            await status_msg.edit(ab.texts.SYNC_FAIL.format(error=exc), buttons=ab._home_keyboard())

    @bot.on(events.NewMessage(pattern=r"^(?:/forwarders|👥 Forwarders)"))
    async def handle_forwarders(event):
        if not await check_admin(event):
            return
        text, buttons = await ab._forwarders_menu_payload()
        await ab._reply_rich_or_text(
            event, await ab._forwarders_rich(), text, buttons=buttons, parse_mode="html"
        )

    @bot.on(events.NewMessage(pattern=r"^/removesupplier(?:\s+(.+))?"))
    async def handle_remove_supplier(event):
        if not await check_admin(event):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        if not arg:
            await event.reply(
                ab.texts.SOURCE_REMOVE_USAGE,
                buttons=ab._home_keyboard(),
            )
            return

        s = ab.db.get_supplier_by_chat(username=arg.lstrip("@"))
        if not s:
            await event.reply(ab.texts.SOURCE_REMOVE_MISSING.format(name=arg.lstrip('@')), buttons=ab._home_keyboard())
            return
        await ab.db.run_async(ab.db.delete_supplier, s["id"])
        await ab.db.run_async(
            ab.db.record_audit,
            "supplier_deleted",
            None,
            actor_id=event.sender_id,
            detail=f"@{arg.lstrip('@')}",
        )
        await event.reply(ab.texts.SOURCE_REMOVED.format(name=arg.lstrip('@')), buttons=ab._home_keyboard())

    @bot.on(events.NewMessage(pattern=r"^/dedupe_suppliers$"))
    async def handle_dedupe_suppliers(event):
        if not await check_admin(event):
            return
        summary = await ab.db.run_async(ab.db.dedupe_suppliers)
        merges = summary.get("merges", [])
        if not merges:
            await event.reply(
                ab.texts.DEDUPE_NONE,
                buttons=ab._home_keyboard(),
            )
            return
        lines = [ab.texts.DEDUPE_TITLE.format(n=summary['rows_removed'])]
        for m in merges:
            lines.append(ab.texts.DEDUPE_LINE.format(removed=m['removed'], into=m['merged_into']))
        for m in merges:
            await ab.db.run_async(
                ab.db.record_audit,
                "supplier_dedupe",
                None,
                actor_id=event.sender_id,
                detail=str(m),
            )
        await event.reply("\n".join(lines), buttons=ab._home_keyboard(), parse_mode="markdown")
        suppliers = ab.db.list_suppliers(active_only=False)
        await event.client.send_message(
            ab.ADMIN_USER_ID,
            ab._sources_menu_text(suppliers),
            buttons=ab._sources_buttons(suppliers),
            parse_mode=None,
        )

    @bot.on(events.NewMessage(pattern=r"^/reseed_from_env$"))
    async def handle_reseed_from_env(event):
        if not await check_admin(event):
            return
        raw = os.environ.get("SOURCE_CHANNELS", "")
        channels = [ch.strip() for ch in raw.split(",") if ch.strip()]
        preview = ", ".join(f"`{c}`" for c in channels) if channels else ab.texts.RESEED_NONE
        await event.reply(
            ab.texts.RESEED_ASK.format(preview=preview),
            buttons=[
                [Button.inline(ab.texts.BTN_RESEED_YES, data="reseed:yes", style="success")],
                [Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")],
            ],
        )

    @bot.on(events.NewMessage(pattern=r"^(?:/status|📊 Status)"))
    async def handle_status(event):
        if not await check_admin(event):
            return
        # Status screen removed; numbers live on Home.
        await ab._reply_rich_or_text(
            event, ab._home_rich(), ab._home_text(),
            buttons=ab._home_inline_keyboard(), parse_mode="html",
        )

    @bot.on(events.NewMessage(pattern=r"^(?:/pending|🟡 Pending|⏳ Pending|/review|⏳ Review)"))
    async def handle_pending(event):
        if not await check_admin(event):
            return
        await ab._send_pending_page(event, bot, 0)

    @bot.on(events.NewMessage(pattern=r"^/(?:skipall|skipallpending)(?:\s+(confirm))?$"))
    async def handle_skip_all(event):
        if not await check_admin(event):
            return
        arg = (event.pattern_match.group(1) or "").strip().lower()
        count = ab.db.count_pending_listings()
        if count == 0:
            await event.reply(ab.texts.NO_PENDING_PAGE, buttons=ab._home_keyboard())
            return
        if arg == "confirm":
            skipped_count = await ab.db.run_async(
                ab.db.skip_all_pending_listings, actor_id=event.sender_id
            )
            ab._drafts.clear()
            ab._review_session_total = 0
            ab._review_session_done = 0
            await event.reply(
                ab.texts.SKIP_ALL_DONE.format(count=skipped_count),
                buttons=ab._home_keyboard(),
                parse_mode="markdown",
            )
            return
        confirm_buttons = [
            [
                Button.inline(ab.texts.BTN_SKIP_ALL_YES, data="confirm_skip_all_pending", style="danger"),
                Button.inline(ab.texts.BTN_CANCEL, data="cancel_skip_all"),
            ]
        ]
        await event.reply(
            ab.texts.SKIP_ALL_CONFIRM.format(count=count),
            buttons=confirm_buttons,
            parse_mode="markdown",
        )

    @bot.on(events.NewMessage(pattern=r"^(?:/skipped|🔴 Skipped|🚫 Skipped)"))
    async def handle_skipped(event):
        if not await check_admin(event):
            return
        skips = ab.db.get_skipped_listings(limit=ab._LIST_PAGE_SIZE, offset=0)
        if not skips:
            await event.reply(ab.texts.SKIPPED_EMPTY, buttons=ab._home_keyboard())
            return

        total = ab.db.count_skipped_listings()
        text, buttons = ab._skipped_digest(skips, 0, total)
        await ab._reply_rich_or_text(
            event, ab._skipped_rich(skips, 0, total), text,
            buttons=buttons, parse_mode="markdown",
        )

    @bot.on(events.NewMessage(pattern=r"^(?:/published|🟢 Published|✅ Published|/posts|✅ Posts)"))
    async def handle_published(event):
        if not await check_admin(event):
            return
        rows = ab.db.get_published_listings(limit=ab._LIST_PAGE_SIZE, offset=0)
        if not rows:
            await event.reply(ab.texts.PUBLISHED_EMPTY, buttons=ab._home_keyboard())
            return

        total = ab.db.count_published_listings()
        text, buttons = ab._published_digest(rows, 0, total)
        await ab._reply_rich_or_text(
            event, ab._published_rich(rows, 0, total), text,
            buttons=buttons, parse_mode="markdown",
        )

    @bot.on(events.NewMessage(pattern=r"^/post(?:[ \t]+(\d+))?"))
    async def handle_post(event):
        if not await check_admin(event):
            return
        arg = event.pattern_match.group(1)
        if not arg:
            await event.reply(
                ab.texts.POST_USAGE,
                buttons=ab._home_keyboard(),
            )
            return
        post = ab.db.get_post_by_number(int(arg))
        if not post:
            await event.reply(
                ab.texts.POST_NOT_FOUND.format(text=arg),
                buttons=ab._home_keyboard(),
            )
            return
        text, buttons = ab._post_card(post)
        await event.reply(text, buttons=buttons, parse_mode="markdown")

    @bot.on(events.NewMessage(pattern=r"^/sold(?:[ \t]+(\d+))?"))
    async def handle_sold(event):
        if not await check_admin(event):
            return
        arg = event.pattern_match.group(1)
        if not arg:
            await event.reply(
                ab.texts.SOLD_USAGE,
                buttons=ab._home_keyboard(),
            )
            return
        post = ab.db.get_post_by_number(int(arg))
        if not post:
            await event.reply(
                ab.texts.SOLD_NOT_FOUND.format(post=arg), buttons=ab._home_button_row()
            )
            return
        await event.reply(
            ab.texts.SOLD_CONFIRM.format(post=post.get("post_number") or arg),
            buttons=[
                [Button.inline(ab.texts.BTN_SOLD_YES, data=f"sold_yes:{post['id']}", style="danger")],
                [Button.inline(ab.texts.BTN_CANCEL, data="menu:home")],
            ],
            parse_mode="markdown",
        )

    @bot.on(events.NewMessage(pattern=r"^/setseq(?:[ \t]+(\d+))?"))
    async def handle_setseq(event):
        if not await check_admin(event):
            return
        arg = event.pattern_match.group(1)
        cur_seq = ab.db.get_setting("post_counter") or ab.db.get_setting("post_seq") or "0"
        try:
            cur_int = int(cur_seq)
        except ValueError:
            cur_int = 0
        if not arg:
            await event.reply(
                f"🔢 **Post Sequence Number**\n\n"
                f"• Current sequence counter: `#{cur_int}`\n"
                f"• Next published post will be: `#{cur_int + 1}`\n\n"
                f"To change the sequence, send:\n`/setseq <next_post_number>`\n"
                f"Example: `/setseq 854` sets next post to `#854`.",
                buttons=ab._home_keyboard(),
                parse_mode="markdown",
            )
            return
        target = int(arg)
        if target < 1:
            await event.reply("⚠️ Sequence number must be at least 1.", buttons=ab._home_keyboard())
            return
        if target <= cur_int:
            await event.reply(
                f"⚠️ Next post is already #{cur_int + 1}. "
                "Setting it backwards would duplicate existing post numbers.",
                buttons=ab._home_keyboard(),
            )
            return
        val = target - 1
        await ab.db.run_async(ab.db.set_setting, "post_counter", str(val))
        await ab.db.run_async(ab.db.set_setting, "post_seq", str(val))
        await ab.db.run_async(
            ab.db.record_audit,
            "set_seq",
            None,
            actor_id=event.sender_id,
            detail=f"Next post set to #{target} (counter={val})",
        )
        await event.reply(
            f"✅ **Sequence Updated**\n\nNext published post will be **#{target}**.",
            buttons=ab._home_keyboard(),
            parse_mode="markdown",
        )

    @bot.on(events.NewMessage(pattern=r"^(?:/health|🩺 Health)"))
    async def handle_health(event):
        if not await check_admin(event):
            return
        user_ok = "🟢 Connected" if (ab.user_client_ref and ab.user_client_ref.is_connected()) else "🔴 Disconnected"
        if ab.forward_clients_ref:
            conn_count = len([c for c in ab.forward_clients_ref if c and hasattr(c, "is_connected") and c.is_connected()])
            fwd_ok = f"🟢 Connected ({conn_count}/{len(ab.forward_clients_ref)} in pool)"
        elif ab.forward_client_ref:
            fwd_ok = "🟢 Connected" if (hasattr(ab.forward_client_ref, "is_connected") and ab.forward_client_ref.is_connected()) else "🔴 Disconnected"
        else:
            fwd_ok = "⚪ Shared / Not separate"
        bot_ok = "🟢 Connected" if bot.is_connected() else "🔴 Disconnected"
        active_srcs = len(ab.db.list_suppliers(active_only=True))
        active_dests = len(ab.db.list_destinations(active_only=True))
        last_inbound_raw = ab.db.get_setting("last_inbound_at", None)
        last_inbound_disp = ab._relative_time(last_inbound_raw) if last_inbound_raw else "None recorded"

        report = ab.texts.HEALTH_STATUS.format(
            user_status=user_ok,
            fwd_status=fwd_ok,
            bot_status=bot_ok,
            sources=active_srcs,
            dests=active_dests,
            last_msg=last_inbound_disp,
        )
        await event.reply(report, buttons=ab._home_keyboard(), parse_mode="markdown")

    @bot.on(events.NewMessage(pattern=r"^(?:/desthealth|/dest_health|/dhealth)$"))
    async def handle_dest_health_check(event):
        if not await check_admin(event):
            return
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
            await event.reply(
                f"📊 <b>Destination Health</b>\n"
                f"🟢 All healthy · {total_active} active · {len(rows)} total",
                buttons=health_btns,
                parse_mode="html",
            )
            return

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
        await event.reply(text, buttons=buttons, parse_mode="html")

    @bot.on(events.NewMessage(pattern=r"^/preview(?:[ \t]+(\d+))?"))
    async def handle_preview(event):
        if not await check_admin(event):
            return
        arg = (event.pattern_match.group(1) or "").strip()
        if not arg:
            await event.reply(
                ab.texts.PREVIEW_USAGE,
                buttons=ab._home_keyboard(),
            )
            return

        listing = ab.db.get_listing_by_id(int(arg))
        if not listing:
            await event.reply(ab.texts.NOT_FOUND_LISTING, buttons=ab._home_keyboard())
            return

        try:
            preview_text = await ab._build_preview_text(listing)
            await event.reply(
                ab.texts.PREVIEW.format(id=arg, text=preview_text),
                buttons=ab._listing_action_buttons(listing),
            )
        except Exception as exc:
            logger.warning("Preview too long to send for listing #%s: %s", arg, exc)
            await event.reply(
                ab.texts.PREVIEW_TOO_LONG.format(id=arg),
                buttons=ab._home_keyboard(),
            )
