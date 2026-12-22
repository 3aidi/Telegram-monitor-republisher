"""Admin-bot UX reorganization: one Home, Settings, confirmations."""

import asyncio
import os
import unittest

import storage.db as db
from tests._common import _P5FakeBot, _dispatch_callback, _dispatch_message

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
        return [m["text"] for m in self.bot.sent]

    def test_start_is_dashboard_help_is_separate(self):
        async def _run():
            ev = await _dispatch_message(self.bot, "/start", sender_id=ADMIN)
            text = ev.replies[-1]["text"]
            self.assertIn("Home", text)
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
        self.assertIn("⏳ Pending (1)", labels)

        async def _run():
            was = db.is_buyer_asleep()
            await _dispatch_callback(self.bot, "home:sleep", ADMIN)
            self.assertEqual(db.is_buyer_asleep(), not was)
            await _dispatch_callback(self.bot, "home:sleep", ADMIN)
            self.assertEqual(db.is_buyer_asleep(), was)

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
            datas = [b.data.decode() for row in ev.replies[-1]["buttons"]
                     for b in row]
            self.assertIn("menu:home", datas)

        asyncio.run(_run())
