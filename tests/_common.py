"""Comprehensive unit tests for db, parser, and filters modules for financial/streaming account reselling."""

import os
import sqlite3
import shutil
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import emoji

import services.ai_rephraser as ai_rephraser
import domain.countries as countries
import storage.db as db
import pipeline.filters as filters
import pipeline.parser as parser
import services.publish_guard as publish_guard
from telethon.errors import ChatWriteForbiddenError, FloodWaitError


def _install_inline_button_compat() -> None:
    """Telethon 1.45+ returns KeyboardInlineButton wrappers whose payload lives in
    ``.type`` (``.type.data`` / ``.type.url``). Expose ``.data`` / ``.url`` on the
    wrapper for test inspection only, raising AttributeError when absent so
    ``getattr(b, "data", default)`` behaves exactly as with the old TL types."""
    try:
        from telethon.tl.types import KeyboardInlineButton
    except ImportError:
        return

    def _proxy(name):
        def _get(self):
            inner = getattr(self, "type", None)
            if inner is None or not hasattr(inner, name):
                raise AttributeError(name)
            return getattr(inner, name)
        return property(_get)

    for _attr in ("data", "url"):
        if not hasattr(KeyboardInlineButton, _attr):
            setattr(KeyboardInlineButton, _attr, _proxy(_attr))


_install_inline_button_compat()

TEST_DB = "test_monitor.db"


def _utf16_to_char(text: str, utf16_offset: int) -> int:
    """Python char index whose UTF-16 code-unit offset == utf16_offset.

    A single source of truth for verifying that every MessageEntityCustomEmoji
    offset/length (which Telegram measures in UTF-16 code units) points at the
    exact anchor emoji inside the final message string.
    """
    for i in range(len(text) + 1):
        if len(text[:i].encode("utf-16-le")) // 2 >= utf16_offset:
            return i
    return len(text)


def fresh_db(name: str) -> str:
    """Create and initialize a clean SQLite test DB in the system temp dir."""
    path = os.path.join(tempfile.gettempdir(), name)
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    db.init_db(path)
    return path


def query_forwarding_row(forwarding_id: int, db_path: str):
    """Read a single forwardings row by id as a dict (or None)."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM forwardings WHERE id = ?", (forwarding_id,)
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()





# =====================================================================
# PHASE 5 — real handler-level tests (no source-inspection)
# =====================================================================
# These tests execute the ACTUAL nested admin handlers (via a FakeBot that
# captures every @bot.on(...) registration) and the ACTUAL main worker /
# recovery / drain / pipeline functions (via a FakeTelegramClient), then
# assert all three layers the audit cares about:
#   1. the Telegram-side call (what the client was asked to send/forward),
#   2. the database state (statuses, claims, forwarding rows),
#   3. the user-visible response (admin answers, Deletes, replies, cards).
#
# Their job is to prove the F1/F2 admin fixes, the F3 publish-once claim,
# the F6 forward-once claim, and the media-only/self-echo/next_post_number
# small fixes behave correctly at runtime — not that the source text "looks"
# correct. So a test can never be satisfied by inspecting these modules'
# source; it must drive real handlers end to end against a fake Telegram.
import asyncio
import itertools as _itertools
import re as _re
import types as _types

_P5_SEQ = _itertools.count(1)
_P5_SUPPLIER_CHANNELS = _itertools.count(start=1)


class _P5FakeMsg:
    """Stand-in for a Telethon Message / ChatMessage used by handlers."""

    def __init__(self, mid, text=None, fwd_from=None, media=None, chat=None):
        self.id = mid
        self.text = text
        self.fwd_from = fwd_from
        self.media = media
        self.chat = chat


class _P5FakeFwdFrom:
    """Stand-in for MessageFwdHeader: channel_post proves a forward origin."""

    def __init__(self, channel_post=None):
        self.channel_post = channel_post


class _P5FakeUserClient:
    """User-listener client stand-in. Records every publish/forward and can be
    scanned like the live destination channel (get_messages is what
    publish_guard.confirm_message_on_destination and
    pipeline.publish._confirm_forward_on_destination read through)."""

    def __init__(self):
        self.sent = []
        self.forwarded = []
        self.forward_calls = 0
        self.send_calls = 0
        self.fail_send = None
        self.scan = {}
        self.dialogs_called = 0
        self.fail_forward = None
        self._connected = True
        self._send_ids = 100

    def set_channel(self, peer, msgs):
        self.scan[peer] = list(msgs)

    def is_connected(self):
        return self._connected

    async def send_message(self, peer, text, formatting_entities=None, **kw):
        self.send_calls += 1
        if self.fail_send is not None:
            raise self.fail_send
        self._send_ids += 1
        m = _P5FakeMsg(self._send_ids, text=text)
        self.scan.setdefault(peer, []).insert(0, m)
        self.sent.append({"peer": peer, "text": text})
        return m

    async def get_messages(self, peer, limit=None):
        return list(self.scan.get(peer, []))[:limit]

    async def forward_messages(self, to_peer, messages=None, from_peer=None, **kw):
        self.forward_calls += 1
        if self.fail_forward is not None:
            raise self.fail_forward
        self.forwarded.append({"to": to_peer, "msgs": messages, "from": from_peer})
        m = _P5FakeMsg(9000 + len(self.forwarded))
        self.scan.setdefault(to_peer, []).insert(0, m)
        return [m]

    async def get_dialogs(self, limit=50):
        self.dialogs_called += 1
        return []


class _P5FakeBot:
    """Admin bot client stand-in: captures every @bot.on(...) decorator and
    records the messages it was asked to send to the admin."""

    def __init__(self):
        self.handlers = []
        self.sent = []
        self.edited = []
        self.deleted = []
        self.log = []
        self._n = 0

    def on(self, filt):
        def deco(fn):
            self.handlers.append((filt, fn))
            return fn

        return deco

    async def send_message(self, peer, text, buttons=None, parse_mode=None, formatting_entities=None):
        self._n += 1
        self.sent.append({
            "peer": peer, "text": text,
            "buttons": buttons or [], "parse_mode": parse_mode,
        })
        self.log.append(("send", text))
        return _P5FakeMsg(self._n, text=text)

    async def delete_messages(self, peer, ids):
        self.deleted.append((peer, list(ids)))

    def callbacks(self):
        from telethon import events

        return [
            fn for filt, fn in self.handlers
            if getattr(filt, "__name__", None) == "CallbackQuery"
            or type(filt).__name__ == "CallbackQuery"
            or (isinstance(filt, type) and issubclass(filt, events.CallbackQuery))
        ]

    def new_message_handlers(self):
        return [
            (filt, fn) for filt, fn in self.handlers
            if getattr(filt, "__name__", None) == "NewMessage"
            or type(filt).__name__ == "NewMessage"
        ]


class _P5FakeEvent:
    """Stand-in for the events the handlers consume: sender, data (bytes),
    text, reply/answer/delete capabilities and a client (the FakeBot)."""

    def __init__(self, sender_id, data=None, text=None, message=None, bot=None):
        self.sender_id = sender_id
        self.data = data.encode("utf-8") if isinstance(data, str) else (data or b"")
        self.raw_text = text or ""
        self.text = text or ""
        self.message = message
        self.client = bot
        self.bot = bot
        self.pattern_match = None
        self._answered = []
        self._replies = []
        self._deleted = 0
        self.message_id = getattr(message, "id", None) or 4242

    @property
    def answers(self):
        return [a[0] for a in self._answered]

    @property
    def replies(self):
        return self._replies

    async def answer(self, text="OK", alert=False):
        self._answered.append((text, alert))

    async def delete(self):
        self._deleted += 1
        if self.bot is not None:
            self.bot.log.append(("event.delete",))

    async def reply(self, text, buttons=None, parse_mode=None):
        self._replies.append({
            "text": text, "buttons": buttons or [], "parse_mode": parse_mode,
        })
        if self.bot is not None:
            self.bot.log.append(("reply", text))
        return self

    async def edit(self, text, buttons=None, parse_mode=None, formatting_entities=None):
        entry = {
            "text": text, "buttons": buttons or [], "parse_mode": parse_mode,
            "formatting_entities": formatting_entities,
        }
        self._replies.append(entry)
        if self.bot is not None:
            self.bot.log.append(("edit", text))
            self.bot.edited.append(entry)
        return _P5FakeMsg(self.message_id, text=text)

    async def respond(self, text, buttons=None, parse_mode=None):
        return await self.reply(text, buttons=buttons, parse_mode=parse_mode)


async def _dispatch_callback(bot, data, sender_id):
    """Run the real CallbackQuery handler with an event carrying `data`."""
    callbacks = bot.callbacks()
    assert callbacks, "no CallbackQuery handler registered"
    event = _P5FakeEvent(sender_id, data=data, bot=bot)
    await callbacks[0](event)
    return event


async def _dispatch_message(bot, text, sender_id=None, message=None):
    """Run the real NewMessage handler whose compiled regex matches `text`."""
    from telethon import events

    for filt, fn in bot.new_message_handlers():
        pat = getattr(filt, "pattern", None)
        if pat is None:
            continue
        try:
            m = pat(text)
        except Exception:
            m = None
        if m is not None:
            event = _P5FakeEvent(sender_id, text=text, message=message, bot=bot)
            event.pattern_match = m
            try:
                await fn(event)
            except events.StopPropagation:
                pass
            return event
    raise AssertionError(f"No NewMessage handler matched {text!r}")


async def _dispatch_wizard(bot, text, sender_id=None, message=None):
    """Run the bare NewMessage() handlers the way Telethon actually does.

    Telethon invokes EVERY matching handler in registration order and does not
    stop at the first, so a bare helper such as the add-header capture gets its
    chance BEFORE the generic wizard fallback, and the fallback is what makes it
    bail (it finds the wizard state already popped). All handlers therefore see
    the SAME event object and their replies land in one ev.replies.

    This used to call only the first catch-all handler, which silently stopped
    being the wizard fallback the moment another bare handler was registered.

    `message` is the Telethon message object; pass one carrying custom-emoji
    entities when testing the header capture, since that handler reads
    event.message.entities rather than event.text.
    """
    from telethon import events

    event = None
    matched = 0
    for filt, fn in bot.new_message_handlers():
        if getattr(filt, "pattern", None) is None:
            matched += 1
            if event is None:
                event = _P5FakeEvent(sender_id, text=text, message=message, bot=bot)
            try:
                await fn(event)
            except events.StopPropagation:
                break
    if not matched:
        raise AssertionError("no catch-all NewMessage wizard handler registered")
    return event


def _button_datas(msg):
    out = []
    raw = msg.get("buttons") or []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raw = [raw]
    rows = [raw] if raw and not isinstance(raw[0], (list, tuple)) else raw
    for row in rows:
        if not isinstance(row, (list, tuple)):
            row = [row]
        for b in row:
            data = getattr(b, "data", None)
            if data is not None:
                out.append(data.decode("utf-8") if isinstance(data, bytes) else str(data))
    return out


def _all_button_datas(bot):
    out = []
    for m in bot.sent:
        out.extend(_button_datas(m))
    return out


def admin_mod_drafts():
    import admin_bot
    return admin_bot._drafts


def _wtb_header(count=3, base=1000):
    """A (alt, doc_id) header pool, e.g. [('W',1000),('T',1001),('B',1002)]."""
    return [(chr(ord("W") + i), base + i) for i in range(count)]


def _emoji_message(text, spans):
    """A message object shaped like Telethon's: .text plus custom-emoji entities.

    `spans` is a list of (alt, doc_id) in TEXT order. Offsets AND lengths are in
    UTF-16 code units (Telegram's unit), NOT Python characters — an astral alt
    such as a regional-indicator flag is a surrogate pair and so counts as 2.
    """
    from telethon.tl.types import MessageEntityCustomEmoji

    def u16(s):
        return len(s.encode("utf-16-le")) // 2

    entities = []
    char_cursor = 0
    for alt, doc_id in spans:
        found = text.index(alt, char_cursor)
        entities.append(MessageEntityCustomEmoji(
            offset=u16(text[:found]), length=u16(alt), document_id=doc_id,
        ))
        char_cursor = found + len(alt)
    return _types.SimpleNamespace(text=text, entities=entities)

__all__ = [name for name in dir() if not name.startswith("__")]
