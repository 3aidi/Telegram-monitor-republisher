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
