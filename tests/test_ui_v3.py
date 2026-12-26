"""Admin UI v3/v3b (live): 8/page, links in tables, compact grids, Manage lists."""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import admin.destinations_ui as dest_ui
import admin.review as review
import admin_bot as ab
import services.rich_messages as rich


def _pub(i):
    return {
        "id": i, "post_number": 1700 + i, "supplier_username": "PAYMENTS",
        "supplier_display_name": None, "supplier_channel_id": -100123,
        "source_message_id": 50 + i, "published_message_id": 900 + i,
        "platform_name": "n26", "status": "published",
        "created_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
    }


def _skip(i):
    return {
        "skip_id": 1600 + i, "listing_id": i + 1, "reason": "duplicate_listing",
        "channel_username": "kycsupplier", "display_name": None,
        "message_id": 70 + i, "platform_name": "wise",
        "timestamp": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
    }


class TestUiV3(unittest.TestCase):
    def test_list_page_size_is_8(self):
        self.assertEqual(ab._LIST_PAGE_SIZE, 8)
        _, _, pages, _, _ = ab._page_window(17, 0, page_size=ab._LIST_PAGE_SIZE)
        self.assertEqual(pages, 3)

    def test_published_table_links_no_source_no_ball(self):
        with patch.object(ab, "DEST_CHANNEL", "@mychannel", create=True), \
                patch.object(ab, "get_dest_channel", return_value="@mychannel", create=True):
            html = review._published_rich([_pub(1)], page=0, total=1)
        self.assertIn("<th>#</th><th>Buyer</th><th>Platform</th><th>Age</th>", html)
        self.assertIn('<a href="https://t.me/PAYMENTS/51">', html)
        self.assertNotIn("Source", html)
        self.assertNotIn("🟢", html)
        self.assertIn("<td>2h</td>", html)

    def test_published_sold_grid_4_per_row(self):
        _, buttons = review._published_digest([_pub(i) for i in range(8)], 0, 8)
        grid = buttons[:2]
        self.assertEqual([len(r) for r in grid], [4, 4])
        labels = [b.text for r in grid for b in r]
        self.assertEqual(labels[0], "#1700")
        self.assertTrue(all("↗" not in x for x in labels))
        datas = [(b.data if hasattr(b, "data") else b.type.data).decode()
                 for r in grid for b in r]
        self.assertEqual(datas[0], "sold:0")

    def test_skipped_no_reason_no_source(self):
        html = review._skipped_rich([_skip(1)], page=0, total=1)
        self.assertIn("<th>#</th><th>Platform</th><th>Age</th>", html)
        self.assertNotIn("duplicate", html)
        self.assertNotIn(">kycsupplier<", html)  # only inside link URL
        self.assertIn('<a href="https://t.me/kycsupplier/71">#1601</a>', html)
        text, buttons = review._skipped_digest([_skip(i) for i in range(8)], 0, 8)
        self.assertNotIn("duplicate", text)
        self.assertEqual([len(r) for r in buttons[:2]], [4, 4])

    def test_sources_nav_only_and_manage_list(self):
        suppliers = [
            {"id": 1, "channel_username": "PAYMENTS", "display_name": None,
             "active": 1, "channel_id": -1001},
            {"id": 2, "channel_username": "old", "display_name": None,
             "active": 0, "channel_id": -1002},
        ]
        labels = [b.text for r in dest_ui._sources_buttons(suppliers) for b in r]
        self.assertEqual(labels, ["⚙️ Manage Sources", "➕ Add Source", "🏠 Home"])
        manage = [b.text for r in dest_ui._sources_manage_buttons(suppliers) for b in r]
        self.assertIn("@old (paused)", manage)
        with patch.object(ab.db, "get_today_stats",
                          return_value={"supplier_breakdown": [{"id": 1, "processed": 42}]}):
            html = dest_ui._sources_rich(suppliers)
        self.assertIn('<a href="https://t.me/PAYMENTS">', html)
        self.assertIn("(paused)", html)
        self.assertIn("<td>42</td>", html)
        self.assertNotIn("🟢", html)

    def test_destinations_nav_only_and_manage(self):
        dests = [{"id": 1, "chat_id": "@chan", "title": "Main", "active": 1}]
        labels = [b.text for r in dest_ui._destinations_buttons(dests) for b in r]
        self.assertEqual(labels, ["⚙️ Manage Destinations", "➕ Add Destination", "📊 Destination Health", "🔍 Auto-Discover: 🟢 ON", "🏠 Home"])
        manage = [b.text for r in dest_ui._destinations_manage_buttons(dests) for b in r]
        self.assertIn("🟢 Main", manage)

    def test_status_no_ai_providers_health_kept(self):
        stats = {
            "published": 1, "pending": 2, "total_skipped": 3,
            "total_processed": 6, "active_suppliers": 4,
            "supplier_breakdown": [], "skip_reasons": {},
        }
        with patch.object(ab.db, "get_today_stats", return_value=stats), \
                patch.object(ab.db, "get_destination_health",
                             return_value=[{"id": 1, "chat_id": "@c", "title": "Main",
                                            "active": 1}]), \
                patch.object(ab.db, "is_paused", return_value=False):
            html = dest_ui._status_rich()
        self.assertNotIn("AI Providers", html)
        self.assertIn("Destination Health", html)

    def test_home_rich_table_and_emoji_free_buttons(self):
        stats = {"published": 42, "pending": 3, "total_skipped": 18}
        with patch.object(ab.db, "get_today_stats", return_value=stats), \
                patch.object(ab.db, "is_paused", return_value=False), \
                patch.object(ab.db, "is_buyer_asleep", return_value=False), \
                patch.object(ab.db, "count_pending_listings", return_value=3):
            html = dest_ui._home_rich()
            kb = dest_ui._home_inline_keyboard()
        self.assertIn("Hi Mahmoud", html)
        self.assertIn("<table bordered striped>", html)
        self.assertIn("<td>42</td>", html)
        labels = [b.text for r in kb for b in r]
        self.assertEqual(labels[0], "🟡 Pending (3)")
        self.assertIn("🟢 Published", labels)
        self.assertIn("🔴 Skipped", labels)
        self.assertNotIn("💤 Sleep", labels)

    def test_link_cell_escapes_and_plain_without_url(self):
        html = rich.table(["A"], [[rich.link("<x>", "https://t.me/a?b=1&c=2")],
                                   [rich.link("plain", None)]])
        self.assertIn('<a href="https://t.me/a?b=1&amp;c=2">&lt;x&gt;</a>', html)
        self.assertIn("<td>plain</td>", html)


if __name__ == "__main__":
    unittest.main()
