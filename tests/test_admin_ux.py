"""Admin-bot UX reorganization: one Home, Settings, confirmations."""

import asyncio
import os
import unittest

import storage.db as db
from tests._common import (
    _P5FakeBot,
    _dispatch_callback,
    _dispatch_message,
    _dispatch_wizard,
)

UX_DB = "test_admin_ux.db"
ADMIN = 777001


class TestAdminUxReorg(unittest.TestCase):
    def setUp(self):
        if os.path.exists(UX_DB):
            os.remove(UX_DB)
        db.init_db(UX_DB)
        db.DEFAULT_DB_PATH = UX_DB
        import admin_bot

        self.ab = admin_bot
        self._old_admin = admin_bot.ADMIN_USER_ID
        admin_bot.ADMIN_USER_ID = ADMIN
        self.bot = _P5FakeBot()
        admin_bot.setup_admin_handlers(self.bot)
        self.sid = db.add_supplier("ux_src", channel_id=-100555, db_path=UX_DB)

    def tearDown(self):
        self.ab.ADMIN_USER_ID = self._old_admin
        if os.path.exists(UX_DB):
            os.remove(UX_DB)

    def _sent_texts(self):
        return [m["text"] for m in self.bot.sent + self.bot.edited]

    def test_start_is_dashboard_help_is_separate(self):
        async def _run():
            ev = await _dispatch_message(self.bot, "/start", sender_id=ADMIN)
            text = ev.replies[-1]["text"]
            self.assertIn("Hi Mahmoud", text)
            self.assertNotIn("Core commands", text)
            datas = [b.data.decode() for row in ev.replies[-1]["buttons"] for b in row]
            for data in ("home:pending", "menu:settings", "home:sleep",
                         "forwarders:view", "menu:status"):
                self.assertIn(data, datas)
            ev = await _dispatch_message(self.bot, "/help", sender_id=ADMIN)
            self.assertIn("Core commands", ev.replies[-1]["text"])

        asyncio.run(_run())

    def test_pending_badge_and_sleep_toggle(self):
        db.insert_listing(self.sid, 1, None, None, "pending_approval",
                          "r", "c", db_path=UX_DB)
        labels = [b.text for row in self.ab._home_inline_keyboard() for b in row]
        self.assertIn("Pending (1)", labels)

        async def _run():
            was = db.is_buyer_asleep()
            await _dispatch_callback(self.bot, "home:sleep", ADMIN)
            self.assertEqual(db.is_buyer_asleep(), not was)
            await _dispatch_callback(self.bot, "home:sleep", ADMIN)
            self.assertEqual(db.is_buyer_asleep(), was)

        asyncio.run(_run())

    def test_reply_keyboard_home_pending_published(self):
        rows = self.ab._home_keyboard()
        self.assertEqual([len(r) for r in rows], [1, 1, 1])  # one column
        labels = [b.button.text for row in rows for b in row]
        self.assertEqual(labels, ["🟡 Pending", "🟢 Published", "🏠 Home"])
        db.insert_listing(self.sid, 9, None, None, "pending_approval",
                          "r", "c", db_path=UX_DB)
        labels = [b.button.text for row in self.ab._home_keyboard()
                  for b in row]
        self.assertEqual(labels[0], "🟡 Pending (1)")

    def test_pending_label_refreshes_on_queue_change(self):
        # Stale-count bug: label said Pending (1) after queue emptied.
        class _Msg:
            def __init__(self, sink): self.sink = sink
            async def delete(self): self.sink.append(True)
        class _Bot:
            def __init__(self): self.sent = []; self.deleted = []
            async def send_message(self, peer, text, buttons=None, **kw):
                self.sent.append((text, buttons))
                return _Msg(self.deleted)
        bot = _Bot()
        lid = db.insert_listing(self.sid, 9, None, None, "pending_approval",
                                "r", "c", db_path=UX_DB)
        self.ab._home_keyboard()  # label now shows (1)
        self.assertEqual(self.ab._pending_label_count, 1)

        async def _run():
            # unchanged count -> no refresh message
            self.assertFalse(await self.ab._refresh_home_keyboard(bot, ADMIN))
            self.assertEqual(bot.sent, [])
            # approve-to-zero -> refresh carries plain Pending, msg deleted
            db.update_listing_status(lid, "published", db_path=UX_DB)
            self.assertTrue(await self.ab._refresh_home_keyboard(bot, ADMIN))
            labels = [b.button.text for row in bot.sent[-1][1] for b in row]
            self.assertEqual(labels[0], "🟡 Pending")
            self.assertTrue(bot.deleted)
            # new pending increments -> refresh shows (1)
            lid2 = db.insert_listing(self.sid, 10, None, None,
                                     "pending_approval", "r", "c",
                                     db_path=UX_DB)
            self.assertTrue(await self.ab._refresh_home_keyboard(bot, ADMIN))
            labels = [b.button.text for row in bot.sent[-1][1] for b in row]
            self.assertEqual(labels[0], "🟡 Pending (1)")
            # skip empties again -> refresh back to plain
            db.update_listing_status(lid2, "skipped_admin", db_path=UX_DB)
            self.assertTrue(await self.ab._refresh_home_keyboard(bot, ADMIN))
            labels = [b.button.text for row in bot.sent[-1][1] for b in row]
            self.assertEqual(labels[0], "🟡 Pending")

        asyncio.run(_run())

    def test_reply_keyboard_taps_route(self):
        db.insert_listing(self.sid, 9, None, None, "pending_approval",
                          "r", "c", db_path=UX_DB)

        async def _run():
            # Counted label still routes to Pending (prefix match), and a
            # wizard waiting for input must not swallow the tap.
            await _dispatch_message(self.bot, "🟡 Pending (1)",
                                    sender_id=ADMIN)
            self.assertTrue(self._sent_texts())
            self.ab._wizard_state[ADMIN] = {"step": "add"}
            await _dispatch_wizard(self.bot, "🟡 Pending (1)",
                                   sender_id=ADMIN)
            self.assertNotIn(ADMIN, self.ab._wizard_state)
            ev = await _dispatch_message(self.bot, "✅ Published",
                                         sender_id=ADMIN)
            self.assertTrue(any("published" in r["text"].lower()
                                for r in ev.replies))
            ev = await _dispatch_message(self.bot, "🏠 Home", sender_id=ADMIN)
            self.assertIn("Hi Mahmoud", ev.replies[-1]["text"])

        asyncio.run(_run())

    def test_sold_requires_confirmation(self):
        lid = db.insert_listing(self.sid, 2, None, None, "published",
                                "r", "c", db_path=UX_DB)
        db.update_listing_status(lid, "published", published_message_id=42,
                                 post_number=7, db_path=UX_DB)

        async def _run():
            await _dispatch_callback(self.bot, f"sold:{lid}", ADMIN)
            self.assertEqual(db.get_listing_by_id(lid, db_path=UX_DB)["status"],
                             "published")
            self.assertTrue(any("Mark post #7 as SOLD" in t
                                for t in self._sent_texts()))

        asyncio.run(_run())

    def test_header_cancel_and_renumbered_display(self):
        hid = db.add_header([{"alt": a, "doc_id": 50 + i}
                             for i, a in enumerate("WTB")])
        db.add_header([{"alt": a, "doc_id": 60 + i} for i, a in enumerate("XYZ")])
        db.delete_header(hid)
        text, _entities = self.ab._headers_menu_payload(db.list_headers())
        self.assertIn("#1 ·", text)
        self.assertNotIn("#2 ·", text)

        async def _run():
            self.ab._wizard_state[ADMIN] = {"step": "addheader"}
            ev = await _dispatch_message(self.bot, "/cancel", sender_id=ADMIN)
            self.assertNotIn(ADMIN, self.ab._wizard_state)
            self.assertTrue(any("Cancelled" in r["text"] for r in ev.replies))

        asyncio.run(_run())

    def test_auto_join_requires_confirmation(self):
        async def _run():
            await _dispatch_callback(self.bot, "fwdjoin:confirm", ADMIN)
            self.assertTrue(any("Auto-Join Groups?" in t
                                for t in self._sent_texts()))

        asyncio.run(_run())

    def test_status_hides_zero_sources_and_labels_windows(self):
        text = self.ab._status_report_text()
        self.assertIn("today (UTC)", text)
        self.assertIn("Pending now (whole queue)", text)
        self.assertIn("no activity today", text)

    def test_empty_pending_has_home_button(self):
        async def _run():
            ev = await _dispatch_message(self.bot, "/pending", sender_id=ADMIN)
            # Empty-pending reply carries the reply keyboard (fresh count +
            # Home tap), not an inline row that would leave the count stale.
            labels = [b.button.text for row in ev.replies[-1]["buttons"]
                      for b in row]
            self.assertEqual(labels, ["🟡 Pending", "🟢 Published", "🏠 Home"])

        asyncio.run(_run())


class TestUiRedesign(unittest.TestCase):
    """Colored-button design system + Forwarders Variant A remove picker."""

    def setUp(self):
        if os.path.exists(UX_DB):
            os.remove(UX_DB)
        db.init_db(UX_DB)
        db.DEFAULT_DB_PATH = UX_DB
        import admin_bot

        self.ab = admin_bot
        self._old_admin = admin_bot.ADMIN_USER_ID
        admin_bot.ADMIN_USER_ID = ADMIN
        self.bot = _P5FakeBot()
        admin_bot.setup_admin_handlers(self.bot)

    def tearDown(self):
        self.ab.ADMIN_USER_ID = self._old_admin
        if os.path.exists(UX_DB):
            os.remove(UX_DB)

    @staticmethod
    def _datas(buttons):
        return [b.data.decode() for row in buttons for b in row if getattr(b, "data", None)]

    def test_forwarders_fixed_buttons_and_picker(self):
        for i in range(8):
            db.add_forward_account(
                f"sess_{i}", username=f"acc{i}", display_name=f"Acc {i}", db_path=UX_DB
            )
        text, buttons = asyncio.run(self.ab._forwarders_menu_payload())
        # Fixed set regardless of account count; no per-account Remove buttons.
        self.assertEqual(
            self._datas(buttons),
            ["fwdadd:start", "fwdjoin:confirm", "fwdremove", "menu:home"],
        )
        self.assertIn("<blockquote>", text)
        self.assertTrue(buttons[0][0].style.bg_primary)  # Add = blue

        # Picker page 1: 6 named rows into the existing fwddel: confirm + nav.
        ptext, pbuttons = asyncio.run(self.ab._forwarders_remove_picker_payload(0))
        pdatas = self._datas(pbuttons)
        self.assertEqual(sum(d.startswith("fwddel:") for d in pdatas), 6)
        self.assertIn("fwdremove:page:1", pdatas)
        self.assertIn("forwarders:view", pdatas)
        self.assertIn("Page 1 of 2", ptext)
        # Page 2: remaining 2 rows.
        _, p2 = asyncio.run(self.ab._forwarders_remove_picker_payload(1))
        self.assertEqual(
            sum(d.startswith("fwddel:") for d in self._datas(p2)), 2
        )

        async def _run():
            await _dispatch_callback(self.bot, "fwdremove", ADMIN)
            sent = self.bot.edited[-1]
            self.assertIn("Remove Account", sent["text"])
            self.assertTrue(
                any(
                    b.data.decode().startswith("fwddel:")
                    for row in sent["buttons"]
                    for b in row
                    if getattr(b, "data", None)
                )
            )

        asyncio.run(_run())

    def test_home_pending_full_width_primary(self):
        sid = db.add_supplier("ux_src2", channel_id=-100556, db_path=UX_DB)
        db.insert_listing(sid, 1, None, None, "pending_approval", "r", "c", db_path=UX_DB)
        kb = self.ab._home_inline_keyboard()
        self.assertEqual(len(kb[0]), 1)  # Pending full-width first
        self.assertTrue(kb[0][0].style.bg_primary)
        home = self.ab._home_text()
        self.assertIn("blockquote", home)
        # Home v2: Today is one row per number, Pause is an icon not a ball.
        self.assertIn("🟢 Published <b>", home)
        self.assertIn("\n🟡 Pending <b>", home)
        self.assertIn("\n🔴 Skipped <b>", home)
        labels = [b.text for row in kb for b in row]
        self.assertIn("⏸ Pause", labels)
        self.assertNotIn("🟡 Pause", labels)
        self.assertIn("🟢 Published", labels)
        self.assertIn("🔴 Skipped", labels)

    def test_listing_actions_grouped_and_colored(self):
        listing = {"id": 5, "status": "pending_approval",
                   "supplier_username": "buyerchan", "source_message_id": 9}
        rows = self.ab._listing_action_buttons(listing)
        self.assertEqual([b.data.decode() for b in rows[0]], ["approve:5", "skip:5"])
        self.assertTrue(rows[0][0].style.bg_success)  # Approve = green
        self.assertEqual(rows[1][0].data.decode(), "edit:5")
        self.assertIn("t.me/buyerchan/9", rows[1][1].url)  # Edit + Source

    def test_published_quick_buttons_stay_on_list(self):
        rows_in = [{
            "id": 7, "post_number": 12, "status": "published",
            "published_message_id": 42, "supplier_username": "buyerchan",
            "source_message_id": 9, "platform_name": "Steam",
        }]
        old_dest = self.ab.DEST_CHANNEL
        self.ab.DEST_CHANNEL = "@mainchan"
        try:
            _, buttons = self.ab._published_digest(rows_in, 0, 1)
        finally:
            self.ab.DEST_CHANNEL = old_dest
        row = buttons[0]
        urls = [b.url for b in row if getattr(b, "url", None)]
        self.assertTrue(any("mainchan/42" in u for u in urls))   # jump to his post
        self.assertTrue(any("buyerchan/9" in u for u in urls))   # jump to buyer
        sold = [b for b in row if getattr(b, "data", b"") == b"sold:7"]
        self.assertEqual(len(sold), 1)                            # Sold stays too
        self.assertTrue(sold[0].style.bg_danger)

    def test_headers_custom_emoji_entities_intact(self):
        db.add_header([{"alt": a, "doc_id": 50 + i} for i, a in enumerate("WTB")])
        text, entities = self.ab._headers_menu_payload(db.list_headers())
        self.assertNotIn("━", text)
        self.assertEqual(len(entities), 3)
        # Each entity still points at its glyph in the (restyled) text.
        utf16 = text.encode("utf-16-le")
        glyphs = "".join(
            utf16[e.offset * 2:(e.offset + e.length) * 2].decode("utf-16-le")
            for e in entities
        )
        self.assertEqual(glyphs, "WTB")
        buttons = self.ab._headers_buttons(db.list_headers())
        # Toggle first (green ON by default), then Add Header = blue.
        self.assertEqual(buttons[0][0].text, "Custom Emoji: 🟢 ON")
        self.assertTrue(buttons[0][0].style.bg_success)
        self.assertTrue(buttons[1][0].style.bg_primary)  # Add Header = blue

    def test_headers_fixed_buttons_and_delete_picker(self):
        for i in range(14):
            db.add_header([{"alt": a, "doc_id": 100 + i * 3 + j}
                           for j, a in enumerate("WTB")])
        headers = db.list_headers()
        # Fixed set regardless of header count; no per-header #n buttons.
        self.assertEqual(
            self._datas(self.ab._headers_buttons(headers)),
            ["headertoggle", "headeradd", "headerremove", "menu:settings", "menu:home"],
        )
        # Undo still slots in after a deletion.
        self.assertIn("undoheader:1", self._datas(
            self.ab._headers_buttons(headers, undo_header_id=1)))
        # Picker page 1: 12 #n rows into delheader: + nav + Back to list,
        # WTB entities intact in the picker text too.
        ptext, pentities, pbuttons = self.ab._headers_delete_picker_payload(headers, 0)
        pdatas = self._datas(pbuttons)
        self.assertEqual(sum(d.startswith("delheader:") for d in pdatas), 12)
        self.assertIn("headerremove:page:1", pdatas)
        self.assertIn("menu:headers", pdatas)
        self.assertIn("Page 1 of 2", ptext)
        self.assertEqual(len(pentities), 14 * 3)
        utf16 = ptext.encode("utf-16-le")
        glyphs = "".join(
            utf16[e.offset * 2:(e.offset + e.length) * 2].decode("utf-16-le")
            for e in pentities
        )
        self.assertEqual(glyphs, "WTB" * 14)
        # Page 2: remaining 2 rows.
        _, _, p2 = self.ab._headers_delete_picker_payload(headers, 1)
        self.assertEqual(
            sum(d.startswith("delheader:") for d in self._datas(p2)), 2
        )

        async def _run():
            await _dispatch_callback(self.bot, "headerremove", ADMIN)
            sent = self.bot.edited[-1]
            self.assertIn("Tap a number", sent["text"])
            self.assertTrue(any(
                b.data.decode().startswith("delheader:")
                for row in sent["buttons"] for b in row
                if getattr(b, "data", None)
            ))

        asyncio.run(_run())

    def test_review_card_escapes_html_content(self):
        sent = {}

        class FakeBot:
            async def send_message(self, admin_id, text, buttons=None, parse_mode=None):
                sent.setdefault("text", text)
                sent.setdefault("buttons", buttons)
                sent.setdefault("parse_mode", parse_mode)

        listing = {
            "id": 3, "clean_text": "WTB <b>Steam</b> & codes <script>",
            "raw_text": "", "platform_name": "Steam",
            "supplier_username": "a<b", "supplier_display_name": None,
            "created_at": None,
        }
        asyncio.run(self.ab.send_approval_prompt(FakeBot(), ADMIN, listing))
        self.assertEqual(sent["parse_mode"], "html")
        self.assertIn("&lt;b&gt;Steam&lt;/b&gt; &amp; codes", sent["text"])
        self.assertIn("<blockquote expandable>", sent["text"])
        self.assertNotIn("━", sent["text"])
