"""Navigation and settings callbacks."""

import logging
import re

from telethon import Button

import admin_bot as ab

logger = logging.getLogger("admin_bot")

async def handle(bot, event, data_str):
    # ---- Pure navigation -----------------------------------------------
    if data_str == "menu:home":
        await event.answer(ab.texts.BTN_HOME)
        await ab._message_delete_send(event, ab._home_text(), buttons=ab._home_inline_keyboard(), parse_mode="html", rich_html=ab._home_rich())
        return True

    if data_str == "menu:sources":
        suppliers = ab.db.list_suppliers(active_only=False)
        text = ab._sources_menu_text(suppliers)
        if not suppliers:
            text += ab.texts.SOURCE_ADD_PROMPT_PLAIN
        await ab._message_delete_send(event, text, buttons=ab._sources_buttons(suppliers), parse_mode=None, rich_html=ab._sources_rich(suppliers))
        return True

    if data_str == "menu:destinations":
        await event.answer()
        destinations = await ab.db.run_async(ab.db.get_destination_health)
        text = ab._destinations_menu_text(destinations)
        await ab._message_delete_send(
            event, text, buttons=ab._destinations_buttons(destinations), parse_mode="markdown",
            rich_html=ab._destinations_rich(destinations),
        )
        return True

    if data_str == "menu:settings":
        text, buttons = ab._settings_payload()
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="markdown")
        return True

    if data_str == "menu:status":
        await ab._message_delete_send(
            event, ab._status_report_text(), buttons=ab._status_buttons(), parse_mode="html",
            rich_html=ab._status_rich(),
        )
        return True

    if data_str == "menu:help":
        await ab._message_delete_send(
            event, ab._help_text(), buttons=ab._home_button_row(), parse_mode="markdown"
        )
        return True

    # ---- Custom-emoji headers -------------------------------------------
    # "headeradd" is the ➕ row inside the /headers list. "home:headers" has
    # no button any more, but old messages still carry it and it costs
    # nothing to keep honouring them.
    if data_str in ("home:headers", "menu:headers", "headeradd"):
        await event.answer("Headers")
        headers = ab.db.list_headers()
        if data_str == "headeradd":
            ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "addheader"}
            await ab._message_delete_send(
                event,
                ab.texts.HEADER_ADD_PROMPT.format(n=ab.HEADER_EMOJI_COUNT),
                buttons=[[Button.inline(ab.texts.BTN_CANCEL, data="wiz:cancel")]],
                parse_mode="markdown",
            )
            return True
        text, entities = ab._headers_menu_payload(headers)
        await ab._message_delete_send(
            event,
            text,
            buttons=ab._headers_buttons(headers),
            formatting_entities=entities,
            rich_html=ab._headers_rich(headers),
        )
        return True

    # Custom-emoji toggle: ON publishes the saved custom-emoji header, OFF
    # publishes plain "WTB" with no header entities (premium emoji don't
    # render for non-Premium viewers). Persisted in app_settings via
    # db.set_headers_custom_emoji_enabled; redrawn list shows the new state.
    if data_str == "headertoggle":
        enabled = not ab.db.headers_custom_emoji_enabled()
        await ab.db.run_async(ab.db.set_headers_custom_emoji_enabled, enabled)
        logger.info("Headers custom emoji toggled %s", "ON" if enabled else "OFF")
        await event.answer(
            ab.texts.HEADERS_CUSTOM_EMOJI_ANSWER_ON
            if enabled
            else ab.texts.HEADERS_CUSTOM_EMOJI_ANSWER_OFF
        )
        await ab.db.run_async(
            ab.db.record_audit,
            "headers_custom_emoji_toggled",
            None,
            actor_id=event.sender_id,
            detail="on" if enabled else "off",
        )
        headers = ab.db.list_headers()
        text, entities = ab._headers_menu_payload(
            headers, custom_emoji_enabled=enabled
        )
        await ab._message_delete_send(
            event,
            text,
            buttons=ab._headers_buttons(headers, custom_emoji_enabled=enabled),
            formatting_entities=entities,
            rich_html=ab._headers_rich(headers, custom_emoji_enabled=enabled),
        )
        return True

    # Delete picker, mirroring the Forwarders remove picker: "headerremove"
    # opens it, "headerremove:page:<n>" paginates. #n rows reuse the
    # existing delheader: preview/confirm unchanged; Back returns to list.
    picker_match = re.match(r"^headerremove(?::page:(\d+))?$", data_str)
    if picker_match:
        page = int(picker_match.group(1) or 0)
        text, entities, buttons = ab._headers_delete_picker_payload(
            ab.db.list_headers(), page
        )
        await ab._message_delete_send(
            event, text, buttons=buttons, formatting_entities=entities
        )
        return True

    m = re.match(r"^delheader:(\d+)$", data_str)
    if m:
        header_id = int(m.group(1))
        header = ab.db.get_header(header_id)
        if header is None:
            await event.answer(ab.texts.HEADER_GONE, alert=True)
            return True
        headers = ab.db.list_headers()
        pos = next((i for i, h in enumerate(headers, 1) if h["id"] == header_id), "?")
        glyphs = "".join(str(e.get("alt") or "") for e in (header.get("emoji") or [])) or str(header.get("text") or "?")
        await ab._message_delete_send(
            event,
            f"**Delete header #{pos}?**\n\n{glyphs}\n\nPosts will stop drawing this header. Undo is offered after deletion.",
            buttons=[
                [Button.inline("Yes, delete", data=f"delheader_yes:{header_id}", style="danger")],
                [Button.inline(ab.texts.BTN_CANCEL, data="menu:headers")],
            ],
            parse_mode="markdown",
        )
        return True

    m = re.match(r"^delheader_yes:(\d+)$", data_str)
    if m:
        header_id = int(m.group(1))
        header = ab.db.get_header(header_id)
        if header is None:
            await event.answer(ab.texts.HEADER_GONE, alert=True)
            deleted_note = ""
        else:
            ab._last_deleted_header = {
                "id": header["id"],
                "emoji": header.get("emoji") or [],
                "text": header.get("text") or "",
            }
            await ab.db.run_async(ab.db.delete_header, header_id)
            logger.info("Deleted header #%s", header_id)
            await event.answer(ab.texts.HEADER_DELETED_ANSWER.format(id=header_id))
            await ab.db.run_async(
                ab.db.record_audit,
                "header_deleted",
                None,
                actor_id=event.sender_id,
                detail=f"header #{header_id}",
            )
            deleted_note = ab.texts.HEADER_DELETED.format(id=header_id).strip()

        headers = ab.db.list_headers()
        text, entities = ab._headers_menu_payload(headers, prefix_note=deleted_note)
        buttons = ab._headers_buttons(headers, undo_header_id=header_id if header else None)
        await ab._message_delete_send(
            event,
            text,
            buttons=buttons,
            formatting_entities=entities,
            rich_html=ab._headers_rich(headers),
        )
        return True

    undo_m = re.match(r"^undoheader:(\d+)$", data_str)
    if undo_m:
        hid = int(undo_m.group(1))
        if ab._last_deleted_header and ab._last_deleted_header.get("id") == hid and ab._last_deleted_header.get("emoji"):
            try:
                new_id = await ab.db.run_async(ab.db.add_header, ab._last_deleted_header["emoji"])
                ab._last_deleted_header = None
                await event.answer(f"Restored as header #{new_id}! ✅")
            except Exception:
                await event.answer("Could not restore header", alert=True)
        else:
            await event.answer("No header to undo", alert=True)
        headers = ab.db.list_headers()
        text, entities = ab._headers_menu_payload(headers)
        await ab._message_delete_send(
            event,
            text,
            buttons=ab._headers_buttons(headers),
            formatting_entities=entities,
            rich_html=ab._headers_rich(headers),
        )
        return True

    if data_str.startswith("home:"):
        home_action = data_str.split(":", 1)[1]
        if home_action == "pending":
            await ab._send_pending_page(event, bot, 0)
            return True
        if home_action == "toggle":
            paused = ab.db.is_paused()
            await ab.db.run_async(ab.db.set_paused, not paused)
            await event.answer(
                ab.texts.PAUSE_ANSWER_ON if not paused else ab.texts.PAUSE_ANSWER_OFF
            )
            await ab._message_delete_send(event, ab._home_text(), buttons=ab._home_inline_keyboard(), parse_mode="html", rich_html=ab._home_rich())
            return True
        if home_action == "sleep":
            asleep = ab.db.is_buyer_asleep()
            await ab.db.run_async(ab.db.set_buyer_asleep, not asleep)
            await event.answer(
                ab.texts.ASLEEP_ANSWER_ON if not asleep else ab.texts.ASLEEP_ANSWER_OFF
            )
            await ab._message_delete_send(event, ab._home_text(), buttons=ab._home_inline_keyboard(), parse_mode="html", rich_html=ab._home_rich())
            return True
        if home_action == "skipped":
            skips = ab.db.get_skipped_listings(limit=ab._LIST_PAGE_SIZE, offset=0)
            if not skips:
                await ab._message_delete_send(
                    event,
                    ab.texts.SKIPPED_EMPTY,
                    buttons=ab._home_button_row(),
                )
                return True
            total = ab.db.count_skipped_listings()
            text, buttons = ab._skipped_digest(skips, 0, total)
            await ab._message_delete_send(event, text, buttons=buttons, parse_mode="markdown", rich_html=ab._skipped_rich(skips, 0, total))
            return True
        if home_action == "published":
            rows = ab.db.get_published_listings(limit=ab._LIST_PAGE_SIZE, offset=0)
            if not rows:
                await ab._message_delete_send(
                    event,
                    ab.texts.PUBLISHED_EMPTY,
                    buttons=ab._home_button_row(),
                )
                return True
            total = ab.db.count_published_listings()
            text, buttons = ab._published_digest(rows, 0, total)
            await ab._message_delete_send(event, text, buttons=buttons, parse_mode="markdown", rich_html=ab._published_rich(rows, 0, total))
            return True
        await event.answer()
        return True

    if data_str == "published:search":
        ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "post_search"}
        prompt_id = await ab._message_edit_in_place(
            event,
            ab.texts.SEARCH_PROMPT,
            buttons=[Button.inline(ab.texts.BTN_CANCEL, data="wiz:cancel")],
            parse_mode="markdown",
        )
        if prompt_id:
            state = dict(ab._wizard_state.get(ab.ADMIN_USER_ID) or {})
            state["prompt_message_id"] = prompt_id
            ab._wizard_state[ab.ADMIN_USER_ID] = state
        return True

    if data_str == "wiz:cancel":
        import services.forwarders_manager as fwd_mgr
        fwd_mgr.clear_in_flight_login(ab.ADMIN_USER_ID)
        # Dropping the wizard must ALSO drop any half-typed edit draft:
        # otherwise the stale text silently resurrects on a later Approve
        # of the same listing (wizard-draft leak).
        wiz = ab._wizard_state.pop(ab.ADMIN_USER_ID, None)
        edit_cancelled = bool(wiz and wiz.get("step") == "edit" and wiz.get("listing_id"))
        if edit_cancelled:
            ab._drafts.pop(wiz["listing_id"], None)
        await event.answer(ab.texts.CANCELLED)
        # Replace the prompt in place so its buttons don't stay live-looking
        # (delete+send fallback inside the helper if the edit fails).
        await ab._message_edit_in_place(
            event, ab.texts.CANCELLED, buttons=ab._home_button_row(), parse_mode="markdown"
        )
        if edit_cancelled:
            try:
                await event.client.send_message(
                    ab.ADMIN_USER_ID,
                    ab.texts.EDIT_CANCELLED,
                    parse_mode="markdown",
                )
            except Exception:
                pass
        return True
    return False
