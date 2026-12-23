"""Admin edit-in-place: tapped screens edit instead of delete+send.

Covers the helper contract (edit path, callback answered once,
MessageNotModified swallowed, delete+send fallback, reply-keyboard
exception) plus one end-to-end navigation dispatch.
"""

import asyncio
import os
import unittest

from telethon import Button
from telethon.errors import MessageNotModifiedError

import storage.db as db
from admin.ui import _message_edit_in_place
from tests._common import _P5FakeBot, _P5FakeEvent, _dispatch_callback

EIP_DB = "test_edit_in_place.db"
ADMIN = 777002


class _Client:
    def __init__(self):
        self.sent = []

    async def send_message(self, peer, text, buttons=None, parse_mode=None,
                           formatting_entities=None):
        self.sent.append({"peer": peer, "text": text, "buttons": buttons,
                          "parse_mode": parse_mode,
                          "formatting_entities": formatting_entities})
        msg = type("M", (), {"id": 9001})()
        return msg


def _event(edit_error=None):
    ev = _P5FakeEvent(ADMIN, data="menu:settings", bot=None)
    ev.client = _Client()
    ev.edits = []
    orig_edit = ev.edit

    async def edit(text, buttons=None, parse_mode=None, formatting_entities=None):
        if edit_error is not None:
            raise edit_error
        ev.edits.append({"text": text, "buttons": buttons,
                         "parse_mode": parse_mode,
                         "formatting_entities": formatting_entities})
        return await orig_edit(text, buttons=buttons, parse_mode=parse_mode,
                               formatting_entities=formatting_entities)

    ev.edit = edit
    return ev


class TestEditInPlaceHelper(unittest.TestCase):
    def test_edit_path_used_and_callback_answered(self):
        async def _run():
            ev = _event()
            mid = await _message_edit_in_place(
                ev, "Settings", buttons=[[Button.inline("Home", data="menu:home")]]
            )
            self.assertEqual(mid, ev.message_id)
            self.assertEqual([e["text"] for e in ev.edits], ["Settings"])
            self.assertEqual(ev._deleted, 0)
            self.assertEqual(ev.client.sent, [])
            self.assertEqual(len(ev._answered), 1, "callback answered, no spinner")

        asyncio.run(_run())

    def test_existing_toast_answer_is_not_overwritten(self):
        async def _run():
            ev = _event()
            ev._callback_answered = True
            ev._answered.append(("Paused", False))
            await _message_edit_in_place(ev, "Home")
            self.assertEqual(ev._answered, [("Paused", False)])
            self.assertEqual(len(ev.edits), 1)

        asyncio.run(_run())

    def test_message_not_modified_is_swallowed(self):
        async def _run():
            ev = _event(edit_error=MessageNotModifiedError(request=None))
            mid = await _message_edit_in_place(ev, "Same screen")
            self.assertEqual(mid, ev.message_id)
            self.assertEqual(ev._deleted, 0, "no fallback churn on re-tap")
            self.assertEqual(ev.client.sent, [])
            self.assertEqual(len(ev._answered), 1)

        asyncio.run(_run())

    def test_edit_failure_falls_back_to_delete_and_send(self):
        async def _run():
            ev = _event(edit_error=RuntimeError("message too old"))
            mid = await _message_edit_in_place(ev, "Fresh screen")
            self.assertEqual(mid, 9001, "fallback send id is the new anchor")
            self.assertEqual(ev._deleted, 1)
            self.assertEqual([m["text"] for m in ev.client.sent], ["Fresh screen"])
            self.assertEqual(len(ev._answered), 1)

        asyncio.run(_run())

    def test_reply_keyboard_buttons_skip_edit(self):
        async def _run():
            ev = _event()
            mid = await _message_edit_in_place(
                ev, "With reply keyboard",
                buttons=[[Button.text("🏠 Home", resize=True)]],
            )
            self.assertEqual(mid, 9001)
            self.assertEqual(ev.edits, [], "reply keyboard cannot be edited in")
            self.assertEqual(ev._deleted, 1)
            self.assertEqual(len(ev.client.sent), 1)

        asyncio.run(_run())

    def test_formatting_entities_passed_to_edit(self):
        async def _run():
            ev = _event()
            entities = [object()]
            await _message_edit_in_place(ev, "WTB", formatting_entities=entities)
            self.assertEqual(ev.edits[0]["formatting_entities"], entities)
            self.assertEqual(ev.client.sent, [])

        asyncio.run(_run())


class TestEditInPlaceNavigation(unittest.TestCase):
    def setUp(self):
        if os.path.exists(EIP_DB):
            os.remove(EIP_DB)
        db.init_db(EIP_DB)
        db.DEFAULT_DB_PATH = EIP_DB
        import admin_bot

        self.ab = admin_bot
        self._old_admin = admin_bot.ADMIN_USER_ID
        admin_bot.ADMIN_USER_ID = ADMIN
        self.bot = _P5FakeBot()
        admin_bot.setup_admin_handlers(self.bot)

    def tearDown(self):
        self.ab.ADMIN_USER_ID = self._old_admin
        if os.path.exists(EIP_DB):
            os.remove(EIP_DB)

    def test_settings_navigation_edits_and_answers_once(self):
        async def _run():
            ev = await _dispatch_callback(self.bot, "menu:settings", ADMIN)
            self.assertEqual(len(self.bot.edited), 1)
            self.assertEqual(self.bot.sent, [])
            self.assertEqual(ev._deleted, 0)
            self.assertEqual(len(ev._answered), 1)

        asyncio.run(_run())

    def test_home_toast_preserved_and_single_answer(self):
        async def _run():
            ev = await _dispatch_callback(self.bot, "menu:home", ADMIN)
            self.assertEqual(len(self.bot.edited), 1)
            self.assertEqual(self.bot.sent, [])
            self.assertEqual(len(ev._answered), 1)
            self.assertIn("Home", ev.answers[0])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
