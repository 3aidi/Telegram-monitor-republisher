"""Destination/forwarder menus, add flows, home/status text."""

import logging
import os
import re
from typing import List, Optional, Tuple

from telethon import Button

import admin_bot as ab

logger = logging.getLogger("admin_bot")

def _page_window(
    total: int, page: int, page_size: Optional[int] = None
) -> Tuple[int, int, int, bool, bool]:
    """Compute pagination indices for a zero-based ``page``.

    Returns ``(start, end, page_count, has_prev, has_next)``. Negative pages
    clamp to 0; pages past the final page clamp to the last valid page;
    ``total=0`` yields an empty first page so callers render the normal empty
    result instead of crashing. The returned ``start`` is always ``page * size``
    for the clamped page.
    """
    size = page_size or ab._PAGE_SIZE
    if total <= 0:
        return 0, 0, 1, False, False
    page_count = (total + size - 1) // size
    page = max(0, min(int(page), page_count - 1))
    start = page * size
    end = min(start + size, total)
    return start, end, page_count, page > 0, end < total


def _nav_row(
    kind: str, page: int, page_count: int, back_data: Optional[str] = None
) -> List[List[object]]:
    """Navigation row:
    - If page_count <= 1: return [] (no pagination buttons).
    - First page (page == 0): only [ Next ] if page_count > 1.
    - Middle pages (0 < page < page_count - 1): both [ Back ] and [ Next ].
    - Last page (page == page_count - 1 and page > 0): only [ Back ].
    """
    if page_count <= 1:
        if back_data:
            return [[Button.inline(ab.texts.BTN_BACK, data=back_data)]]
        return []
    row = []
    if page > 0:
        row.append(Button.inline(ab.texts.BTN_PREV, data=f"{kind}:page:{page - 1}"))
    if page + 1 < page_count:
        row.append(Button.inline(ab.texts.BTN_NEXT, data=f"{kind}:page:{page + 1}"))
    return [row] if row else []


def _page_footer(page: int, page_count: int) -> str:
    """'Page X of Y' for multi-page lists; '' for a single page."""
    if page_count <= 1:
        return ""
    return f"Page {page + 1} of {page_count}"


def _sources_menu_text(suppliers: List[dict], page: int = 0) -> str:
    if not suppliers:
        return ab.texts.SOURCES_EMPTY
    _, _, page_count, _, _ = _page_window(len(suppliers), page)
    footer = _page_footer(page, page_count)
    msg = ab.texts.SOURCES_MENU
    if footer:
        msg += f"\n\n{footer}"
    return msg



def _sources_buttons(suppliers: List[dict], page: int = 0) -> List[List[object]]:
    """Sources screen buttons: Next / Manage / Add / Home only.

    The table carries the info (name links to the channel); per-source
    actions live behind Manage so this screen stays short."""
    _, _, page_count, _, _ = _page_window(len(suppliers), page)
    buttons = []
    buttons.extend(_nav_row("sup", page, page_count))
    if suppliers:
        buttons.append([Button.inline("Manage Sources", data="supmanage", style="primary")])
    buttons.append([Button.inline(ab.texts.BTN_ADD_SOURCE, data="supadd")])
    buttons.extend(_home_button_row())
    return buttons


def _sources_manage_buttons(suppliers: List[dict], page: int = 0) -> List[List[object]]:
    """Manage list: one row per source -> existing sup:<id> detail
    (Pause / Delete permanently / Back)."""
    start, end, page_count, _, _ = _page_window(len(suppliers), page)
    buttons = []
    for s in suppliers[start:end]:
        label = ab._pretty_source(s.get("channel_username"), s.get("display_name"))
        if not s.get("active"):
            label += " (paused)"
        buttons.append([Button.inline(label, data=f"sup:{s['id']}")])
    buttons.extend(_nav_row("supmanage", page, page_count))
    buttons.append([
        Button.inline(ab.texts.BTN_BACK, data="menu:sources"),
        Button.inline(ab.texts.BTN_HOME, data="menu:home"),
    ])
    return buttons


def _destination_icon(d: dict) -> str:
    if not d.get("active"):
        return "🔴"
    # DEST-HEALTH: the active/not-active dot is not enough on its own. A group
    # the account was banned from still shows as "active" and still swallows a
    # doomed forward on every post, so surface delivery health next to it.
    if d.get("is_dead"):
        return "🔴"
    if d.get("is_flapping"):
        return "🟡"
    if d.get("is_throttled"):
        return "🟡"
    return "🟢"


def _destination_health_note(d: dict) -> str:
    """Short delivery-health suffix for a destination row, or '' if healthy."""
    if not d.get("active"):
        return " (disabled)"
    if d.get("is_dead"):
        return f" — not delivering ({d.get('failures', 0)}/{d.get('attempts', 0)} failed)"
    if d.get("is_flapping"):
        return f" — {d.get('fail_pct', 0):.0f}% failed"
    if d.get("is_throttled"):
        return f" — rate limited, {d.get('deferred', 0)} queued"
    return ""


def _destination_label(d: dict) -> str:
    title = (d.get("title") or "").strip()
    ref = str(d.get("chat_id") or "")
    if title:
        return title
    if ref.startswith("@"):
        return ref
    if ref.lstrip("-").isdigit():
        return f"chat {ref}"
    return ref or "?"


from core.runtime import destination_open_url


def _destination_open_button(chat_ref, label: str = ab.texts.BTN_OPEN_CHAT):
    """A Button.url that opens the destination chat, or None if it is private."""
    url = destination_open_url(chat_ref)
    return Button.url(label, url) if url else None


def _destination_id_line(chat_ref) -> str:
    """The detail screen's 'ID:' line.

    A public @username is rendered as a normal clickable link, so tapping it
    opens the chat in Telegram. A numeric chat id is an internal identifier with
    no public URL, so it stays plain text — no code span (which read as
    copyable code) and no link Telegram could not open. Missing refs render as ''
    so the caller can drop the line entirely.
    """
    ref = str(chat_ref or "").strip()
    if not ref:
        return ""
    url = destination_open_url(ref)
    return f"ID: [{ref}]({url})" if url else f"ID: {ref}"


def _destination_markup(text, link_ref=None) -> str:
    """Render a destination identifier for the admin: a t.me link when public.

    Used by the one-off add/confirm messages, where an identifier is shown inline
    instead of on the detail screen. `link_ref` is the stored peer reference
    ('@handle' or a numeric id) that decides whether a link is possible, so a
    public username is tappable while a numeric id or an unrecognised reference
    stays plain text rather than becoming a link that cannot resolve.
    """
    shown = str(text or "").strip()
    if not shown:
        return ""
    url = destination_open_url(link_ref if link_ref is not None else text)
    return f"[{shown}]({url})" if url else shown


def _main_channel_display(destinations: Optional[List[dict]] = None) -> str:
    """Main channel by name when known, else @handle, else raw ID."""
    chan = (ab.get_dest_channel() or "").strip()
    if not chan:
        return "(None)"
    if destinations is None:
        try:
            destinations = ab.db.list_destinations(active_only=False)
        except Exception:
            destinations = []
    for d in destinations or []:
        if str(d.get("chat_id") or "") == chan and (d.get("title") or "").strip():
            return f"{ab._esc_md(d['title'].strip())} (`{chan}`)"
    if chan.startswith("@"):
        return ab._esc_md(chan)
    return f"`{chan}`"


def _destinations_menu_text(destinations: List[dict], page: int = 0) -> str:
    if not destinations:
        return ab.texts.DESTS_EMPTY
    _, _, page_count, _, _ = _page_window(len(destinations), page, page_size=ab._DEST_PAGE_SIZE)
    footer = _page_footer(page, page_count)
    active_count = sum(1 for d in destinations if d.get("active"))
    msg = (
        f"**Destinations**\n"
        f"• Configured: **{len(destinations)}** ({active_count} active)\n"
        f"• Main Channel: {_main_channel_display(destinations)}\n"
    )
    if footer:
        msg += f"• {footer}\n"
    msg += "\nTap Manage Destinations to change settings:\n"
    return msg



def _destinations_buttons(destinations: List[dict], page: int = 0) -> List[List[object]]:
    """Destinations screen buttons: Next / Manage / Add / Home only."""
    _, _, page_count, _, _ = _page_window(
        len(destinations), page, page_size=ab._DEST_PAGE_SIZE
    )
    buttons = []
    buttons.extend(_nav_row("dest", page, page_count))
    if destinations:
        buttons.append([Button.inline("Manage Destinations", data="destmanage", style="primary")])
    buttons.append([Button.inline(ab.texts.BTN_ADD_DEST, data="destadd")])
    buttons.extend(_home_button_row())
    return buttons


def _destinations_manage_buttons(destinations: List[dict], page: int = 0) -> List[List[object]]:
    """Manage list: one row per destination -> existing dest:<id> detail."""
    start, end, page_count, _, _ = _page_window(
        len(destinations), page, page_size=ab._DEST_PAGE_SIZE
    )
    buttons = []
    for d in destinations[start:end]:
        label = f"{_destination_label(d)}{_destination_health_note(d)}"
        buttons.append([Button.inline(label, data=f"dest:{d['id']}")])
    buttons.extend(_nav_row("destmanage", page, page_count))
    buttons.append([
        Button.inline(ab.texts.BTN_BACK, data="menu:destinations"),
        Button.inline(ab.texts.BTN_HOME, data="menu:home"),
    ])
    return buttons


async def _edit_destination_menu(event, d: dict) -> None:
    """Render the destination detail menu (also used after an enable/disable tap)."""
    did = d["id"]
    icon = _destination_icon(d)
    label = _destination_label(d)
    toggle_label = ab.texts.BTN_PAUSE_TRAILING if d["active"] else ab.texts.BTN_RESUME_ITEM
    # DEST-HEALTH: show WHY a destination is not receiving, and the last error,
    # so a banned group is diagnosable without reading the journal.
    health_lines = ""
    attempts = int(d.get("attempts") or 0)
    if d.get("is_throttled"):
        # Rate limiting is the account's problem, not this group's. Say so, so
        # the admin does not disable a destination that will deliver fine.
        health_lines = ab.texts.DEST_HEALTH_THROTTLED.format(deferred=d.get('deferred', 0))
    elif attempts:
        if d.get("is_dead"):
            verdict = ab.texts.DEST_V_DEAD
        elif d.get("is_flapping"):
            verdict = ab.texts.DEST_V_FLAPPING.format(pct=d.get('fail_pct', 0))
        elif d.get("fail_pct", 0) >= 25:
            verdict = ab.texts.DEST_V_FAILING.format(pct=d.get('fail_pct', 0))
        else:
            verdict = ab.texts.DEST_V_OK
        health_lines = ab.texts.DEST_HEALTH_ATTEMPTS.format(
            verdict=verdict,
            successes=d.get('successes', 0),
            attempts=attempts,
        )
        if d.get("last_success_at"):
            health_lines += ab.texts.DEST_HEALTH_LAST_OK.format(when=d['last_success_at'][:16].replace('T', ' '))
    else:
        health_lines = ab.texts.DEST_HEALTH_NO_ATTEMPTS
    if d.get("last_error"):
        reason = str(d["last_error"]).split(" (caused by")[0][:120]
        health_lines += ab.texts.DEST_HEALTH_LAST_ERR.format(reason=reason)
    display_ref = (
        f"@{d['username']}" if d.get("username") else d.get("chat_id")
    )
    id_line = _destination_id_line(display_ref)
    open_chat = _destination_open_button(display_ref)
    inv_link = d.get("invite_link")
    is_numeric = str(d.get("chat_id") or "").lstrip("-").isdigit()
    rows = []
    toggle_btn = Button.inline(toggle_label, data=f"desttoggle:{did}")
    rows.append([open_chat, toggle_btn] if open_chat is not None else [toggle_btn])
    # Sync Accounts is ALWAYS available: public groups join by @username,
    # private ones by invite/main-assist. Hiding it for public destinations
    # hid it exactly where it works best.
    if inv_link:
        rows.append([
            Button.inline("🔗 Update Link", data=f"destlink:{did}"),
            Button.inline("🚀 Sync Accounts", data=f"destjoin:{did}"),
        ])
    elif is_numeric and not d.get("username"):
        rows.append([
            Button.inline("🔗 Set Invite Link", data=f"destlink:{did}"),
            Button.inline("🚀 Sync Accounts", data=f"destjoin:{did}"),
        ])
    else:
        rows.append([Button.inline("🚀 Sync Accounts", data=f"destjoin:{did}")])
    rows.append([Button.inline(ab.texts.BTN_DELETE_PERM, data=f"destdel:{did}", style="danger")])
    rows.append([Button.inline(ab.texts.BTN_BACK, data="menu:destinations")])
    header = ab.texts.DEST_HEADER.format(
        icon=icon,
        name=ab._esc_md(label),
        state=ab.texts.DEST_STATE_ON if d['active'] else ab.texts.DEST_STATE_OFF,
    )
    if id_line:
        header += f"\n{id_line}"
    if inv_link:
        header += f"\nInvite Link: `{inv_link}`"
    elif is_numeric and not d.get("username"):
        header += "\nInvite Link: None (private group)"
    await ab._message_delete_send(
        event,
        ab.texts.DEST_DETAIL_CARD.format(header=header, health=health_lines),
        buttons=rows,
    )


async def _resolve_destination_peer(target) -> Optional[object]:
    """Resolve a destination chat entity using forward_client_ref or user_client_ref."""
    clients = []
    for fc in ab.forward_clients_ref:
        if fc and hasattr(fc, "is_connected") and fc.is_connected() and fc not in clients:
            clients.append(fc)
    if ab.forward_client_ref and ab.forward_client_ref.is_connected() and ab.forward_client_ref not in clients:
        clients.append(ab.forward_client_ref)
    if ab.user_client_ref and ab.user_client_ref.is_connected() and ab.user_client_ref not in clients:
        clients.append(ab.user_client_ref)

    for cl in clients:
        try:
            return await cl.get_entity(target)
        except Exception:
            try:
                import services.forwarders_manager as fwd_mgr

                await fwd_mgr.all_dialogs(cl)
                return await cl.get_entity(target)
            except Exception:
                pass
    return None


def _forwarder_status(acct: dict, idx: int, connected_sessions) -> str:
    """One account's status label, shared by the list and the remove picker.

    Identity is the session name only — the old positional fallback labelled
    accounts Ready/Offline by list position when the first account was
    offline. Persisted health wins over mere connectivity."""
    if not acct.get("active"):
        return "🟡 Paused"
    status = (acct.get("status") or "").lower()
    if status in ("unauthorized", "dead"):
        return "🔴 Unauthorized" if status == "unauthorized" else "🔴 Dead"
    if status == "rejected_main":
        return "🔴 Main account (rejected)"
    if status == "duplicate":
        return "🟡 Duplicate"
    cooldown = acct.get("cooldown_until")
    if cooldown:
        try:
            from datetime import datetime, timezone

            until = datetime.fromisoformat(str(cooldown))
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            if until > datetime.now(timezone.utc):
                return "🟡 Restricted (cooling down)"
        except (TypeError, ValueError):
            pass
    if status == "restricted":
        return "🟡 Restricted"
    return "🟢 Ready" if acct.get("session_name") in connected_sessions else "🔴 Offline"


def _connected_session_names() -> set:
    names = set()
    for cl in ab.forward_clients_ref:
        try:
            if not (hasattr(cl, "is_connected") and cl.is_connected()):
                continue
            if hasattr(cl, "session") and hasattr(cl.session, "filename"):
                fn = os.path.splitext(os.path.basename(str(cl.session.filename or "")))[0]
                if fn:
                    names.add(fn)
            elif getattr(cl, "session_name", None):
                names.add(cl.session_name)
        except Exception:
            pass
    return names


def _forwarder_display(acct: dict) -> str:
    display = acct.get("display_name") or acct.get("phone") or acct.get("session_name") or "?"
    username_part = f" (@{acct['username']})" if acct.get("username") else ""
    return f"{display}{username_part}"


async def _forwarders_menu_payload() -> Tuple[str, List[List[object]]]:
    """Forwarder accounts pool dashboard (HTML; send with parse_mode='html').

    Variant A: the button set is fixed no matter how many accounts exist —
    Add (blue) + Auto-Join, one Remove Account entry, Home. Removal itself
    goes through the picker (_forwarders_remove_picker_payload) into the
    existing fwddel: confirmation."""
    accounts = await ab.db.run_async(ab.db.list_forward_accounts)
    active_count = sum(1 for a in accounts if a.get("active"))

    header = (
        f"👥 <b>Forwarders</b> · {active_count} active\n"
        "Cascading failover: 1st forwards, 2nd takes over if restricted.\n\n"
    )
    if not accounts:
        body = (
            "<blockquote><i>No dedicated forwarder accounts added yet.\n"
            "The main listener account is used as fallback.</i></blockquote>"
        )
    else:
        connected = _connected_session_names()
        lines = []
        for idx, acct in enumerate(accounts, start=1):
            lines.append(
                f"<b>{idx}.</b> {ab._esc_html(_forwarder_display(acct))}\n"
                f"    └ {_forwarder_status(acct, idx, connected)}"
            )
        body = "<blockquote>" + "\n".join(lines) + "</blockquote>"

    buttons: List[List[object]] = [
        [
            Button.inline("Add Forwarder", data="fwdadd:start", style="primary"),
            Button.inline("🚀 Auto-Join Groups", data="fwdjoin:confirm"),
        ]
    ]
    if accounts:
        buttons.append([Button.inline("🗑 Remove Account", data="fwdremove")])
    buttons.extend(_home_button_row())
    return header + body, buttons


async def _forwarders_remove_picker_payload(page: int = 0) -> Tuple[str, List[List[object]]]:
    """Variant A picker: one named row per account -> existing fwddel: confirm.

    Paginates past 6 accounts so the picker never grows unbounded either."""
    accounts = await ab.db.run_async(ab.db.list_forward_accounts)
    if not accounts:
        return await _forwarders_menu_payload()
    start, end, page_count, _, _ = _page_window(len(accounts), page)
    connected = _connected_session_names()
    buttons: List[List[object]] = []
    for idx in range(start, end):
        acct = accounts[idx]
        dot = _forwarder_status(acct, idx + 1, connected).split(" ", 1)[0]
        label = f"{dot} {idx + 1} · {_forwarder_display(acct)}"[:48]
        buttons.append([Button.inline(label, data=f"fwddel:{acct['id']}")])
    buttons.extend(_nav_row("fwdremove", page, page_count))
    buttons.append([Button.inline(ab.texts.BTN_BACK, data="forwarders:view")])
    footer = _page_footer(page, page_count)
    text = "🗑 <b>Remove Account</b>\nTap the account to remove:"
    if footer:
        text += f"\n\n{footer}"
    return text, buttons


async def _join_new_destination(dest: dict) -> str:
    """Join every connected forwarder into a just-added destination and
    return the honest per-account report for the success message."""
    import services.forwarders_manager as fwd_mgr

    outcomes = await fwd_mgr.join_destination_for_all_accounts(
        dest, list(ab.forward_clients_ref), user_client=ab.user_client_ref
    )
    return fwd_mgr.format_join_report(outcomes)


async def _run_add_destination_flow(event, text: str, fwd=None) -> None:
    """Resolve-first, then-persist add flow used by /adddestination and the wizard.

    A destination is a chat the bot-forwards posts TO, so resolution matters
    less than for sources (delivery just needs a peer): numeric ids and '@'
    usernames are stored as-is; an unresolvable username is confirmed explicitly
    before being saved (destaddunresolved) instead of guessing silently.
    """
    if fwd is not None:
        raw_chat_id = ab._channel_id_from_fwd(fwd)
        if raw_chat_id is None:
            await event.reply(
                ab.texts.DEST_BAD_FORWARD,
                buttons=ab._home_keyboard(),
            )
            return
        chat_ref = ab.db.normalize_peer_id(raw_chat_id)
        entity = await _resolve_destination_peer(chat_ref)
        if _peer_refs(chat_ref, entity) & _peer_refs(ab.get_dest_channel()):
            await event.reply(
                "⚠️ That chat is the main channel — it cannot also be a "
                "destination.",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        display = ab._entity_display(entity, fallback=f"chat {chat_ref}")
        entity_username = (
            (getattr(entity, "username", None) or "").strip().lstrip("@") or None
        )
        store_ref = f"@{entity_username.lower()}" if entity_username else chat_ref
        try:
            did = await ab.db.run_async(
                ab.db.add_destination, store_ref, display, True,
                peer_id=chat_ref, username=entity_username,
            )
        except ValueError as exc:
            await event.reply(
                ab.texts.DEST_ADD_ERROR.format(error=exc),
                buttons=ab._home_keyboard(),
            )
            return
        await ab.db.run_async(
            ab.db.record_audit,
            "destination_added",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=f"forwarded post -> {display} (id {chat_ref})",
        )
        report = await _join_new_destination(
            {"id": did, "chat_id": store_ref, "title": display,
             "peer_id": chat_ref}
        )
        await event.reply(
            ab.texts.DEST_ADD_BY_FWD.format(
                display=_destination_markup(display),
                id=_destination_markup(chat_ref),
            ) + f"\n\n{report}",
            buttons=ab._home_keyboard(),
            parse_mode="markdown",
        )
        return

    username, numeric = ab._supplier_ref_from_text(text)
    raw_text = (text or "").strip()
    if not username and not raw_text.startswith("http"):
        await event.reply(
            ab.texts.DEST_BAD_REF,
            buttons=ab._home_keyboard(),
        )
        return

    from services.forwarders_manager import parse_invite_hash
    inv_hash = parse_invite_hash(raw_text)
    if inv_hash:
        # The peer id is learned from a FORWARDER joining (or already being
        # a member) — the main account only CHECKS the invite, it never
        # joins a destination group to resolve it.
        import services.forwarders_manager as fwd_mgr
        from telethon.tl.functions.messages import CheckChatInviteRequest
        from telethon.tl.types import ChatInvite, ChatInviteAlready

        resolved_title = None
        resolved_peer = None
        resolved_username = None
        connected_fwd = [
            fc for fc in ab.forward_clients_ref
            if fc and hasattr(fc, "is_connected") and fc.is_connected()
        ]
        checkers = connected_fwd + (
            [ab.user_client_ref]
            if ab.user_client_ref and ab.user_client_ref.is_connected() else []
        )
        for cl in checkers:
            try:
                res = await cl(CheckChatInviteRequest(inv_hash))
            except Exception as exc:
                kind, _seconds = fwd_mgr.classify_join_error(exc)
                if kind == "invite_dead":
                    await event.reply(
                        "🔴 **Invite link is dead** (expired/invalid) — "
                        "destination not added. Send a fresh invite link.",
                        buttons=ab._home_keyboard(), parse_mode="markdown",
                    )
                    return
                continue
            if isinstance(res, ChatInviteAlready):
                resolved_peer = ab.db.normalize_channel_id(res.chat)
                resolved_title = getattr(res.chat, "title", "Private Group")
                resolved_username = getattr(res.chat, "username", None)
                break
            if isinstance(res, ChatInvite):
                resolved_title = getattr(res, "title", "Private Group")

        if resolved_peer is None:
            if not connected_fwd:
                await event.reply(
                    "⚠️ **Cannot add by invite right now:** no forwarder "
                    "account is connected to join and verify this group "
                    "(the main account will not join destination groups). "
                    "Bring a forwarder online, or add the numeric group ID.",
                    buttons=ab._home_keyboard(), parse_mode="markdown",
                )
                return
            join_notes = []
            for fc in connected_fwd:
                outcome = await fwd_mgr.join_via_invite_link(fc, raw_text)
                if outcome["status"] == "pending":
                    await event.reply(
                        f"🟡 **Join request pending** for "
                        f"{resolved_title or 'this group'} — "
                        f"{outcome['account_label']} is awaiting admin "
                        "approval, so the destination was **not added yet**. "
                        "Add it again after approval.",
                        buttons=ab._home_keyboard(), parse_mode="markdown",
                    )
                    return
                if outcome["peer_id"]:
                    resolved_peer = outcome["peer_id"]
                    resolved_title = outcome["title"] or resolved_title
                    break
                join_notes.append(
                    f"• {outcome['account_label']}: {outcome['reason'] or outcome['status']}"
                )
            if resolved_peer is None:
                await event.reply(
                    "🔴 **Could not join via this invite** — destination "
                    "not added.\n" + "\n".join(join_notes),
                    buttons=ab._home_keyboard(), parse_mode="markdown",
                )
                return

        try:
            did = await ab.db.run_async(
                ab.db.add_destination, resolved_peer, resolved_title, True,
                raw_text, peer_id=resolved_peer, username=resolved_username,
            )
        except ValueError as exc:
            await event.reply(
                ab.texts.DEST_ADD_ERROR.format(error=exc),
                buttons=ab._home_keyboard(),
            )
            return
        # Invite is bound to the peer it was verified to open (F29).
        await ab.db.run_async(
            ab.db.set_destination_invite_link,
            did, raw_text, bound_peer_id=resolved_peer, verified=True,
        )
        await ab.db.run_async(
            ab.db.record_audit,
            "destination_added",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=f"invite -> {resolved_title} ({resolved_peer})",
        )
        report = await _join_new_destination(
            {"id": did, "chat_id": str(resolved_peer),
             "title": resolved_title, "invite_link": raw_text,
             "peer_id": resolved_peer}
        )
        await event.reply(
            f"✅ **Destination Added:** {resolved_title}\n"
            f"ID: `{resolved_peer}`\n\n{report}",
            buttons=ab._home_keyboard(),
            parse_mode="markdown",
        )
        return

    if numeric is not None and numeric > 0:
        # Bare positive id is ambiguous: basic group (-<id>) or channel
        # (-100<id>). Resolve the basic form first so a basic group is
        # never stored as a bogus -100 channel (F29).
        entity = await _resolve_destination_peer(-numeric)
        if entity is not None and type(entity).__name__ != "Chat":
            entity = None
        if entity is None:
            entity = await _resolve_destination_peer(
                ab.db.normalize_peer_id(numeric, "channel")
            )
        reference = numeric
    else:
        reference = int(numeric) if numeric is not None else (username or raw_text)
        entity = await _resolve_destination_peer(reference)

    if entity is not None:
        entity_id = ab.db.normalize_channel_id(entity)
        entity_username = (
            (getattr(entity, "username", None) or "").strip().lstrip("@") or None
        )
        display = ab._entity_display(entity, fallback=username or raw_text)
        store_ref = (
            f"@{entity_username.lower()}"
            if entity_username
            else (str(entity_id) if entity_id else username or raw_text)
        )
        if _peer_refs(store_ref, entity) & _peer_refs(ab.get_dest_channel()):
            await event.reply(
                "⚠️ That chat is the main channel — it cannot also be a "
                "destination.",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        is_invite = bool(re.search(r"(?:t\.me/\+|joinchat/)([\w-]+)", raw_text))
        inv_to_store = raw_text if is_invite else None
        try:
            did = await ab.db.run_async(
                ab.db.add_destination, store_ref, display, True, inv_to_store,
                peer_id=entity_id, username=entity_username,
            )
        except ValueError as exc:
            await event.reply(
                ab.texts.DEST_ADD_ERROR.format(error=exc),
                buttons=ab._home_keyboard(),
            )
            return
        await ab.db.run_async(
            ab.db.record_audit,
            "destination_added",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=f"{text} -> {display}",
        )
        report = await _join_new_destination(
            {"id": did, "chat_id": store_ref, "title": display,
             "invite_link": inv_to_store, "peer_id": entity_id}
        )
        await event.reply(
            ab.texts.DEST_ADDED.format(
                display=_destination_markup(store_ref if entity_username else display, store_ref)
            ) + f"\n\n{report}",
            buttons=ab._home_keyboard(),
            parse_mode="markdown",
        )
        return

    if numeric is not None:
        if _peer_refs(numeric) & _peer_refs(ab.get_dest_channel()):
            await event.reply(
                "⚠️ That chat is the main channel — it cannot also be a "
                "destination.",
                buttons=ab._home_keyboard(), parse_mode="markdown",
            )
            return
        # Negative = already marked (basic group stays -<id>, F29).
        marked_id = ab.db.normalize_peer_id(numeric)
        display = f"chat {marked_id}"
        try:
            did = await ab.db.run_async(
                ab.db.add_destination, marked_id, display, True,
                peer_id=marked_id,
            )
        except ValueError as exc:
            await event.reply(
                ab.texts.DEST_ADD_ERROR.format(error=exc),
                buttons=ab._home_keyboard(),
            )
            return
        await ab.db.run_async(
            ab.db.record_audit,
            "destination_added",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=f"{marked_id} (numeric) -> {display}",
        )
        report = await _join_new_destination(
            {"id": did, "chat_id": str(marked_id), "title": display,
             "peer_id": marked_id}
        )
        await event.reply(
            ab.texts.DEST_ADDED.format(
                display=_destination_markup(display) + f" (ID {_destination_markup(marked_id)})"
            ) + f"\n\n{report}",
            buttons=ab._home_keyboard(),
            parse_mode="markdown",
        )
        return

    ab._wizard_state[ab.ADMIN_USER_ID] = {"step": "adddest_confirm_unresolved", "raw": text}
    await event.reply(
        ab.texts.DEST_UNVERIFIED_PROMPT.format(name=_destination_markup(text)),
        buttons=[
            [Button.inline(ab.texts.BTN_ADD_ANYWAY, data="destaddunresolved", style="success")],
            [Button.inline(ab.texts.BTN_CANCEL_X, data="wiz:cancel")],
        ],
    )


def _peer_refs(ref, entity=None) -> set:
    """All textual forms of one peer, for main-vs-destination comparison."""
    refs = set()
    if ref is not None and str(ref).strip():
        refs.add(str(ref).strip().lower())
        marked = ab.db.normalize_peer_id(str(ref).strip())
        if marked is not None:
            refs.add(str(marked))
    if entity is not None:
        username = (getattr(entity, "username", None) or "").strip().lstrip("@")
        if username:
            refs.add(f"@{username.lower()}")
        marked = ab.db.normalize_peer_id(entity)
        if marked is not None:
            refs.add(str(marked))
    return refs


def _publisher_can_post(entity, permissions=None) -> bool:
    """Can the publishing account post to this entity?

    Creator / admin-with-post-rights can post anywhere; a broadcast
    channel rejects everyone else; groups accept members unless sending
    is banned by default or for this participant.
    """
    if entity is None:
        return False
    if getattr(entity, "left", False) or getattr(entity, "deactivated", False):
        return False
    if getattr(entity, "creator", False):
        return True
    admin_rights = getattr(entity, "admin_rights", None)
    if admin_rights is not None:
        if getattr(entity, "broadcast", False):
            return bool(getattr(admin_rights, "post_messages", False))
        return True
    if permissions is not None:
        if getattr(permissions, "is_creator", False):
            return True
        if getattr(permissions, "is_admin", False):
            post = getattr(permissions, "post_messages", None)
            return True if post is None else bool(post)
        if getattr(permissions, "send_messages", None) is False:
            return False
    if getattr(entity, "broadcast", False):
        return False
    banned = getattr(entity, "default_banned_rights", None)
    if banned is not None and getattr(banned, "send_messages", False):
        return False
    return True


async def _precheck_main_channel(target_ref, entity=None):
    """Validate a main-channel change BEFORE persisting it (F18/F29).

    Returns ``(ok, error_text, warnings, publisher_entity)``:
    * main must not also be a destination (every post would forward a
      second copy into the main channel itself);
    * the PUBLISHING account (not the bot) must resolve the chat and be
      able to post there — a channel only the bot admins is a dead main;
    * changing away from a channel with old posts warns how many stay
      behind (Sold/Edit/View for them still target the old channel).
    """
    refs = _peer_refs(target_ref, entity)
    try:
        destinations = ab.db.list_destinations(active_only=False)
    except Exception:
        destinations = []
    for dest in destinations or []:
        if str(dest.get("chat_id") or "").strip().lower() in refs:
            return (
                False,
                "⚠️ **Not changed:** that chat is already a destination. "
                "The main channel cannot also be a destination — every "
                "post would be forwarded back into itself. Remove it "
                "from Destinations first.",
                [],
                None,
            )
    publisher = ab.user_client_ref
    if not publisher or not (
        hasattr(publisher, "is_connected") and publisher.is_connected()
    ):
        return (
            False,
            "⚠️ **Not changed:** the publishing account is offline, so "
            "posting access to the new main channel cannot be verified. "
            "Reconnect it and try again.",
            [],
            None,
        )
    publisher_entity = None
    for candidate in (entity, ab.db.to_peer_reference(target_ref)):
        if candidate is None:
            continue
        try:
            publisher_entity = await publisher.get_entity(candidate)
            break
        except Exception:
            continue
    if publisher_entity is None:
        return (
            False,
            "⚠️ **Not changed:** the publishing account cannot access "
            f"`{target_ref}`. Add that account to the channel (as admin "
            "with Post Messages) first, then set it as main.",
            [],
            None,
        )
    # The resolved entity may reveal the destination clash (username vs id).
    refs |= _peer_refs(None, publisher_entity)
    for dest in destinations or []:
        if str(dest.get("chat_id") or "").strip().lower() in refs:
            return (
                False,
                "⚠️ **Not changed:** that chat is already a destination. "
                "The main channel cannot also be a destination.",
                [],
                None,
            )
    permissions = None
    if hasattr(publisher, "get_permissions"):
        try:
            permissions = await publisher.get_permissions(
                publisher_entity, "me"
            )
        except Exception:
            permissions = None
    if not _publisher_can_post(publisher_entity, permissions):
        return (
            False,
            "⚠️ **Not changed:** the publishing account cannot post in "
            f"`{target_ref}` (not admin / no Post Messages permission). "
            "Grant it admin with Post Messages first.",
            [],
            None,
        )
    warnings = []
    current = (ab.get_dest_channel() or "").strip()
    if current and current.lower() not in refs:
        try:
            old_posts = ab.db.count_published_posts()
        except Exception:
            old_posts = 0
        if old_posts:
            warnings.append(
                f"⚠️ {old_posts} old post(s) stay in the previous main "
                f"channel (`{current}`); Sold/Edit/View for those posts "
                f"still belong to that channel, not the new one."
            )
    return True, "", warnings, publisher_entity


async def _run_set_main_channel_flow(event, text: Optional[str] = None, fwd=None) -> None:
    """Validate, resolve, and persist the new main destination channel."""
    if fwd is not None:
        raw_chat_id = ab._channel_id_from_fwd(fwd)
        if raw_chat_id is None:
            await event.reply(
                ab.texts.MAIN_CHANNEL_BAD_REF,
                buttons=ab._home_keyboard(),
                parse_mode="markdown",
            )
            return
        chat_ref = str(ab.db.normalize_peer_id(raw_chat_id))
        entity = await _resolve_destination_peer(ab.db.to_peer_reference(chat_ref))
        ok, error, warnings, publisher_entity = await _precheck_main_channel(
            chat_ref, entity
        )
        if not ok:
            await event.reply(
                error, buttons=ab._home_keyboard(), parse_mode="markdown"
            )
            return
        entity = publisher_entity or entity
        display = ab._entity_display(entity, fallback=f"channel {chat_ref}")
        old_channel = ab.get_dest_channel()
        if await ab.db.run_async(
            ab.db.find_destination, chat_ref, peer_id=chat_ref,
            username=getattr(entity, "username", None),
        ) is not None:
            await event.reply(
                "⚠️ That chat is already a destination — delete it from "
                "Destinations before making it the main channel.",
                buttons=ab._home_keyboard(),
                parse_mode="markdown",
            )
            return
        ab.set_dest_channel(chat_ref)
        await ab.db.run_async(
            ab.db.record_audit,
            "main_channel_changed",
            None,
            actor_id=ab.ADMIN_USER_ID,
            detail=f"{old_channel} -> {chat_ref} ({display})",
        )
        reply_text = ab.texts.MAIN_CHANNEL_UPDATED.format(
            display=f"{display} (`{chat_ref}`)",
            previous=old_channel or "None",
        )
        if warnings:
            reply_text += "\n\n" + "\n".join(warnings)
        await event.reply(
            reply_text,
            buttons=ab._home_keyboard(),
            parse_mode="markdown",
        )
        return

    raw_text = (text or "").strip()
    username, numeric = ab._supplier_ref_from_text(raw_text)
    if not username and numeric is None and not (raw_text.startswith("-100") and raw_text[1:].isdigit()):
        await event.reply(
            ab.texts.MAIN_CHANNEL_BAD_REF,
            buttons=ab._home_keyboard(),
            parse_mode="markdown",
        )
        return

    if numeric is not None:
        # Negative ids are already marked: a basic group (-<id>) must not
        # be re-marked into a -100 channel (F29).
        target_ref = str(ab.db.normalize_peer_id(numeric))
    elif raw_text.startswith("-100") and raw_text[1:].isdigit():
        target_ref = raw_text
    elif username:
        target_ref = f"@{username.lstrip('@')}"
    else:
        target_ref = raw_text

    entity = await _resolve_destination_peer(ab.db.to_peer_reference(target_ref))
    ok, error, warnings, publisher_entity = await _precheck_main_channel(
        target_ref, entity
    )
    if not ok:
        await event.reply(
            error, buttons=ab._home_keyboard(), parse_mode="markdown"
        )
        return
    entity = publisher_entity or entity
    old_channel = ab.get_dest_channel()
    entity_peer = ab.db.normalize_channel_id(entity) if entity is not None else None
    if await ab.db.run_async(
        ab.db.find_destination, target_ref, peer_id=entity_peer,
        username=getattr(entity, "username", None) if entity is not None else None,
    ) is not None:
        await event.reply(
            "⚠️ That chat is already a destination — delete it from "
            "Destinations before making it the main channel.",
            buttons=ab._home_keyboard(),
            parse_mode="markdown",
        )
        return
    try:
        ab.set_dest_channel(target_ref)
    except ValueError as exc:
        await event.reply(
            f"⚠️ {exc}", buttons=ab._home_keyboard(), parse_mode="markdown"
        )
        return
    await ab.db.run_async(
        ab.db.record_audit,
        "main_channel_changed",
        None,
        actor_id=ab.ADMIN_USER_ID,
        detail=f"{old_channel} -> {target_ref}",
    )

    display = ab._entity_display(entity, fallback=target_ref)
    reply_text = ab.texts.MAIN_CHANNEL_UPDATED.format(
        display=f"{display} (`{target_ref}`)",
        previous=old_channel or "None",
    )
    if warnings:
        reply_text += "\n\n" + "\n".join(warnings)
    await event.reply(
        reply_text,
        buttons=ab._home_keyboard(),
        parse_mode="markdown",
    )


def _home_button_row() -> List[List[object]]:
    """Inline "back to Home" row used by every section rendered from the Home menu."""
    return [[Button.inline(ab.texts.BTN_HOME, data="menu:home")]]


def _home_text() -> str:
    """Home greeting + status line + KPI quote panel (HTML; parse_mode='html')."""
    paused = ab.db.is_paused()
    status = "🟡 Bot is paused" if paused else "🟢 Bot is running"
    if ab.db.is_buyer_asleep():
        status += " · 💤 Away"
    text = f"👋 <b>Hi Mahmoud</b>\n{status}"
    try:
        stats = ab.db.get_today_stats()
        text += (
            "\n\n<blockquote><b>Today</b>\n"
            f"🟢 Published <b>{stats.get('published', 0)}</b>\n"
            f"🟡 Pending <b>{stats.get('pending', 0)}</b>\n"
            f"🔴 Skipped <b>{stats.get('total_skipped', 0)}</b></blockquote>"
        )
    except Exception:
        pass
    return text



def _home_rich() -> str:
    """Home as a rich table: greeting, bot state, Today counts."""
    from services.rich_messages import paragraph, screen, table

    paused = ab.db.is_paused()
    status = "🟡 Bot is paused" if paused else "🟢 Bot is running"
    if ab.db.is_buyer_asleep():
        status += " · Away"
    blocks = [paragraph(status)]
    try:
        stats = ab.db.get_today_stats()
        blocks.append(table(
            ["Today", "Count"],
            [
                ["🟢 Published", stats.get("published", 0)],
                ["🟡 Pending", stats.get("pending", 0)],
                ["🔴 Skipped", stats.get("total_skipped", 0)],
            ],
        ))
    except Exception:
        pass
    return screen("Hi Mahmoud", *blocks)


def _home_inline_keyboard() -> List[List[object]]:
    """Inline Home navigation, emoji-free. Pending full-width on top,
    blue while the queue is non-empty; pairs by job; Settings last."""
    pause_label = ab.texts.BTN_RESUME if ab.db.is_paused() else ab.texts.BTN_PAUSE
    sleep_label = ab.texts.BTN_AWAKE if ab.db.is_buyer_asleep() else ab.texts.BTN_ASLEEP
    try:
        pend = ab.db.count_pending_listings()
    except Exception:
        pend = 0
    pending_label = f"Pending ({pend})" if pend else "Pending"
    return [
        [Button.inline(pending_label, data="home:pending",
                       style="primary" if pend else None)],
        [Button.inline("Published", data="home:published"),
         Button.inline("Skipped", data="home:skipped")],
        [Button.inline("Sources", data="menu:sources"),
         Button.inline("Destinations", data="menu:destinations")],
        [Button.inline("Status", data="menu:status"),
         Button.inline("Forwarders", data="forwarders:view")],
        [Button.inline(pause_label, data="home:toggle"),
         Button.inline(sleep_label, data="home:sleep")],
        [Button.inline("Settings", data="menu:settings")],
    ]


def _settings_payload() -> Tuple[str, List[List[object]]]:
    text = (
        "**Settings**\n\n"
        f"• Main Channel: {_main_channel_display()}\n"
        "• Headers: custom-emoji pool for post headers"
    )
    buttons = [
        [Button.inline(ab.texts.BTN_MAIN_CHANNEL, data="mainchan:view", style="primary")],
        [Button.inline("Headers", data="menu:headers")],
        [Button.inline(ab.texts.BTN_HOME, data="menu:home")],
    ]
    return text, buttons


def _status_buttons() -> List[List[object]]:
    return [
        [Button.inline("Destination Health", data="desthealth:view", style="primary")],
        [Button.inline(ab.texts.BTN_HOME, data="menu:home")],
    ]


def _help_text() -> str:
    return ab.texts.HELP.format(destinations=ab.DESTINATIONS_BTN)


def _ai_status_text() -> str:
    """AI provider served/failed counters for Status; '' if unavailable."""
    try:
        import services.ai_rephraser as ai_rephraser

        stats = ai_rephraser.provider_stats()
    except Exception:
        return ""

    def _pair(name):
        counts = list(stats.get(name) or [0, 0])[:2]
        return (counts + [0, 0])[:2]

    groq, gemini, openrouter = _pair("groq"), _pair("gemini"), _pair("openrouter")
    return ab.texts.STATUS_AI.format(
        groq_served=groq[0], groq_failed=groq[1],
        gemini_served=gemini[0], gemini_failed=gemini[1],
        openrouter_served=openrouter[0], openrouter_failed=openrouter[1],
    )


def _status_report_text() -> str:
    stats = ab.db.get_today_stats()

    supplier_lines = []
    zero_sources = 0
    for s in stats["supplier_breakdown"]:
        if not (s['processed'] or s['published'] or s['skipped']):
            zero_sources += 1
            continue
        handle = ab._esc_html(ab._pretty_source(s.get("channel_username"), s.get("supplier_display_name")))
        supplier_lines.append(
            ab.texts.STATUS_SUPPLIER_LINE.format(
                name=handle,
                processed=s['processed'],
                published=s['published'],
                skipped=s['skipped'],
            )
        )
    if zero_sources:
        supplier_lines.append(f"• ({zero_sources} source(s) with no activity today)")
    if not supplier_lines:
        supplier_lines = [ab.texts.STATUS_NONE]
    supplier_text = "\n".join(supplier_lines)

    reason_lines = [ab.texts.STATUS_REASON_LINE.format(reason=str(r).replace("_", " "), count=c) for r, c in stats["skip_reasons"].items()]
    if not reason_lines:
        reason_lines = [ab.texts.STATUS_NONE]
    reason_text = "\n".join(reason_lines)

    curr_dest = ab.get_dest_channel()
    main_channel_info = f"• Main Channel: {ab._esc_html(curr_dest)}\n" if curr_dest else ""

    msg = (
        ab.texts.STATUS_HEADER
        + main_channel_info
        + ab.texts.STATUS_TOTALS.format(
            active=stats['active_suppliers'],
            processed=stats['total_processed'],
            published=stats['published'],
            pending=stats['pending'],
            skipped=stats['total_skipped'],
        )
        + ab.texts.STATUS_BY_SUPPLIER.format(suppliers=supplier_text)
        + ab.texts.STATUS_BY_REASON.format(reasons=reason_text)
    )
    if ab.db.is_paused():
        msg = ab.texts.STATUS_PAUSED_BANNER + msg
    if ab.db.get_setting("user_client_premium") == "0":
        msg = "⚠️ <i>User Client is not Telegram Premium</i> — custom-emoji headers and flags may not render.\n\n" + msg
    return msg


# ---- Rich Message table variants (Bot API 10.1; text fallback kept) ----

def _sources_rich(suppliers: List[dict], page: int = 0) -> str:
    from services.rich_messages import clip, link, paragraph, screen, table

    start, end, page_count, _, _ = _page_window(len(suppliers), page)
    seen = {}
    try:
        for row in ab.db.get_today_stats().get("supplier_breakdown", []):
            seen[row.get("id")] = row.get("processed", 0)
    except Exception:
        pass
    rows = []
    for s in suppliers[start:end]:
        name = ab._pretty_source(s.get("channel_username"), s.get("display_name"))
        if not s.get("active"):
            name += " (paused)"
        elif not s.get("channel_id"):
            name += " (unresolved)"
        ref = str(s.get("channel_username") or "")
        if ref and not ref.startswith("@") and not ref.lstrip("-").isdigit():
            ref = f"@{ref}"
        url = destination_open_url(ref)
        rows.append([link(clip(name, 22), url), seen.get(s.get("id"), 0)])
    return screen(
        "Sources",
        paragraph(f"{len(suppliers)} total"),
        table(["Source", "Seen today"], rows) if rows else paragraph("No sources yet."),
        paragraph(_page_footer(page, page_count)),
    )



def _destinations_rich(destinations: List[dict], page: int = 0) -> str:
    from services.rich_messages import clip, link, paragraph, screen, table

    start, end, page_count, _, _ = _page_window(
        len(destinations), page, page_size=ab._DEST_PAGE_SIZE
    )
    rows = []
    for d in destinations[start:end]:
        name = _destination_label(d)
        if not d.get("active"):
            name += " (paused)"
        elif d.get("is_dead"):
            name += " (dead)"
        health = _destination_health_note(d).strip(" —") or "Healthy"
        rows.append([
            link(clip(name, 22), destination_open_url(d.get("chat_id"))),
            clip(health, 16),
        ])
    active_count = sum(1 for d in destinations if d.get("active"))
    return screen(
        "Destinations",
        paragraph(
            f"{len(destinations)} total ({active_count} active) · "
            f"Main Channel: {ab.get_dest_channel() or '(None)'}"
        ),
        table(["Destination", "Health"], rows)
        if rows else paragraph("No destinations yet."),
        paragraph(_page_footer(page, page_count)),
    )


async def _forwarders_rich() -> str:
    from services.rich_messages import clip, paragraph, screen, table

    accounts = await ab.db.run_async(ab.db.list_forward_accounts)
    connected = _connected_session_names()
    rows = [
        [idx, clip(_forwarder_display(acct), 18), _forwarder_status(acct, idx, connected)]
        for idx, acct in enumerate(accounts, start=1)
    ]
    return screen(
        "👥 Forwarders",
        paragraph("Cascading failover: 1st forwards, 2nd takes over if restricted."),
        table(["#", "Account", "Status"], rows)
        if rows
        else paragraph("No dedicated forwarder accounts yet. Main account is fallback."),
    )



def _status_rich() -> str:
    from services.rich_messages import clip, details, paragraph, screen, table

    stats = ab.db.get_today_stats()
    totals = table(
        ["Today", "Count"],
        [
            ["🟢 Published", stats["published"]],
            ["🟡 Pending", stats["pending"]],
            ["🔴 Skipped", stats["total_skipped"]],
            ["Processed", stats["total_processed"]],
            ["Active sources", stats["active_suppliers"]],
        ],
    )
    blocks = [totals]
    supplier_rows = [
        [
            clip(ab._pretty_source(s.get("channel_username"), s.get("supplier_display_name")), 14),
            s["processed"], s["published"], s["skipped"],
        ]
        for s in stats["supplier_breakdown"]
        if s["processed"] or s["published"] or s["skipped"]
    ]
    if supplier_rows:
        blocks.append(details(
            "By Source", table(["Source", "Seen", "Pub", "Skip"], supplier_rows)
        ))
    reason_rows = [
        [str(r).replace("_", " "), c] for r, c in stats["skip_reasons"].items()
    ]
    if reason_rows:
        blocks.append(details("Skip Breakdown", table(["Reason", "Count"], reason_rows)))
    try:
        dest_rows = []
        for d in ab.db.get_destination_health():
            health = _destination_health_note(d).strip(" —") or "Healthy"
            dest_rows.append([clip(_destination_label(d), 18), clip(health, 16)])
        if dest_rows:
            blocks.append(details(
                "Destination Health", table(["Destination", "Health"], dest_rows)
            ))
    except Exception:
        pass
    banner = paragraph("🟡 Paused — auto-publishing stopped") if ab.db.is_paused() else ""
    return screen("Status — today (UTC)", banner, *blocks)


