"""Rich Message tables: builder, button conversion, fallback."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from telethon import Button

import services.rich_messages as rich


class TestRichBuilder(unittest.TestCase):
    def test_table_escapes_cells(self):
        html = rich.table(["Source", "Count"], [["<b>@x</b>", 3]])
        self.assertIn("<table bordered striped>", html)
        self.assertIn("&lt;b&gt;@x&lt;/b&gt;", html)
        self.assertIn("<td>3</td>", html)

    def test_screen_and_details(self):
        html = rich.screen("📊 Status", rich.details("AI", rich.table(["P"], [["Groq"]])))
        self.assertIn("<h2>📊 Status</h2>", html)
        self.assertIn("<details><summary>AI</summary>", html)

    def test_buttons_conversion_keeps_colour_url_callback(self):
        markup = rich.buttons_to_reply_markup(
            [
                [Button.inline("Approve", data="approve:1", style="success")],
                [Button.url("Post ↗", "https://t.me/x/1")],
                [Button.inline("Sold", data="sold:1", style="danger")],
            ]
        )
        kb = markup["inline_keyboard"]
        self.assertEqual(kb[0][0]["callback_data"], "approve:1")
        self.assertEqual(kb[0][0]["style"], "success")
        self.assertEqual(kb[1][0]["url"], "https://t.me/x/1")
        self.assertEqual(kb[2][0]["style"], "danger")

    def test_reply_keyboard_rejected_for_fallback(self):
        self.assertIsNone(
            rich.buttons_to_reply_markup([[Button.text("🏠 Home")]])
        )

    def test_send_without_token_falls_back(self):
        with patch.dict(os.environ, {"BOT_TOKEN": ""}):
            result = asyncio.run(rich.send_rich(1, "<h2>x</h2>", []))
        self.assertIsNone(result)

    def test_send_api_rejection_falls_back(self):
        async def fake_call(method, payload, token=None):
            return None

        with patch.object(rich, "_call", fake_call):
            result = asyncio.run(rich.send_rich(1, "<h2>x</h2>", []))
        self.assertIsNone(result)

    def test_reply_helper_falls_back_to_text(self):
        import admin.ui as ui

        event = MagicMock()
        event.reply = AsyncMock(return_value=MagicMock(id=7))
        with patch.dict(os.environ, {"BOT_TOKEN": ""}):
            sent = asyncio.run(
                ui._reply_rich_or_text(event, "<h2>x</h2>", "plain", buttons=[])
            )
        self.assertEqual(sent, 7)
        event.reply.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()


class TestRichTablePhoneFit(unittest.TestCase):
    """25 Dec screenshot: Published table's last column squeezed off-screen."""

    def test_clip_truncates_long_cells(self):
        self.assertEqual(rich.clip("@PAYMENTS", 14), "@PAYMENTS")
        clipped = rich.clip("@AVeryLongSourceNameHere", 14)
        self.assertLessEqual(len(clipped), 14)
        self.assertTrue(clipped.endswith("…"))
        self.assertEqual(rich.clip(None, 14), "")

    def test_published_table_status_is_ball_only_and_cells_clipped(self):
        import admin.review as review

        html = review._published_rich(
            [
                {
                    "id": 1,
                    "post_number": 1698,
                    "supplier_username": "PAYMENTS",
                    "supplier_display_name": None,
                    "platform_name": "n26",
                    "status": "published",
                },
                {
                    "id": 2,
                    "post_number": 1699,
                    "supplier_username": "AVeryLongSourceNameHere",
                    "supplier_display_name": None,
                    "platform_name": "someplatform",
                    "status": "sold",
                },
            ],
            page=0,
            total=2,
        )
        # No wide status words in cells (title keeps "🟢 Published").
        self.assertNotIn("<td>🟢 Published</td>", html)
        self.assertNotIn("<td>⚪ Sold</td>", html)
        self.assertIn("<td>🟢</td>", html)
        self.assertIn("<td>⚪</td>", html)
        self.assertNotIn("AVeryLongSourceNameHere", html)
        self.assertIn("…", html)


class TestBotOwnMessageNotUnauthorized(unittest.TestCase):
    """25 Dec screenshot: bot replied ACCESS_DENIED to its own rich screen.

    Rich tables are sent via the Bot API (separate session), so the
    Telethon bot client receives its own message as an outgoing
    NewMessage; the wizard catch-all handlers then ran check_admin with
    sender_id == the bot itself.
    """

    def test_outgoing_bot_message_gets_no_access_denied_reply(self):
        import types

        import admin_bot
        from tests._common import _P5FakeBot, _dispatch_wizard

        fake_bot = _P5FakeBot()
        admin_bot.setup_admin_handlers(fake_bot)
        outgoing = types.SimpleNamespace(out=True, id=99, fwd_from=None, action=None)
        event = asyncio.run(
            _dispatch_wizard(
                fake_bot,
                "🟢 Published",
                sender_id=424242,  # the bot itself, not the admin
                message=outgoing,
            )
        )
        self.assertEqual(event.replies, [])
