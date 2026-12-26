"""Native chat picker: keyboard shape, parsing, duplicate handling."""

import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from telethon import events
from telethon.tl.types import (
    MessageActionRequestedPeerSentMe,
    MessageService,
    PeerUser,
    RequestedPeerChannel,
    RequestedPeerChat,
    UpdateNewMessage,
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
        action = MessageActionRequestedPeerSentMe(
            button_id=21,
            peers=[RequestedPeerChannel(channel_id=123, title="Shop", username="shop")],
        )
        shared = parse_shared_peer(action)
        self.assertEqual(shared["purpose"], "destination")
        self.assertEqual(shared["title"], "Shop")
        self.assertTrue(shared["is_channel"])
        action2 = MessageActionRequestedPeerSentMe(
            button_id=12, peers=[RequestedPeerChat(chat_id=55, title="Grp")]
        )
        self.assertEqual(parse_shared_peer(action2)["purpose"], "source")
        self.assertEqual(purpose_for_button(31), "main")
        self.assertIsNone(purpose_for_button(99))

    def test_duplicate_destination_message_reactivates(self):
        import admin.chat_picker_ui as ui

        event = MagicMock()
        event.reply = AsyncMock()
        shared = {
            "purpose": "destination", "raw_id": 123, "title": "Shop",
            "username": "shop", "is_channel": True,
        }
        with patch.object(
            ab.db, "find_destination",
            return_value={"id": 1, "chat_id": "@shop", "title": "Shop",
                          "peer_id": -1000000000123, "username": "shop"},
        ), patch.object(ab.db, "add_destination") as add:
            asyncio.run(ui._handle_shared_peer(event, shared))
        # F19: re-picking reactivates/refreshes the SAME row (upsert by
        # canonical identity), it never inserts a duplicate.
        add.assert_called_once()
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

    # -- regression: picks arrive as MessageService, which NewMessage drops --

    def _pick_update(self, button_id=11, sender=4242, peers=None):
        msg = MessageService(
            id=7,
            peer_id=PeerUser(sender),
            date=datetime.now(timezone.utc),
            action=MessageActionRequestedPeerSentMe(
                button_id=button_id,
                peers=peers
                or [RequestedPeerChannel(channel_id=123, title="PROOF PAYMENT")],
            ),
            from_id=PeerUser(sender),
        )
        return UpdateNewMessage(message=msg, pts=1, pts_count=1)

    def _raw_pick_handler(self):
        import admin.wizard as wizard

        handlers = []

        class FakeBot:
            def on(self, builder):
                def deco(fn):
                    handlers.append((builder, fn))
                    return fn

                return deco

        wizard.register(FakeBot(), AsyncMock(return_value=True))
        raw = [fn for b, fn in handlers if isinstance(b, events.Raw)]
        self.assertEqual(len(raw), 1, "picker pick must listen on raw updates")
        return raw[0]

    def test_newmessage_builder_drops_picker_service_message(self):
        # Pins the root cause: if Telethon ever starts delivering these via
        # NewMessage, this fails and the raw handler can be revisited.
        self.assertIsNone(events.NewMessage.build(self._pick_update()))
        self.assertIsNone(events.ChatAction.build(self._pick_update()))

    def test_raw_pick_dispatches_to_shared_peer_handler(self):
        handler = self._raw_pick_handler()
        with patch.object(ab, "ADMIN_USER_ID", 4242), patch.object(
            ab, "_handle_shared_peer", new=AsyncMock()
        ) as handle:
            asyncio.run(handler(self._pick_update()))
        handle.assert_awaited_once()
        shared = handle.await_args.args[1]
        self.assertEqual(shared["purpose"], "source")
        self.assertEqual(shared["title"], "PROOF PAYMENT")

    def test_raw_pick_from_non_admin_ignored(self):
        handler = self._raw_pick_handler()
        with patch.object(ab, "ADMIN_USER_ID", 4242), patch.object(
            ab, "_handle_shared_peer", new=AsyncMock()
        ) as handle:
            asyncio.run(handler(self._pick_update(sender=9999)))
        handle.assert_not_awaited()

    def test_raw_pick_unparseable_replies_error_not_silent(self):
        handler = self._raw_pick_handler()
        sent = []

        async def fake_send(chat_id, text, **kwargs):
            sent.append(text)

        # The fake bot in _raw_pick_handler has no send_message; give the
        # closure bot one by re-registering with a recording bot.
        import admin.wizard as wizard

        handlers = []

        class FakeBot:
            send_message = staticmethod(fake_send)

            def on(self, builder):
                def deco(fn):
                    handlers.append((builder, fn))
                    return fn

                return deco

        wizard.register(FakeBot(), AsyncMock(return_value=True))
        handler = [fn for b, fn in handlers if isinstance(b, events.Raw)][0]
        with patch.object(ab, "ADMIN_USER_ID", 4242), patch.object(
            ab, "_home_keyboard", return_value=None
        ):
            asyncio.run(handler(self._pick_update(button_id=99)))
        self.assertEqual(len(sent), 1)
        self.assertIn("Couldn't read that pick", sent[0])

    def test_raw_pick_handler_failure_replies_error_not_silent(self):
        import admin.wizard as wizard

        sent = []

        async def fake_send(chat_id, text, **kwargs):
            sent.append(text)

        handlers = []

        class FakeBot:
            send_message = staticmethod(fake_send)

            def on(self, builder):
                def deco(fn):
                    handlers.append((builder, fn))
                    return fn

                return deco

        wizard.register(FakeBot(), AsyncMock(return_value=True))
        handler = [fn for b, fn in handlers if isinstance(b, events.Raw)][0]
        with patch.object(ab, "ADMIN_USER_ID", 4242), patch.object(
            ab, "_home_keyboard", return_value=None
        ), patch.object(
            ab, "_handle_shared_peer", new=AsyncMock(side_effect=RuntimeError("db"))
        ):
            asyncio.run(handler(self._pick_update()))
        self.assertEqual(len(sent), 1)
        self.assertIn("Something went wrong", sent[0])

    def test_basic_group_marked_id_has_no_channel_prefix(self):
        import admin.chat_picker_ui as ui

        event = MagicMock()
        event.reply = AsyncMock()
        shared = {
            "purpose": "destination", "raw_id": 55, "title": "Grp",
            "username": None, "is_channel": False,
        }
        with patch.object(ab.db, "list_destinations", return_value=[]), patch.object(
            ab.db, "run_async", new=AsyncMock()
        ) as run_async:
            asyncio.run(ui._handle_shared_peer(event, shared))
        # add_destination called with the plain -55 group id, not -1000000000055.
        self.assertEqual(run_async.await_args_list[0].args[1], "-55")


if __name__ == "__main__":
    unittest.main()
