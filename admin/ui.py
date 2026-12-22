"""Admin UI helpers: headers, home keyboard, buttons, formatting."""

import logging
import re
from typing import Dict, List, Optional, Tuple

from telethon import Button
from telethon.tl.types import PeerChannel, PeerChat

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


def _extract_custom_emoji(message) -> List[Dict[str, object]]:
    """The custom emoji of a message as plain {"alt", "doc_id"} parts, in order."""
    return [
        {"alt": span["alt"], "doc_id": span["doc_id"]}
        for span in _custom_emoji_spans(message)
    ]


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


def _headers_menu_payload(headers: List[dict], prefix_note: str = "") -> Tuple[str, list]:
    from pipeline.parser import _utf16_len, _make_custom_emoji_entity
    if not headers:
        text = (f"{prefix_note}\n\n" if prefix_note else "") + ab.texts.HEADERS_EMPTY.format(n=ab.HEADER_EMOJI_COUNT)
        return text, []

    s = "s" if len(headers) != 1 else ""
    header_title = f"**Custom Headers** ({len(headers)} header{s} saved)\n{ab.texts.LINE}\n"
    if prefix_note:
        full_prefix = f"{prefix_note}\n\n{header_title}"
    else:
        full_prefix = header_title

    parts = [full_prefix]
    entities: list = []
    cursor = _utf16_len(full_prefix)

    for h in headers:
        row_prefix = f"#{h['id']} · "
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

    footer = f"{ab.texts.LINE}\nTap a number to delete:"
    parts.append(footer)
    return "".join(parts), entities


def _headers_menu_text(headers: List[dict]) -> str:
    """Caption for the header list. Empty state points at the Add row below it."""
    text, _ = _headers_menu_payload(headers)
    return text


def _headers_buttons(headers: List[dict], undo_header_id: Optional[int] = None) -> List[List[object]]:
    """Compact grid of header delete buttons, prominent Add button, and Home row."""
    buttons: List[List[object]] = [
        [Button.inline("Add Header", data="headeradd")]
    ]
    if undo_header_id:
        buttons.append([
            Button.inline(f"Undo #{undo_header_id}", data=f"undoheader:{undo_header_id}")
        ])

    if headers:
        row: List[object] = []
        for h in headers:
            row.append(
                Button.inline(f"#{h['id']}", data=f"delheader:{h['id']}")
            )
            if len(row) == 4:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)

    buttons.extend(ab._home_button_row())
    return buttons


def _home_keyboard() -> List[List[object]]:
    pause_label = ab.texts.BTN_RESUME if ab.db.is_paused() else ab.texts.BTN_PAUSE
    return [
        [Button.text("⏳ Pending", resize=True), Button.text("📋 Sources", resize=True)],
        [Button.text("✅ Published", resize=True), Button.text(ab.DESTINATIONS_BTN, resize=True)],
        [Button.text("🚫 Skipped", resize=True), Button.text(pause_label, resize=True)],
    ]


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
    ref = (ab.DEST_CHANNEL or "").strip()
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
        buttons.append([Button.inline(ab.texts.BTN_SOLD, data=f"sold:{listing['id']}")])
    return buttons


def _asleep_label() -> str:
    """Label for the 'I'm Asleep' toggle button (mirrors the pause label)."""
    return ab.texts.BTN_AWAKE if ab.db.is_buyer_asleep() else ab.texts.BTN_ASLEEP


async def _message_delete_send(
    event,
    text: str,
    buttons=None,
    parse_mode: str = "markdown",
    formatting_entities: Optional[list] = None,
) -> None:
    """Delete the tapped message and send a fresh one in its place.

    Keeps the admin chat clean: menu/section navigation and button actions stop
    editing-in-place (which left every old screen sitting in the chat forever)
    and instead replace the tapped message with a fresh one. Both steps are
    best-effort; a deleted source or blocked send degrades gracefully.
    """
    try:
        await event.delete()
    except Exception:
        pass
    send_buttons = buttons if buttons else None
    try:
        if formatting_entities:
            try:
                await event.client.send_message(
                    ab.ADMIN_USER_ID, text, buttons=send_buttons, formatting_entities=formatting_entities
                )
                return
            except Exception:
                pass
        await event.client.send_message(
            ab.ADMIN_USER_ID, text, buttons=send_buttons, parse_mode=parse_mode
        )
    except Exception:
        logger.exception("Failed to send fresh message after delete-and-refresh")


def _listing_action_buttons(listing: dict) -> List[List[object]]:
    """Inline actions shown with a preview: pending ones can be edited, then
    approved or skipped. A 'View in Buyer channel' link is appended when the
    source post resolves to a t.me URL."""
    listing_id = listing["id"]
    status = listing["status"]
    if status in ("failed", "error"):
        buttons = []
    elif status in ("pending_approval", "pending_review"):
        buttons = [
            [
                Button.inline(ab.texts.BTN_EDIT, data=f"edit:{listing_id}"),
                Button.inline(ab.texts.BTN_APPROVE, data=f"approve:{listing_id}"),
                Button.inline(ab.texts.BTN_SKIP, data=f"skip:{listing_id}"),
            ],
            [
                Button.inline(ab.texts.BTN_SKIP_ALL, data="skip_all_pending"),
            ],
        ]
    else:
        buttons = [
            [
                Button.inline(ab.texts.BTN_EDIT, data=f"edit:{listing_id}"),
                Button.inline(ab.texts.BTN_APPROVE, data=f"approve:{listing_id}"),
                Button.inline(ab.texts.BTN_SKIP, data=f"skip:{listing_id}"),
            ]
        ]
    buttons.extend(_channel_view_buttons(listing))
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
    from_id = getattr(fwd, "from_id", None)
    if isinstance(from_id, PeerChannel):
        return from_id.channel_id
    if isinstance(from_id, PeerChat):
        return from_id.chat_id
    # Legacy Telethon exposes the id directly on the header.
    for attr in ("channel_id", "chat_id"):
        cid = getattr(fwd, attr, None)
        if cid:
            return int(cid)
    saved_from_peer = getattr(fwd, "saved_from_peer", None)
    if isinstance(saved_from_peer, PeerChannel):
        return saved_from_peer.channel_id
    if isinstance(saved_from_peer, PeerChat):
        return saved_from_peer.chat_id
    return None
