"""Admin UI helpers: headers, home keyboard, buttons, formatting."""

import html
import logging
import re
from typing import Dict, List, Optional, Tuple

from telethon import Button
from telethon.errors import MessageNotModifiedError
from telethon.tl.custom.button import Button as _ReplyButton
from telethon.tl.types import KeyboardButton, PeerChannel, PeerChat

import admin_bot as ab

logger = logging.getLogger("admin_bot")

def _custom_emoji_spans(message) -> List[Dict[str, object]]:
    """Every custom emoji in a message, in typed order, with its text span.

    Each entry is ``{"alt", "doc_id", "start", "end"}`` where start/end are
    BYTE offsets into the UTF-16-LE encoding of the message text (i.e. Telegram's
    own unit x 2), which is the only unit custom-emoji entity offsets/lengths are
    expressed in.

    Telegram stores a custom emoji two ways in the same message: the glyph sits
    in the message TEXT at the entity's span, and a MessageEntityCustomEmoji
    points at the document that replaces it. The glyph is therefore read straight
    out of the text, which is the same anchor assumption the country flags and the
    price/contact emoji already rely on.

    The alt cannot be fetched from the API instead: the reply type of
    messages.getCustomEmojiDocuments is not part of Telethon 1.44's layer-227
    schema, so a request for it cannot even be deserialized. Reading the text
    avoids that entirely and needs no extra round trip.

    Encoding to UTF-16-LE before slicing is what keeps a multi-code-unit alt
    (a regional-indicator flag is 4 units, a flag sequence 14) intact rather than
    being cut in half. Results are sorted by offset so the parts come back in the
    order the admin typed them.
    """
    text = getattr(message, "text", None) or ""
    if not text:
        return []
    from telethon.tl.types import MessageEntityCustomEmoji

    utf16 = text.encode("utf-16-le")
    found: List[Dict[str, object]] = []
    for ent in getattr(message, "entities", None) or []:
        if not isinstance(ent, MessageEntityCustomEmoji):
            continue
        start = int(ent.offset) * 2
        end = start + int(ent.length) * 2
        if start < 0 or end > len(utf16) or end <= start:
            continue
        try:
            alt = utf16[start:end].decode("utf-16-le")
        except UnicodeDecodeError:
            continue
        if not alt:
            continue
        found.append(
            {"alt": alt, "doc_id": int(ent.document_id), "start": start, "end": end}
        )
    found.sort(key=lambda span: span["start"])
    return found


def _non_emoji_residue(message, spans: List[Dict[str, object]]) -> str:
    """Whatever text a message holds OUTSIDE its custom emoji, whitespace stripped.

    Used to reject a header attempt that came with words, prices or links glued
    to the emoji: the emoji alone is stored, so any other text would be silently
    thrown away, and the admin would think it was saved. Returns "" when the
    message is nothing but the custom emoji (spaces/newlines between them are
    fine), otherwise a short truncated sample for the error message.
    """
    text = getattr(message, "text", None) or ""
    if not text:
        return ""
    utf16 = text.encode("utf-16-le")
    # Blank out each custom-emoji span, then decode what's left. The filler MUST
    # itself be UTF-16 encoded: b" " is a single 0x20 byte, and two of them
    # (0x20 0x20) decode as U+2020 rather than as whitespace, which would leave
    # the emoji as mojibake in the error message. A single space character
    # encodes to the 0x20 0x00 unit and keeps the stream aligned.
    space_unit = " ".encode("utf-16-le")
    buf = bytearray(utf16)
    for span in spans:
        width = int(span["end"]) - int(span["start"])
        buf[span["start"]:span["end"]] = space_unit * (width // 2)
    try:
        residue = bytes(buf).decode("utf-16-le", errors="ignore")
    except UnicodeDecodeError:
        residue = ""
    residue = re.sub(r"\s+", " ", residue).strip()
    return residue[:60]


def _headers_custom_emoji_enabled(custom_emoji_enabled: Optional[bool]) -> bool:
    """Resolve the toggle for rendering: explicit value wins, else read the
    persisted setting (defaulting ON if the DB read fails, matching the
    pre-toggle behaviour)."""
    if custom_emoji_enabled is not None:
        return custom_emoji_enabled
    try:
        return ab.db.headers_custom_emoji_enabled()
    except Exception:
        return True


def _headers_menu_payload(
    headers: List[dict],
    prefix_note: str = "",
    footer: str = "\nTap Delete Header to pick one to preview before deleting:",
    custom_emoji_enabled: Optional[bool] = None,
) -> Tuple[str, list]:
    from pipeline.parser import _utf16_len, _make_custom_emoji_entity
    enabled = _headers_custom_emoji_enabled(custom_emoji_enabled)
    status = (
        ab.texts.HEADERS_CUSTOM_EMOJI_STATUS_ON
        if enabled
        else ab.texts.HEADERS_CUSTOM_EMOJI_STATUS_OFF
    )
    if not headers:
        empty = ab.texts.HEADERS_EMPTY if enabled else ab.texts.HEADERS_EMPTY_PLAIN
        text = (f"{prefix_note}\n\n" if prefix_note else "") + empty.format(
            n=ab.HEADER_EMOJI_COUNT
        ) + f"\n\n{status}"
        return text, []

    # Display numbers are positions (1..N), never raw DB ids, so deletions
    # never leave gaps like "#8 missing".
    s = "s" if len(headers) != 1 else ""
    header_title = f"Headers · {len(headers)} header{s} saved\n{status}\n\n"
    full_prefix = f"{prefix_note}\n\n{header_title}" if prefix_note else header_title

    parts = [full_prefix]
    entities: list = []
    cursor = _utf16_len(full_prefix)

    for pos, h in enumerate(headers, start=1):
        row_prefix = f"#{pos} · "
        parts.append(row_prefix)
        cursor += _utf16_len(row_prefix)
        emojis = h.get("emoji") or []
        if emojis and isinstance(emojis, list):
            for e in emojis:
                alt = str(e.get("alt") or "")
                doc_id = int(e.get("doc_id") or 0)
                if alt and doc_id:
                    entities.append(_make_custom_emoji_entity(cursor, doc_id, alt))
                parts.append(alt)
                cursor += _utf16_len(alt)
        else:
            glyph = str(h.get("text") or "?")
            parts.append(glyph)
            cursor += _utf16_len(glyph)
        parts.append("\n")
        cursor += _utf16_len("\n")

    parts.append(footer)
    return "".join(parts), entities


def _headers_buttons(
    headers: List[dict],
    undo_header_id: Optional[int] = None,
    custom_emoji_enabled: Optional[bool] = None,
) -> List[List[object]]:
    """Fixed button set, however many headers exist (like Forwarders):
    the Custom Emoji toggle (green ON / red OFF), Add (blue), one Delete
    Header entry into the picker, Back/Home.
    The WTB custom emoji stay in the message text above — premium emoji
    don't render in buttons, so no per-header buttons here."""
    enabled = _headers_custom_emoji_enabled(custom_emoji_enabled)
    buttons: List[List[object]] = [
        [
            Button.inline(
                ab.texts.HEADERS_CUSTOM_EMOJI_ON
                if enabled
                else ab.texts.HEADERS_CUSTOM_EMOJI_OFF,
                data="headertoggle",
                style="success" if enabled else "danger",
            )
        ],
        [Button.inline("➕ Add Header", data="headeradd", style="primary")],
    ]
    if undo_header_id:
        buttons.append([Button.inline("Undo delete", data=f"undoheader:{undo_header_id}")])
    if headers:
        buttons.append([Button.inline("🗑 Delete Header", data="headerremove")])
    buttons.append([
        Button.inline(ab.texts.BTN_BACK, data="menu:settings"),
        Button.inline(ab.texts.BTN_HOME, data="menu:home"),
    ])
    return buttons


# #n buttons are small, so a picker page holds 3 grid rows of 4 — denser
# than the full-width named rows in the Forwarders picker.
_HEADERS_PICKER_PAGE_SIZE = 12


def _headers_delete_picker_payload(
    headers: List[dict], page: int = 0
) -> Tuple[str, list, List[List[object]]]:
    """Delete picker: same WTB text/entities as the list, #n grid into the
    existing delheader: preview/confirm. Paginates past 12 headers, same
    nav shape as the Forwarders remove picker."""
    if not headers:
        text, entities = _headers_menu_payload(headers)
        return text, entities, _headers_buttons(headers)
    start, end, page_count, _, _ = ab._page_window(
        len(headers), page, page_size=_HEADERS_PICKER_PAGE_SIZE
    )
    page = start // _HEADERS_PICKER_PAGE_SIZE
    text, entities = _headers_menu_payload(
        headers, footer="\nTap a number to preview before deleting:"
    )
    footer = ab._page_footer(page, page_count)
    if footer:
        text += f"\n\n{footer}"
    buttons: List[List[object]] = []
    row: List[object] = []
    for pos in range(start + 1, end + 1):
        row.append(Button.inline(f"#{pos}", data=f"delheader:{headers[pos - 1]['id']}"))
        if len(row) == 4:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.extend(ab._nav_row("headerremove", page, page_count))
    buttons.append([Button.inline(ab.texts.BTN_BACK, data="menu:headers")])
    return text, entities, buttons


def _home_keyboard() -> List[List[object]]:
    """Persistent reply keyboard, one column: Pending / Published / Home.

    The three daily taps, 1-tap from anywhere; everything else stays on the
    inline Home message. Pending carries the live queue count when non-zero
    (refreshed whenever a message re-sends this keyboard); its text handler
    matches by prefix, so taps route whatever the count. Old labels still
    route so cached keyboards keep working.
    """
    try:
        pend = ab.db.count_pending_listings()
    except Exception:
        pend = 0
    pending_label = f"🟡 Pending ({pend})" if pend else "🟡 Pending"
    ab._pending_label_count = pend
    return [
        [Button.text(pending_label, resize=True)],
        [Button.text("🟢 Published", resize=True)],
        [Button.text("🏠 Home", resize=True)],
    ]


async def _refresh_home_keyboard(bot, chat_id=None) -> bool:
    """Re-send the reply keyboard iff the pending count changed since it was
    last shown. A message carries inline buttons OR a reply keyboard, never
    both, so flows ending in an inline card (review/approve/new listing)
    cannot refresh the count themselves — this sends one minimal message
    carrying the fresh keyboard and deletes it immediately; the keyboard
    itself stays. No-op when the count is unchanged."""
    try:
        pend = ab.db.count_pending_listings()
    except Exception:
        return False
    if pend == ab._pending_label_count:
        return False
    try:
        msg = await bot.send_message(
            chat_id if chat_id is not None else ab.ADMIN_USER_ID,
            f"🟡 Pending: {pend}",
            buttons=_home_keyboard(),
        )
    except Exception:
        logger.exception("Failed to refresh reply keyboard")
        return False
    try:
        await msg.delete()
    except Exception:
        pass
    return True


def _tgram_chat_link(chat_ref: Optional[str], message_id: Optional[int]) -> Optional[str]:
    """Build a t.me deep link for a message in a public channel ('@user') or supergroup id."""
    if not message_id:
        return None
    ref = (chat_ref or "").strip()
    if ref.startswith("@"):
        return f"https://t.me/{ref[1:]}/{message_id}"
    if ref.startswith("-100") and ref[1:].isdigit():
        return f"https://t.me/c/{ref[1:][3:]}/{message_id}"
    return None


def _source_url(listing: dict) -> Optional[str]:
    """Link back to the supplier's original source message."""
    ref = listing.get("supplier_username") or listing.get("supplier_channel_id")
    if ref is None:
        return None
    ref_str = str(ref)
    if not ref_str.startswith("@") and not ref_str.startswith("-100"):
        ref_str = f"@{ref_str}"
    return _tgram_chat_link(ref_str, listing.get("source_message_id"))


def _destination_url(listing: dict) -> Optional[str]:
    """Link back to the republished post in the destination channel."""
    if not listing.get("published_message_id"):
        return None
    # F1: link to the channel the post actually went to.
    ref = (listing.get("published_chat_id") or ab.get_dest_channel() or "").strip()
    if not ref:
        return None
    if not ref.startswith("@") and not ref.startswith("-100"):
        ref = f"@{ref}"
    return _tgram_chat_link(ref, listing.get("published_message_id"))


def _channel_view_buttons(listing: dict) -> List[List[object]]:
    """One URL row linking back to the source ('Buyer channel') and, once a
    post is live, forward to the republished copy in the destination channel.
    Empty list when neither URL can be resolved."""
    row = []
    src_url = _source_url(listing)
    if src_url:
        row.append(Button.url(ab.texts.BTN_VIEW_BUYER, src_url))
    dest_url = _destination_url(listing)
    if dest_url:
        row.append(Button.url(ab.texts.BTN_VIEW_DEST, dest_url))
    buttons = [row] if row else []
    if listing.get("published_message_id") and listing.get("status") != "sold":
        buttons.append([Button.inline(ab.texts.BTN_SOLD, data=f"sold:{listing['id']}", style="danger")])
    return buttons


async def _answer_callback(event) -> None:
    """Answer a callback query once, immediately, so no spinner lingers.

    No-op for non-callback events (no ``data``) and when the branch already
    answered with a toast/alert (tracked by the wrapper in
    ``admin_bot.handle_callback`` / Telethon's own ``_answered`` flag).
    """
    if not getattr(event, "data", None):
        return
    if getattr(event, "_callback_answered", False) or getattr(event, "_answered", False):
        return
    try:
        await event.answer()
    except Exception:
        pass
    finally:
        # Mark after answering: the handle_callback wrapper checks this
        # flag to dedupe, so setting it first would suppress the answer.
        try:
            event._callback_answered = True
        except Exception:
            pass


def _has_reply_keyboard(buttons) -> bool:
    """True when ``buttons`` is a reply keyboard (Button.text rows).

    A reply keyboard cannot be attached by editing a message, so those
    screens keep the delete+send path below.
    """
    for row in buttons or []:
        for btn in row if isinstance(row, (list, tuple)) else [row]:
            if isinstance(btn, (_ReplyButton, KeyboardButton)):
                return True
    return False


async def _message_edit_in_place(
    event,
    text: str,
    buttons=None,
    parse_mode: str = "markdown",
    formatting_entities: Optional[list] = None,
    rich_html: Optional[str] = None,
) -> Optional[int]:
    """Show the next admin screen by editing the tapped message in place.

    Menu/section navigation and button actions reuse the same message
    instead of deleting it and sending a fresh one, so the chat does not
    churn and the admin keeps their place. The callback is answered first
    (no spinner). ``MessageNotModifiedError`` (re-tapping the screen that
    is already shown) is swallowed. Any other edit failure -- message too
    old, media mismatch, reply-keyboard buttons that an edit cannot
    carry -- falls back to delete+send. Returns the id of the message now
    showing the screen (the tapped id when edited), or None.
    """
    await _answer_callback(event)
    send_buttons = buttons if buttons else None
    if rich_html:
        from services.rich_messages import edit_rich

        if await edit_rich(
            ab.ADMIN_USER_ID, getattr(event, "message_id", None), rich_html, send_buttons
        ):
            return getattr(event, "message_id", None)
        # Rich edit rejected (old client/API): fall through to text screen.
    if not _has_reply_keyboard(send_buttons):
        try:
            if formatting_entities:
                await event.edit(
                    text, buttons=send_buttons, formatting_entities=formatting_entities
                )
            else:
                await event.edit(text, buttons=send_buttons, parse_mode=parse_mode)
            return getattr(event, "message_id", None)
        except MessageNotModifiedError:
            return getattr(event, "message_id", None)
        except Exception:
            logger.info(
                "Edit-in-place failed; falling back to delete+send", exc_info=True
            )
    try:
        await event.delete()
    except Exception:
        pass
    try:
        if formatting_entities:
            try:
                sent = await event.client.send_message(
                    ab.ADMIN_USER_ID, text, buttons=send_buttons, formatting_entities=formatting_entities
                )
                return getattr(sent, "id", None)
            except Exception:
                pass
        sent = await event.client.send_message(
            ab.ADMIN_USER_ID, text, buttons=send_buttons, parse_mode=parse_mode
        )
        return getattr(sent, "id", None)
    except Exception:
        logger.exception("Failed to send fresh message after edit fallback")
        return None


# Back-compat alias: existing call sites keep working; the behaviour is
# now edit-in-place with a delete+send fallback (see above).
_message_delete_send = _message_edit_in_place


def _listing_action_buttons(listing: dict) -> List[List[object]]:
    """Inline actions shown with a preview, grouped by job: Approve (green)
    + Skip first, Edit + Source second; the published Post link and the red
    Sold button follow when they apply. Failed listings get no actions."""
    listing_id = listing["id"]
    if listing.get("status") in ("failed", "error"):
        return []
    buttons: List[List[object]] = [
        [
            Button.inline(ab.texts.BTN_APPROVE, data=f"approve:{listing_id}", style="success"),
            Button.inline(ab.texts.BTN_SKIP, data=f"skip:{listing_id}"),
        ]
    ]
    edit_row: List[object] = [Button.inline(ab.texts.BTN_EDIT, data=f"edit:{listing_id}")]
    src_url = _source_url(listing)
    if src_url:
        edit_row.append(Button.url(ab.texts.BTN_VIEW_BUYER, src_url))
    buttons.append(edit_row)
    dest_url = _destination_url(listing)
    if dest_url:
        buttons.append([Button.url(ab.texts.BTN_VIEW_DEST, dest_url)])
    if listing.get("published_message_id") and listing.get("status") != "sold":
        buttons.append(
            [Button.inline(ab.texts.BTN_SOLD, data=f"sold:{listing_id}", style="danger")]
        )
    return buttons


def _esc_md(text: Optional[str]) -> str:
    """Escape legacy-Markdown metacharacters in a dynamic value (MD-1).

    Supplier display names, channel titles and usernames are user-controlled
    and routinely contain _ * [ ` characters. Interpolated raw into a message
    sent with parse_mode='markdown' they create unintended entities or make
    Telegram reject the card, and the notification is lost. Use this on names
    bound for message TEXT only; button labels do not parse Markdown.
    """
    out = str(text or "")
    for ch in ("\\", "_", "*", "[", "`"):
        out = out.replace(ch, "\\" + ch)
    return out


def _esc_html(text: Optional[str]) -> str:
    """Escape a dynamic value for parse_mode='html' screens (quote panels).

    Counterpart of _esc_md: names/content interpolated into HTML messages
    must not break tags or inject markup. Button labels never need this."""
    return html.escape(str(text or ""), quote=False)


def _pretty_source(username: Optional[str], display_name: Optional[str] = None) -> str:
    """Friendly source label for admin messages.

    Uses display_name when set (a real username renders as '@name', a channel
    title or numeric id renders as-is); otherwise falls back to the stored
    username. Never renders '@-1003824...' for numeric-id suppliers.
    """
    raw = (display_name or username or "").strip()
    if not raw:
        return "?"
    if ab.db.is_numeric_identifier(raw) or any(c.isspace() for c in raw):
        return raw
    return raw if raw.startswith("@") else f"@{raw}"


def _channel_id_from_fwd(fwd) -> Optional[int]:
    """Extract the original chat/channel id from a MessageFwdHeader.

    This is the single most reliable way to add a private channel/group with no
    public username: when the admin forwards any post `from` it, the header
    carries the exact chat id regardless of how the account identifies it.
    """
    if fwd is None:
        return None
    # Return the MARKED id: channels/supergroups -100<id>, basic groups
    # plain -<id>. Returning the bare id made callers re-mark a basic
    # group into a bogus -100 channel that can never resolve (F29).
    from_id = getattr(fwd, "from_id", None)
    if isinstance(from_id, PeerChannel):
        return ab.db.normalize_peer_id(from_id.channel_id, "channel")
    if isinstance(from_id, PeerChat):
        return ab.db.normalize_peer_id(from_id.chat_id, "chat")
    # Legacy Telethon exposes the id directly on the header.
    cid = getattr(fwd, "channel_id", None)
    if cid:
        return ab.db.normalize_peer_id(int(cid), "channel")
    cid = getattr(fwd, "chat_id", None)
    if cid:
        return ab.db.normalize_peer_id(int(cid), "chat")
    saved_from_peer = getattr(fwd, "saved_from_peer", None)
    if isinstance(saved_from_peer, PeerChannel):
        return ab.db.normalize_peer_id(saved_from_peer.channel_id, "channel")
    if isinstance(saved_from_peer, PeerChat):
        return ab.db.normalize_peer_id(saved_from_peer.chat_id, "chat")
    return None


async def _reply_rich_or_text(
    event, rich_html, text, buttons=None, parse_mode="markdown", formatting_entities=None
):
    """Command-reply variant: rich table first, current text on any failure."""
    if rich_html:
        from services.rich_messages import send_rich

        sent_id = await send_rich(ab.ADMIN_USER_ID, rich_html, buttons)
        if sent_id:
            return sent_id
    if formatting_entities:
        try:
            sent = await event.reply(
                text, buttons=buttons, formatting_entities=formatting_entities
            )
            return getattr(sent, "id", None)
        except Exception:
            pass
    sent = await event.reply(text, buttons=buttons, parse_mode=parse_mode)
    return getattr(sent, "id", None)


def _headers_rich(headers: List[dict], custom_emoji_enabled: Optional[bool] = None) -> str:
    """Headers as a table; WTB custom emoji kept via tg-emoji tags.

    If Telegram rejects the tags the caller falls back to the current
    entity-based text, so premium headers are never lost."""
    from services.rich_messages import esc, paragraph, screen

    enabled = _headers_custom_emoji_enabled(custom_emoji_enabled)
    mode = "Custom Emoji ON" if enabled else "Custom Emoji OFF (plain WTB)"
    rows = []
    for pos, h in enumerate(headers, start=1):
        emojis = h.get("emoji") or []
        if emojis and isinstance(emojis, list):
            glyphs = "".join(
                f'<tg-emoji emoji-id="{int(e.get("doc_id") or 0)}">'
                f'{esc(e.get("alt") or "")}</tg-emoji>'
                for e in emojis
                if e.get("alt") and e.get("doc_id")
            )
        else:
            glyphs = esc(h.get("text") or "?")
        rows.append(f"<tr><td>#{pos}</td><td>{glyphs}</td></tr>")
    table_html = (
        "<table bordered striped><tr><th>#</th><th>Header</th></tr>"
        + "".join(rows)
        + "</table>"
        if rows
        else paragraph("No headers saved yet.")
    )
    return screen("Headers", paragraph(mode), table_html)
