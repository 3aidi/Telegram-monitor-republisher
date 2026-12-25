"""Pagination and suppliers callbacks."""

import logging
import re

from telethon import Button

import admin_bot as ab

logger = logging.getLogger("admin_bot")

async def handle(bot, event, data_str):
    # ---- List pagination ----------------------------------------------
    supage_match = re.match(r"^sup:page:(-?\d+)$", data_str)
    if supage_match:
        raw_page = int(supage_match.group(1))
        suppliers = ab.db.list_suppliers(active_only=False)
        start, _, _, _, _ = ab._page_window(len(suppliers), raw_page)
        page = start // ab._PAGE_SIZE
        await ab._message_delete_send(
            event,
            ab._sources_menu_text(suppliers, page),
            buttons=ab._sources_buttons(suppliers, page),
            parse_mode=None, rich_html=ab._sources_rich(suppliers, page),
        )
        return True

    destpage_match = re.match(r"^dest:page:(-?\d+)$", data_str)
    if destpage_match:
        await event.answer()
        raw_page = int(destpage_match.group(1))
        destinations = await ab.db.run_async(ab.db.get_destination_health)
        start, _, _, _, _ = ab._page_window(len(destinations), raw_page, page_size=ab._DEST_PAGE_SIZE)
        page = start // ab._DEST_PAGE_SIZE
        await ab._message_delete_send(
            event,
            ab._destinations_menu_text(destinations, page),
            buttons=ab._destinations_buttons(destinations, page),
            parse_mode=None, rich_html=ab._destinations_rich(destinations, page),
        )
        return True

    skippage_match = re.match(r"^skip:page:(-?\d+)$", data_str)
    if skippage_match:
        raw_page = int(skippage_match.group(1))
        total = ab.db.count_skipped_listings()
        start, _, _, _, _ = ab._page_window(total, raw_page, page_size=ab._LIST_PAGE_SIZE)
        page = start // ab._LIST_PAGE_SIZE
        skips = ab.db.get_skipped_listings(limit=ab._LIST_PAGE_SIZE, offset=start)
        text, buttons = ab._skipped_digest(skips, page, total)
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="markdown", rich_html=ab._skipped_rich(skips, page, total))
        return True

    pubpage_match = re.match(r"^pub:page:(-?\d+)$", data_str)
    if pubpage_match:
        raw_page = int(pubpage_match.group(1))
        total = ab.db.count_published_listings()
        start, _, _, _, _ = ab._page_window(total, raw_page, page_size=ab._LIST_PAGE_SIZE)
        page = start // ab._LIST_PAGE_SIZE
        rows = ab.db.get_published_listings(limit=ab._LIST_PAGE_SIZE, offset=start)
        text, buttons = ab._published_digest(rows, page, total)
        await ab._message_delete_send(event, text, buttons=buttons, parse_mode="markdown", rich_html=ab._published_rich(rows, page, total))
        return True

    pendpage_match = re.match(r"^pend:page:(-?\d+)$", data_str)
    if pendpage_match:
        raw_page = int(pendpage_match.group(1))
        await ab._send_pending_page(event, bot, raw_page)
        return True

    supmanage_match = re.match(r"^supmanage(?::page:(-?\d+))?$", data_str)
    if supmanage_match:
        page = int(supmanage_match.group(1) or 0)
        suppliers = ab.db.list_suppliers(active_only=False)
        start, _, _, _, _ = ab._page_window(len(suppliers), page)
        page = start // ab._PAGE_SIZE
        await ab._message_delete_send(
            event, "**Manage Sources**\nTap a source:",
            buttons=ab._sources_manage_buttons(suppliers, page), parse_mode="markdown",
        )
        return True

    destmanage_match = re.match(r"^destmanage(?::page:(-?\d+))?$", data_str)
    if destmanage_match:
        await event.answer()
        page = int(destmanage_match.group(1) or 0)
        destinations = await ab.db.run_async(ab.db.get_destination_health)
        start, _, _, _, _ = ab._page_window(
            len(destinations), page, page_size=ab._DEST_PAGE_SIZE
        )
        page = start // ab._DEST_PAGE_SIZE
        await ab._message_delete_send(
            event, "**Manage Destinations**\nTap a destination:",
            buttons=ab._destinations_manage_buttons(destinations, page),
            parse_mode="markdown",
        )
        return True

    # ---- Suppliers submenu ---------------------------------------------
    sup_match = re.match(r"^sup:(\d+)$", data_str)
    if sup_match:
        sid = int(sup_match.group(1))
        s = next(
            (x for x in ab.db.list_suppliers(active_only=False) if x["id"] == sid),
            None,
        )
        if not s:
            await event.answer("Source not found.", alert=True)
            return True
        await ab._edit_supplier_menu(event, s)
        return True

    suptoggle_match = re.match(r"^suptoggle:(\d+)$", data_str)
    if suptoggle_match:
        sid = int(suptoggle_match.group(1))
        s = next(
            (x for x in ab.db.list_suppliers(active_only=False) if x["id"] == sid),
            None,
        )
        if not s:
            await event.answer("Source not found.", alert=True)
            return True
        await ab.db.run_async(ab.db.set_supplier_active, s["channel_username"], not s["active"])
        ab.notify_supplier_change()
        await ab.db.run_async(
            ab.db.record_audit,
            "supplier_toggle",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=str(sid),
        )
        refreshed = next(
            (x for x in ab.db.list_suppliers(active_only=False) if x["id"] == sid),
            None,
        )
        if refreshed:
            await ab._edit_supplier_menu(event, refreshed)
        return True

    supdel_match = re.match(r"^supdel:(\d+)$", data_str)
    if supdel_match:
        sid = int(supdel_match.group(1))
        s = ab.db.get_supplier_by_id(sid)
        if not s:
            await event.answer(ab.texts.SOURCE_NOT_FOUND, alert=True)
            return True
        handle = ab._esc_md(ab._pretty_source(s.get("channel_username"), s.get("display_name")))
        await ab._message_delete_send(
            event,
            ab.texts.SOURCE_DELETE_ASK.format(name=handle),
            buttons=[
                [Button.inline(ab.texts.BTN_DELETE_YES, data=f"del:yes:{sid}", style="danger")],
                [Button.inline(ab.texts.BTN_CANCEL_X, data=f"sup:{sid}")],
            ],
        )
        return True

    del_match = re.match(r"^del:yes:(\d+)$", data_str)
    if del_match:
        sid = int(del_match.group(1))
        s = ab.db.get_supplier_by_id(sid)
        if not s:
            await event.answer(ab.texts.SOURCE_NOT_FOUND, alert=True)
            return True
        await ab.db.run_async(ab.db.delete_supplier, sid)
        ab.notify_supplier_change()
        await ab.db.run_async(
            ab.db.record_audit,
            "supplier_deleted",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=str(sid),
        )
        suppliers = ab.db.list_suppliers(active_only=False)
        deleted_note = ab.texts.SOURCE_DELETED.format(
            name=ab._esc_md(ab._pretty_source(s.get('channel_username'), s.get('display_name')))
        )
        await ab._message_edit_in_place(
            event,
            f"{deleted_note}\n\n{ab._sources_menu_text(suppliers)}",
            buttons=ab._sources_buttons(suppliers),
            parse_mode=None,
        )
        return True
    return False
