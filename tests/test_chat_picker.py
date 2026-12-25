"""Native chat picker: keyboard shape, parsing, duplicate handling."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from telethon.tl.types import (
    MessageActionRequestedPeer,
    RequestedPeerChannel,
    RequestedPeerChat,
)

import admin_bot as ab
from services.chat_picker import parse_shared_peer, picker_keyboard, purpose_for_button


class TestChatPicker(unittest.TestCase):
    def test_keyboard_channel_group_manual_cancel(self):
        kb = picker_keyboard("destination")
        texts = [b.text for row in kb.rows for b in row.buttons]
        self.assertEqual(
            texts, ["📢 Choose Channel", "👥 Choose Group", "✍️ Type manually", "❌ Cancel"]
        )
        channel_btn = kb.rows[0].buttons[0]
        rights = channel_btn.type.peer_type.bot_admin_rights
        self.assertTrue(rights.post_messages)
        self.assertTrue(rights.edit_messages)
        self.assertTrue(rights.delete_messages)

    def test_group_picker_no_channel_only_rights(self):
        # post/edit are channel-only; on the group button they made
        # Telegram reject the destination/main keyboard entirely.
        for purpose in ("destination", "main"):
            kb = picker_keyboard(purpose)
            group = kb.rows[0].buttons[1].type.peer_type
            self.assertFalse(group.bot_admin_rights.post_messages)
            self.assertFalse(group.bot_admin_rights.edit_messages)
            self.assertTrue(group.bot_admin_rights.delete_messages)
            self.assertFalse(group.user_admin_rights.post_messages)
            self.assertTrue(group.user_admin_rights.add_admins)

    def test_picker_without_admin_rights_keeps_four_choices(self):
        kb = picker_keyboard("destination", admin_rights=False)
        texts = [b.text for row in kb.rows for b in row.buttons]
        self.assertEqual(len(texts), 4)
        self.assertIsNone(kb.rows[0].buttons[0].type.peer_type.bot_admin_rights)

    def test_source_picker_no_admin_rights(self):
        kb = picker_keyboard("source")
        self.assertIsNone(kb.rows[0].buttons[0].type.peer_type.bot_admin_rights)

    def test_parse_shared_channel_and_group(self):
        action = MessageActionRequestedPeer(
            button_id=21,
            peers=[RequestedPeerChannel(channel_id=123, title="Shop", username="shop")],
        )
        shared = parse_shared_peer(action)
        self.assertEqual(shared["purpose"], "destination")
        self.assertEqual(shared["title"], "Shop")
        self.assertTrue(shared["is_channel"])
        action2 = MessageActionRequestedPeer(
            button_id=12, peers=[RequestedPeerChat(chat_id=55, title="Grp")]
        )
        self.assertEqual(parse_shared_peer(action2)["purpose"], "source")
        self.assertEqual(purpose_for_button(31), "main")
        self.assertIsNone(purpose_for_button(99))

    def test_duplicate_destination_message_no_insert(self):
        import admin.chat_picker_ui as ui

        event = MagicMock()
        event.reply = AsyncMock()
        shared = {
            "purpose": "destination", "raw_id": 123, "title": "Shop",
            "username": "shop", "is_channel": True,
        }
        with patch.object(
            ab.db, "list_destinations",
            return_value=[{"chat_id": "@shop", "title": "Shop"}],
        ), patch.object(ab.db, "add_destination") as add:
            asyncio.run(ui._handle_shared_peer(event, shared))
        add.assert_not_called()
        self.assertIn("Already added", event.reply.await_args.args[0])

    def test_private_source_inaccessible_message(self):
        import admin.chat_picker_ui as ui

        event = MagicMock()
        event.reply = AsyncMock()
        shared = {
            "purpose": "source", "raw_id": 999, "title": "Private",
            "username": None, "is_channel": True,
        }
        with patch.object(ab.db, "list_suppliers", return_value=[]), patch.object(
            ab, "user_client_ref", None
        ), patch.object(ab.db, "add_supplier") as add:
            asyncio.run(ui._handle_shared_peer(event, shared))
        add.assert_not_called()
        self.assertIn("can't access", event.reply.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
