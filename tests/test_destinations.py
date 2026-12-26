"""Tests: TestDestinationsForwarding (split from test_system.py, asserts unchanged)."""

from tests._common import *  # noqa: F401,F403


class TestDestinationsForwarding(unittest.TestCase):
    """DEST-1: destination forwards are queued ONLY on successful publication and
    drained independently of the main-channel publish path."""

    def setUp(self):
        self.db_path = os.path.join(
            tempfile.gettempdir(), f"test_destinations_{os.getpid()}.db"
        )
        if os.path.exists(self.db_path):
            os.remove(self.db_path)
        db.init_db(self.db_path)

    def tearDown(self):
        for _ in range(3):
            try:
                os.remove(self.db_path)
                return
            except OSError:
                time.sleep(0.05)

    _fresh_db = staticmethod(fresh_db)

    def _sql(self, forwarding_id: int, db_path=None):
        return query_forwarding_row(forwarding_id, db_path or self.db_path)

    def _attempt(self, dest_id, status, error=None, retry_count=0):
        """Insert one concluded forward attempt for a specific destination.

        queue_forwarding() deliberately fans out to every active destination and
        returns a count, so health fixtures are written straight to the table.
        """
        now = datetime.now(timezone.utc).isoformat()
        # NB: `with sqlite3.connect(...)` commits but does NOT close, which locks
        # the temp DB file and breaks the next test's setUp.
        conn = sqlite3.connect(self.db_path)
        try:
            nxt = conn.execute(
                "SELECT COALESCE(MAX(id), 0) + 1 FROM forwardings"
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO forwardings
                    (listing_id, published_chat_id, published_message_id,
                     destination_id, status, error, retry_count,
                     created_at, updated_at)
                VALUES (1, '@dest', ?, ?, ?, ?, ?, ?, ?)
                """,
                (nxt, dest_id, status, error, retry_count, now, now),
            )
            conn.commit()
        finally:
            conn.close()
        return nxt

    def test_destination_health_classifies_dead_and_flapping(self):
        """DEST-HEALTH: dead/flapping/healthy must be told apart correctly.

        The admin had no way to see that several destination groups were banned
        until the log filled with forward warnings, so health is derived from
        real attempt history. A destination is only 'dead' once it has a real
        sample AND has stopped succeeding entirely - one bad post must never
        condemn a working group.
        """
        healthy = db.add_destination("@healthy", "Healthy", db_path=self.db_path)
        dead = db.add_destination("@dead", "Dead", db_path=self.db_path)
        flappy = db.add_destination("@flappy", "Flappy", db_path=self.db_path)
        never = db.add_destination("@never", "Never Used", db_path=self.db_path)

        for _ in range(8):
            self._attempt(healthy, "forwarded")
        for _ in range(6):
            self._attempt(dead, "failed", "You're banned from sending messages")
        # Succeeds, then fails repeatedly: flapping, not dead.
        for _ in range(3):
            self._attempt(flappy, "forwarded")
        for _ in range(4):
            self._attempt(flappy, "failed", "The specified message ID is invalid")
        rows = {r["id"]: r for r in db.get_destination_health(db_path=self.db_path)}

        h = rows[healthy]
        self.assertEqual(h["successes"], 8)
        self.assertEqual(h["failures"], 0)
        self.assertEqual(h["fail_pct"], 0.0)
        self.assertFalse(h["is_dead"])
        self.assertFalse(h["is_flapping"])

        d = rows[dead]
        self.assertEqual(d["successes"], 0)
        self.assertEqual(d["failures"], 6)
        self.assertEqual(d["consecutive_failures"], 6)
        self.assertTrue(d["is_dead"])
        self.assertIn("banned", d["last_error"])
        self.assertIsNone(d["last_success_at"])

        f = rows[flappy]
        self.assertEqual(f["successes"], 3)
        self.assertEqual(f["consecutive_failures"], 4)
        self.assertTrue(f["is_flapping"])
        self.assertFalse(f["is_dead"])

        n = rows[never]
        self.assertEqual(n["attempts"], 0)
        self.assertFalse(n["is_dead"])
        self.assertFalse(n["is_flapping"])

        # Every configured destination is represented, including unused ones.
        self.assertEqual(set(rows), {healthy, dead, flappy, never})

    def test_destination_health_ignores_failures_outside_window(self):
        """A destination that recovered must read healthy again.

        The window is the most recent N ATTEMPTS, so a run of clean forwards has
        to push the old failures out of it before the destination stops being
        reported as broken.
        """
        from storage.db import DESTINATION_HEALTH_WINDOW

        dest = db.add_destination("@recovered", "Recovered", db_path=self.db_path)
        for _ in range(DESTINATION_HEALTH_WINDOW + 10):
            self._attempt(dest, "failed", "transient")
        for _ in range(DESTINATION_HEALTH_WINDOW):
            self._attempt(dest, "forwarded")

        row = {r["id"]: r for r in db.get_destination_health(db_path=self.db_path)}[dest]
        self.assertEqual(row["failures"], 0)
        self.assertEqual(row["successes"], DESTINATION_HEALTH_WINDOW)
        self.assertEqual(row["attempts"], DESTINATION_HEALTH_WINDOW)
        self.assertEqual(row["fail_pct"], 0.0)
        self.assertFalse(row["is_dead"])
        self.assertFalse(row["is_flapping"])

    def test_destination_health_does_not_condemn_throttled_destination(self):
        """DEST-2: a FloodWait is the ACCOUNT's fault, not the group's.

        Deferral leaves rows pending. If pending counted as failure, a healthy
        group slowed down by Telegram would be reported banned and the admin
        would delete a destination that still delivers.
        """
        dest = db.add_destination("@throttled_but_fine", "Fine", db_path=self.db_path)
        for _ in range(4):
            self._attempt(dest, "forwarded")
        for _ in range(20):
            self._attempt(dest, "pending", "throttled: FloodWait 900s")

        row = {r["id"]: r for r in db.get_destination_health(db_path=self.db_path)}[dest]
        self.assertEqual(row["failures"], 0, "unresolved rows are not failures")
        self.assertEqual(row["attempts"], 4)
        self.assertEqual(row["successes"], 4)
        self.assertEqual(row["deferred"], 20)
        self.assertEqual(row["fail_pct"], 0.0)
        self.assertTrue(row["is_throttled"])
        self.assertFalse(row["is_dead"], "a rate-limited group is not a dead group")
        self.assertFalse(row["is_flapping"])

    def test_defer_forwarding_does_not_consume_retry_budget(self):
        """DEST-2: a FloodWait must never spend one of the 8 real retries.

        Charging throttling against FORWARD_MAX_RETRIES is what marked healthy
        destinations dead after 8 throttled attempts; every later post then
        re-queued the same doomed row.
        """
        from storage.db import FORWARD_MAX_RETRIES

        dest = db.add_destination("@throttled", "Throttled", db_path=self.db_path)
        fwd_id = self._attempt(dest, "pending")

        for _ in range(FORWARD_MAX_RETRIES + 3):
            db.defer_forwarding(
                fwd_id, "throttled: FloodWait 900s", 900, db_path=self.db_path
            )

        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            "SELECT status, retry_count, error, retry_at FROM forwardings WHERE id=?",
            (fwd_id,),
        ).fetchone()
        conn.close()
        self.assertEqual(row[0], "pending", "row must stay pending, not failed")
        self.assertEqual(row[1], 0, "throttling must not consume the retry budget")
        self.assertIn("FloodWait", row[2])
        self.assertIsNotNone(row[3], "row must be deferred, not retried immediately")
        self.assertIsNotNone(dest)

    def test_defer_forwarding_retry_at_is_in_the_future(self):
        dest = db.add_destination("@d2", "D2", db_path=self.db_path)
        fwd_id = self._attempt(dest, "pending")
        before = datetime.now(timezone.utc)
        db.defer_forwarding(fwd_id, "throttled", 300, db_path=self.db_path)
        conn = sqlite3.connect(self.db_path)
        retry_at = conn.execute(
            "SELECT retry_at FROM forwardings WHERE id=?", (fwd_id,)
        ).fetchone()[0]
        conn.close()
        parsed = datetime.fromisoformat(retry_at)
        self.assertGreater(parsed, before)
        self.assertLessEqual(parsed, before + timedelta(seconds=320))
        self.assertIsNotNone(dest)

    def test_terminal_error_is_dead_on_first_failure_waiting_is_yellow(self):
        invalid = db.add_destination("-5409819508", "Old Group", db_path=self.db_path)
        banned = db.add_destination("@banned1", "Banned", db_path=self.db_path)
        waiting = db.add_destination("@waiting1", "Waiting", db_path=self.db_path)
        self._attempt(invalid, "failed", "An invalid Peer was used")
        self._attempt(banned, "failed", "You can't write in this chat")
        self._attempt(waiting, "pending", "could not be verified")
        rows = {r["id"]: r for r in db.get_destination_health(db_path=self.db_path)}
        self.assertTrue(rows[invalid]["is_dead"])
        self.assertTrue(rows[banned]["is_dead"])
        self.assertFalse(rows[waiting]["is_dead"])
        self.assertTrue(rows[waiting]["is_waiting"])
        from core.runtime import format_destination_health_report
        text = format_destination_health_report(list(rows.values()))
        self.assertIn("🟢 0 OK · 🔴 2 dead · 🟡 1 waiting", text)
        self.assertIn("1. Old Group", text)
        self.assertIn("• Waiting", text)
        self.assertNotIn("invalid Peer", text)

    def test_destination_health_report_names_failed_destinations(self):
        """The admin DM must name the dead groups and their @usernames."""
        import main as main_mod

        db.add_destination("@bannedgroup", "Banned Group", db_path=self.db_path)
        rows = [
            {
                "id": 1,
                "chat_id": "@bannedgroup",
                "title": "Banned Group",
                "active": 1,
                "attempts": 9,
                "successes": 0,
                "failures": 9,
                "fail_pct": 100.0,
                "consecutive_failures": 9,
                "last_success_at": None,
                "last_error": "You're banned from sending messages in supergroups/channels (caused by ForwardMessagesRequest)",
                "is_dead": True,
                "is_flapping": False,
            },
            {
                "id": 2,
                "chat_id": "-100123456",
                "title": "Fine",
                "active": 1,
                "attempts": 10,
                "successes": 10,
                "failures": 0,
                "fail_pct": 0.0,
                "consecutive_failures": 0,
                "last_success_at": "2026-09-26T13:00:00+00:00",
                "last_error": None,
                "is_dead": False,
                "is_flapping": False,
            },
        ]
        from core.runtime import format_destination_health_report
        text = format_destination_health_report(rows)
        self.assertIn("Banned Group", text)
        self.assertIn("🔴 1 dead", text)
        self.assertNotIn("Fine", text)
        # An all-healthy board must not DM the admin at all.
        self.assertEqual(format_destination_health_report(rows[1:]), "")

    def test_destination_health_report_includes_numeric_ids(self):
        from core.runtime import format_destination_health_report

        rows = [
            {
                "id": 3,
                "chat_id": "-1003885053436",
                "title": "chat -1003885053436",
                "active": 1,
                "attempts": 90,
                "successes": 0,
                "failures": 90,
                "fail_pct": 100.0,
                "consecutive_failures": 90,
                "last_success_at": None,
                "last_error": "The channel specified is private and you lack permission to access it",
                "is_dead": True,
                "is_flapping": False,
            }
        ]
        text = format_destination_health_report(rows)
        self.assertIn("-1003885053436", text)
        self.assertIn("🔴 1 dead", text)

    def test_destination_icon_and_label_show_health(self):
        """The Destinations list must make an undelivering group visible."""
        import admin_bot  # noqa: F401
        from admin.destinations_ui import _destination_health_note, _destination_icon

        base = {"id": 1, "chat_id": "@g", "title": "G", "active": 1}
        self.assertEqual(_destination_icon(base), "🟢")
        self.assertEqual(_destination_health_note(base), "")

        dead = dict(base, is_dead=True, is_flapping=False, failures=9, attempts=9, fail_pct=100.0)
        self.assertEqual(_destination_icon(dead), "🔴")
        self.assertIn("not delivering", _destination_health_note(dead))

        flap = dict(base, is_dead=False, is_flapping=True, fail_pct=40.0)
        self.assertEqual(_destination_icon(flap), "🟡")
        self.assertIn("40%", _destination_health_note(flap))

        off = dict(base, active=0, is_dead=True)
        self.assertEqual(_destination_icon(off), "🔴")
        self.assertIn("disabled", _destination_health_note(off))

    def test_destination_open_url_only_for_public_usernames(self):
        """t.me links are built from @handles only — never from internal ids."""
        from core.runtime import destination_open_url, destination_username

        self.assertEqual(destination_username("@otc_market_binance"),
                         "otc_market_binance")
        self.assertEqual(
            destination_open_url("@otc_market_binance"),
            "https://t.me/otc_market_binance",
        )
        # A private supergroup/channel id is an internal identifier: no public
        # URL exists, so nothing may be invented for it.
        for private in ("-1001234567890", -1001234567890, "1001234567890", ""):
            self.assertIsNone(destination_open_url(private))
            self.assertEqual(destination_username(private), "")
        # Handles that could never have been stored must not become dead links.
        for bad in ("@", "@has space", "@bad/handle", None, "https://t.me/x"):
            self.assertIsNone(destination_open_url(bad))

    def test_destination_id_line_links_usernames_and_leaves_ids_plain(self):
        """The detail screen's ID line: clickable handle, plain numeric id."""
        import admin_bot  # noqa: F401
        from admin.destinations_ui import _destination_id_line
        from telethon.extensions.markdown import parse

        line = _destination_id_line("@otc_market_binance")
        self.assertNotIn("`", line, "an identifier must never be a code span")
        text, entities = parse(line, None)
        urls = [e.url for e in entities if type(e).__name__ == "MessageEntityTextUrl"]
        self.assertEqual(urls, ["https://t.me/otc_market_binance"])
        # The link must cover exactly the username, and nothing else.
        entity = [e for e in entities if type(e).__name__ == "MessageEntityTextUrl"][0]
        self.assertEqual(text[entity.offset:entity.offset + entity.length],
                         "@otc_market_binance")

        numeric = _destination_id_line("-1001234567890")
        self.assertEqual(numeric, "ID: -1001234567890")
        self.assertEqual(parse(numeric, None)[1], [],
                         "a numeric id must not be a clickable link")
        # A missing reference drops the line instead of rendering "ID: None".
        self.assertEqual(_destination_id_line(None), "")
        self.assertEqual(_destination_id_line(""), "")

    def test_destinations_list_rows_are_management_only(self):
        """The list keeps one 'dest:<id>' management button per row, no t.me link.

        The chat's t.me link belongs to the detail screen the row opens, not to
        the list itself, so each list row stays a single predictable tap target.
        """
        import admin_bot

        public = {"id": 1, "title": "OTC_Market_Binance",
                  "chat_id": "@otc_market_binance", "active": 1}
        private = {"id": 2, "title": "Private Group",
                   "chat_id": "-1001234567890", "active": 1}
        rows = admin_bot._destinations_manage_buttons([public, private], 0)

        for row, expected in ((rows[0], "dest:1"), (rows[1], "dest:2")):
            self.assertEqual(len(row), 1, "a list row is one management button")
            self.assertEqual(row[0].data.decode(), expected)
            self.assertIsNone(getattr(row[0], "url", None),
                              "the list must not render a URL button")
        self.assertNotIn("Open Chat", rows[0][0].text)

    def test_edit_destination_menu_open_chat_row_and_untouched_callbacks(self):
        """Public destinations get an Open Chat row; all management callbacks stay."""
        import asyncio

        import admin_bot

        async def render(d):
            sent = {}

            class FakeClient:
                async def send_message(self, chat, text, buttons=None, parse_mode=None):
                    sent["text"] = text
                    sent["buttons"] = buttons

            class FakeEvent:
                client = FakeClient()

                async def delete(self):
                    return None

            await admin_bot._edit_destination_menu(FakeEvent(), d)
            return sent

        base = {"id": 7, "title": "OTC_Market_Binance", "active": 1}
        public = dict(base, chat_id="@otc_market_binance")
        out = asyncio.run(render(public))
        self.assertEqual(out["text"].splitlines()[:3],
                         ["🟢 **OTC\\_Market\\_Binance**", "Status: Active",
                          "ID: [@otc_market_binance](https://t.me/otc_market_binance)"])
        rows = out["buttons"]
        self.assertEqual(rows[0][0].text, "Open Chat")
        self.assertEqual(rows[0][0].url, "https://t.me/otc_market_binance")
        # Pause/Resume, Sync, Delete and Back keep their exact callback
        # data. Sync Accounts shows for public destinations too (they join
        # by @username — hiding it there hid it where it works best).
        cbs = [b.data.decode() for r in rows for b in r
               if getattr(b, "data", None) is not None]
        self.assertEqual(
            cbs, ["desttoggle:7", "destjoin:7", "destdel:7", "menu:destinations"]
        )
        # Open+Pause share row 1; Sync, Delete (red) and Back follow.
        self.assertEqual(rows[0][1].text, "Pause")
        self.assertEqual([r[0].text for r in rows[1:]],
                         ["🚀 Sync Accounts", "Delete Permanently", "⬅️ Back"])
        self.assertTrue(rows[2][0].style.bg_danger)

        # Private destination: no link row, plain numeric ID, same callbacks.
        out = asyncio.run(render(dict(base, chat_id="-1001234567890", active=0)))
        self.assertIn("ID: -1001234567890", out["text"])
        self.assertEqual(out["text"].splitlines()[1], "Status: Disabled")
        self.assertNotIn("t.me", out["text"])
        self.assertEqual([b.url for r in out["buttons"] for b in r
                          if getattr(b, "url", None)], [],
                         "a private destination must not be given a t.me link")
        cbs = [b.data.decode() for r in out["buttons"] for b in r
               if getattr(b, "data", None) is not None]
        self.assertEqual(cbs, ["desttoggle:7", "destlink:7", "destjoin:7", "destdel:7", "menu:destinations"])
        self.assertEqual(out["buttons"][0][0].text, "Resume")

    def test_destination_health_report_links_usernames_not_numeric_ids(self):
        """The health DM links a public handle and leaves a private id plain."""
        import main as main_mod

        dead = {
            "id": 1, "chat_id": "@bannedgroup", "title": "B", "active": 1,
            "attempts": 9, "successes": 0, "failures": 9, "fail_pct": 100.0,
            "consecutive_failures": 9, "last_success_at": None,
            "last_error": "You're banned from sending messages in supergroups",
            "is_dead": True, "is_flapping": False,
        }
        from core.runtime import format_destination_health_report
        private = dict(dead, id=2, chat_id="-1003885053436", failures=3, attempts=9)
        private["title"] = "chat -1003885053436"
        text = format_destination_health_report([dead, private])
        self.assertIn("1. B", text)
        self.assertIn("id -1003885053436", text)
        self.assertNotIn("<code>", text, "identifiers must not be code spans")

    def test_destination_health_report_caps_large_dead_lists(self):
        """When 100 failed channels are reported, output is safely capped under 4000 chars."""
        from core.runtime import format_destination_health_report

        rows = [
            {
                "id": i,
                "chat_id": f"@failed_channel_{i}",
                "title": f"Failed {i}",
                "active": 1,
                "attempts": 20,
                "successes": 0,
                "failures": 20,
                "fail_pct": 100.0,
                "consecutive_failures": 20,
                "last_success_at": None,
                "last_error": "ChatAdminRequiredError: You need admin rights to post messages",
                "is_dead": True,
                "is_flapping": False,
            }
            for i in range(1, 101)
        ]
        text = format_destination_health_report(rows)
        self.assertIn("🔴 100 dead", text)
        self.assertIn("…+85 more", text)
        self.assertLess(len(text), 4000, "Must be under Telegram 4096 character limit")

    def test_destination_health_dm_is_throttled_to_once_a_day(self):
        """A permanently banned group must not DM the admin every hour."""
        import asyncio
        import os as _os

        import main as main_mod

        dead = {
            "id": 1,
            "chat_id": "@banned",
            "title": "Banned",
            "active": 1,
            "attempts": 10,
            "successes": 0,
            "failures": 10,
            "deferred": 0,
            "fail_pct": 100.0,
            "consecutive_failures": 10,
            "last_success_at": None,
            "last_error": "You're banned from sending messages in supergroups/channels",
            "is_dead": True,
            "is_flapping": False,
            "is_throttled": False,
        }

        class _FakeBot:
            def __init__(self):
                self.sent = []

            async def send_message(self, chat, text, **kw):
                self.sent.append(text)
                return object()

        bot = _FakeBot()
        old_id = main_mod.ADMIN_USER_ID
        old_last = main_mod._LAST_DEST_HEALTH_REPORT
        old_env = _os.environ.get("ADMIN_ID")
        main_mod.ADMIN_USER_ID = 5883701139
        _os.environ.pop("ADMIN_ID", None)
        main_mod._LAST_DEST_HEALTH_REPORT = 0.0
        try:
            with mock.patch.object(
                main_mod.db, "get_destination_health", return_value=[dead]
            ):
                asyncio.run(main_mod._report_destination_health(bot))
                self.assertEqual(len(bot.sent), 1, "first unhealthy check reports at once")
                self.assertIn("Banned", bot.sent[0])

                # The hourly health loop keeps running; it must not re-DM.
                for _ in range(3):
                    asyncio.run(main_mod._report_destination_health(bot))
                self.assertEqual(len(bot.sent), 1, "must be throttled to once a day")

                # Once the window passes it reports again.
                from pipeline.health import DEST_HEALTH_REPORT_SECONDS
                main_mod._LAST_DEST_HEALTH_REPORT = (
                    main_mod._LAST_DEST_HEALTH_REPORT
                    - DEST_HEALTH_REPORT_SECONDS
                    - 1
                )
                asyncio.run(main_mod._report_destination_health(bot))
                self.assertEqual(len(bot.sent), 2, "reports again after a day")
        finally:
            main_mod.ADMIN_USER_ID = old_id
            main_mod._LAST_DEST_HEALTH_REPORT = old_last
            if old_env is not None:
                _os.environ["ADMIN_ID"] = old_env

    def test_destination_health_dm_stays_quiet_when_all_healthy(self):
        """No news is not worth a DM: a clean board sends nothing."""
        import asyncio
        import os as _os

        import main as main_mod

        healthy = {
            "id": 1,
            "chat_id": "@fine",
            "title": "Fine",
            "active": 1,
            "attempts": 20,
            "successes": 20,
            "failures": 0,
            "deferred": 0,
            "fail_pct": 0.0,
            "consecutive_failures": 0,
            "last_success_at": "2026-09-26T13:00:00+00:00",
            "last_error": None,
            "is_dead": False,
            "is_flapping": False,
            "is_throttled": False,
        }

        class _FakeBot:
            def __init__(self):
                self.sent = []

            async def send_message(self, chat, text, **kw):
                self.sent.append(text)
                return object()

        bot = _FakeBot()
        old_id = main_mod.ADMIN_USER_ID
        old_last = main_mod._LAST_DEST_HEALTH_REPORT
        old_env = _os.environ.get("ADMIN_ID")
        main_mod.ADMIN_USER_ID = 5883701139
        _os.environ.pop("ADMIN_ID", None)
        main_mod._LAST_DEST_HEALTH_REPORT = 0.0
        try:
            with mock.patch.object(
                main_mod.db, "get_destination_health", return_value=[healthy]
            ):
                asyncio.run(main_mod._report_destination_health(bot))
            self.assertEqual(bot.sent, [])
            self.assertEqual(
                main_mod._LAST_DEST_HEALTH_REPORT, 0.0,
                "a quiet board must not consume the daily report slot",
            )
        finally:
            main_mod.ADMIN_USER_ID = old_id
            main_mod._LAST_DEST_HEALTH_REPORT = old_last
            if old_env is not None:
                _os.environ["ADMIN_ID"] = old_env

    def test_admin_chat_id_uses_the_variable_this_deployment_sets(self):
        """An alert resolving to None is an alert that is silently dropped.

        Production sets ADMIN_USER_ID; the alert paths read ADMIN_ID, so a
        spelled-wrong variable name disables the safety net with no error.
        """
        import os as _os

        import main as main_mod
        from pipeline.health import _admin_chat_id

        old_id = main_mod.ADMIN_USER_ID
        old_alias = _os.environ.pop("ADMIN_ID", None)
        old_alias2 = _os.environ.pop("ADMIN_CHAT_ID", None)
        try:
            main_mod.ADMIN_USER_ID = 0
            _os.environ.pop("ADMIN_ID", None)
            _os.environ.pop("ADMIN_CHAT_ID", None)
            self.assertIsNone(_admin_chat_id(), "no admin configured")

            main_mod.ADMIN_USER_ID = 5883701139
            self.assertEqual(_admin_chat_id(), 5883701139)

            # Aliases still work for deployments that use them.
            main_mod.ADMIN_USER_ID = 0
            _os.environ["ADMIN_ID"] = "111"
            self.assertEqual(_admin_chat_id(), 111)
            _os.environ["ADMIN_ID"] = "not-a-number"
            self.assertIsNone(_admin_chat_id(), "garbage must not raise")
        finally:
            main_mod.ADMIN_USER_ID = old_id
            _os.environ.pop("ADMIN_ID", None)
            _os.environ.pop("ADMIN_CHAT_ID", None)
            if old_alias is not None:
                _os.environ["ADMIN_ID"] = old_alias
            if old_alias2 is not None:
                _os.environ["ADMIN_CHAT_ID"] = old_alias2

    def test_destination_health_dm_without_bot_client_is_a_noop(self):
        """The monitor must still run when the admin bot is not configured."""
        import asyncio

        import main as main_mod

        asyncio.run(main_mod._report_destination_health(None))  # must not raise

    def test_add_and_list_destinations(self):
        a = db.add_destination(-100111, "Team Buyers", db_path=self.db_path)
        b = db.add_destination("@mygroup", "My Group", db_path=self.db_path)
        c = db.add_destination(-100333, active=False, db_path=self.db_path)

        rows = db.list_destinations(active_only=False, db_path=self.db_path)
        self.assertEqual([r["id"] for r in rows], [a, b, c])
        self.assertEqual(rows[0]["chat_id"], "-100111")
        self.assertEqual(rows[1]["chat_id"], "@mygroup")
        self.assertEqual([r["active"] for r in rows], [1, 1, 0])

        active = db.list_destinations(active_only=True, db_path=self.db_path)
        self.assertEqual([r["id"] for r in active], [a, b])

        got = db.get_destination_by_id(c, db_path=self.db_path)
        self.assertIsNotNone(got)
        self.assertEqual(got["chat_id"], "-100333")

    def test_add_destination_rejects_invalid_reference(self):
        for bad in ("", "   ", "not a peer", "a#b", "-abc", "bad username!"):
            with self.assertRaises(ValueError):
                db.add_destination(bad, db_path=self.db_path)
        self.assertEqual(db.list_destinations(active_only=False, db_path=self.db_path), [])

    def test_upsert_reactivates_and_renames(self):
        a = db.add_destination(-100121, "Old Title", active=False, db_path=self.db_path)
        a2 = db.add_destination("-100121", "New Title", active=True, db_path=self.db_path)
        self.assertEqual(a2, a, "re-adding the same chat must upsert, not duplicate")
        rows = db.list_destinations(active_only=False, db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "New Title")
        self.assertEqual(rows[0]["active"], 1)

    def test_disabled_destination_skipped_until_reenabled(self):
        off = db.add_destination(-100999, active=False, db_path=self.db_path)
        created = db.queue_forwarding(10, "@chan", 500, db_path=self.db_path)
        self.assertEqual(created, 0, "disabled destinations must not receive forwards")

        ok = db.set_destination_active(off, True, db_path=self.db_path)
        self.assertTrue(ok)
        created = db.queue_forwarding(10, "@chan", 500, db_path=self.db_path)
        self.assertEqual(created, 1)
        pending = db.get_pending_forwardings(db_path=self.db_path)
        self.assertEqual([p["destination_id"] for p in pending], [off])

    def test_enqueue_helper_creates_one_forward_per_active_destination(self):
        """The single choke point used by every publish site."""
        import asyncio
        import main as main_mod

        db.add_destination(-100211, "G1", db_path=self.db_path)
        db.add_destination(-100212, "G2", db_path=self.db_path)
        db.add_destination(-100213, "G3", active=False, db_path=self.db_path)

        old_default = db.DEFAULT_DB_PATH
        old_dest = main_mod.DEST_CHANNEL
        db.DEFAULT_DB_PATH = self.db_path
        main_mod.DEST_CHANNEL = "@mainchan"
        try:
            n = asyncio.run(main_mod.enqueue_destination_forwardings(7, 222))
        finally:
            db.DEFAULT_DB_PATH = old_default
            main_mod.DEST_CHANNEL = old_dest
        self.assertEqual(n, 2)

        pending = db.get_pending_forwardings(db_path=self.db_path)
        self.assertEqual(len(pending), 2)
        self.assertEqual(pending[0]["published_chat_id"], "@mainchan")
        self.assertEqual(
            [p["destination_chat_id"] for p in pending], ["-100211", "-100212"]
        )
        self.assertEqual(pending[0]["listing_id"], 7)
        self.assertEqual(pending[0]["published_message_id"], 222)

    def test_queue_forwarding_idempotent(self):
        db.add_destination(-100221, "G", db_path=self.db_path)
        first = db.queue_forwarding(7, "@chan", 111, db_path=self.db_path)
        dup = db.queue_forwarding(7, "@chan", 111, db_path=self.db_path)
        self.assertEqual(first, 1)
        self.assertEqual(dup, 0, "re-queuing the same published message is a no-op")
        self.assertEqual(len(db.get_pending_forwardings(db_path=self.db_path)), 1)

    def test_get_pending_orders_by_id_and_hides_not_due(self):
        a = db.add_destination(-100311, "A", db_path=self.db_path)
        b = db.add_destination(-100312, "B", db_path=self.db_path)
        db.queue_forwarding(1, "@c", 1, db_path=self.db_path)

        pending = db.get_pending_forwardings(limit=1, db_path=self.db_path)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["destination_id"], a, "oldest row first")
        self.assertEqual(pending[0]["listing_id"], 1)

        fid = pending[0]["id"]
        db.mark_forward_failed(fid, "transient", db_path=self.db_path)
        pending2 = db.get_pending_forwardings(limit=10, db_path=self.db_path)
        self.assertEqual(
            [p["destination_id"] for p in pending2],
            [b],
            "a backoff row is not due until retry_at",
        )

        row = self._sql(fid)
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["retry_count"], 1)
        self.assertIsNotNone(row["retry_at"])

    def test_transient_failures_eventually_failed(self):
        db.add_destination(-100411, "T", db_path=self.db_path)
        db.queue_forwarding(1, "@c", 1, db_path=self.db_path)
        pending = db.get_pending_forwardings(db_path=self.db_path)
        self.assertEqual(len(pending), 1)
        fid = pending[0]["id"]

        for _ in range(db.FORWARD_MAX_RETRIES + 2):
            row = self._sql(fid)
            if row and row["status"] == "failed":
                break
            db.mark_forward_failed(fid, "boom", db_path=self.db_path)
        row = self._sql(fid)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["retry_count"], db.FORWARD_MAX_RETRIES - 1)
        self.assertEqual(db.get_pending_forwardings(db_path=self.db_path), [])

    def test_permanent_failure_is_terminal(self):
        db.add_destination(-100511, "P", db_path=self.db_path)
        db.queue_forwarding(1, "@c", 1, db_path=self.db_path)
        pending = db.get_pending_forwardings(db_path=self.db_path)
        fid = pending[0]["id"]
        db.mark_forward_failed(fid, "ChatWriteForbiddenError", permanent=True, db_path=self.db_path)
        row = self._sql(fid)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["retry_count"], 0, "permanent errors are never retried")
        self.assertEqual(db.get_pending_forwardings(db_path=self.db_path), [])

    def test_delete_destination_keeps_forwarding_history(self):
        d = db.add_destination(-100611, "H", db_path=self.db_path)
        db.queue_forwarding(1, "@c", 1, db_path=self.db_path)

        ok = db.delete_destination(d, db_path=self.db_path)
        self.assertTrue(ok)
        self.assertIsNone(db.get_destination_by_id(d, db_path=self.db_path))
        self.assertEqual(db.list_destinations(active_only=False, db_path=self.db_path), [])
        self.assertEqual(db.get_pending_forwardings(db_path=self.db_path), [])

        conn = sqlite3.connect(self.db_path)
        count = conn.execute(
            "SELECT COUNT(*) FROM forwardings WHERE destination_id = ?", (d,)
        ).fetchone()[0]
        conn.close()
        self.assertEqual(count, 1, "history rows outlive the destination")

    def test_worker_drain_delivers_and_defers_a_flooded_destination(self):
        db_path = self._fresh_db("dest_worker_flood.db")
        db.add_destination("-100710", "A", db_path=db_path)
        db.add_destination("-100712", "B", db_path=db_path)
        db.queue_forwarding(1, "@chan", 700, db_path=db_path)

        delivered = []
        calls = {"n": 0}

        def _flood_err():
            calls["n"] += 1
            err = FloodWaitError.__new__(FloodWaitError)
            err.seconds = 5
            return err

        class _FakeClient:
            async def forward_messages(self, to_entity, messages, from_peer):
                if to_entity in (-100712, "-100712"):
                    raise _flood_err()
                delivered.append(to_entity)
                return object()

        main_mod = None
        import asyncio
        import main as _main
        main_mod = _main
        old_default = db.DEFAULT_DB_PATH
        db.DEFAULT_DB_PATH = db_path
        try:
            with mock.patch("main.FORWARD_FLOODWAIT_BUDGET_SECONDS", 2.0), mock.patch.object(
                publish_guard.asyncio, "sleep", new_callable=lambda: mock.AsyncMock()
            ):
                asyncio.run(main_mod._drain_forward_queue(_FakeClient()))
        finally:
            db.DEFAULT_DB_PATH = old_default

        self.assertEqual(delivered, [-100710], "non-flooded destination still delivered")
        self.assertGreaterEqual(calls["n"], 1, "the flooded destination was attempted")
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT f.*, d.chat_id AS destination_chat_id FROM forwardings f "
            "JOIN destinations d ON d.id = f.destination_id ORDER BY f.id"
        ).fetchall()
        conn.close()
        by_dest = {r["destination_chat_id"]: r for r in rows}
        self.assertEqual(by_dest["-100710"]["status"], "forwarded")
        self.assertEqual(by_dest["-100712"]["status"], "pending", "flooded dest is deferred, not failed")
        # DEST-2: a FloodWait is the ACCOUNT being throttled, not a bad
        # destination. Charging it a retry is what burned all 8 attempts and
        # marked working groups dead, so the budget must stay untouched.
        self.assertEqual(
            by_dest["-100712"]["retry_count"], 0,
            "throttling must not consume a forwarding retry",
        )
        self.assertIsNotNone(
            by_dest["-100712"]["retry_at"],
            "deferred row must wait for the rate limit to clear",
        )
        os.remove(db_path)

    def test_worker_drain_marks_permanent_failure_terminal(self):
        db_path = self._fresh_db("dest_worker_perm.db")
        db.add_destination("-100810", "A", db_path=db_path)
        db.add_destination("-100812", "B", db_path=db_path)
        db.queue_forwarding(1, "@chan", 800, db_path=db_path)

        delivered = []

        class _FakeClient:
            async def forward_messages(self, to_entity, messages, from_peer):
                if to_entity in (-100812, "-100812"):
                    raise ChatWriteForbiddenError(request=None)
                delivered.append(to_entity)
                return object()

        import asyncio
        import main as _main
        main_mod = _main
        old_default = db.DEFAULT_DB_PATH
        db.DEFAULT_DB_PATH = db_path
        try:
            asyncio.run(main_mod._drain_forward_queue(_FakeClient()))
        finally:
            db.DEFAULT_DB_PATH = old_default

        self.assertEqual(delivered, [-100810])
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT f.*, d.chat_id AS destination_chat_id FROM forwardings f "
            "JOIN destinations d ON d.id = f.destination_id ORDER BY f.id"
        ).fetchall()
        conn.close()
        by_dest = {r["destination_chat_id"]: r for r in rows}
        self.assertEqual(by_dest["-100810"]["status"], "forwarded")
        self.assertEqual(by_dest["-100812"]["status"], "failed", "permanent error is terminal")
        self.assertEqual(by_dest["-100812"]["retry_count"], 0, "no retries for permanent errors")
        os.remove(db_path)

    def test_queue_forwarding_only_called_from_publish_path(self):
        """DEST-1 guard: manual messages typed in the main channel can NEVER be
        forwarded — the only callers of queue_forwarding in the whole codebase
        are the successful-publication choke point (main.py) and the admin
        approve-publish hook (admin_bot.py)."""
        import admin_bot as admin_mod
        import main as main_mod

        # Publish path lives in pipeline/publish.py after the refactor.
        import os as _os2
        with open(_os2.path.join(_os2.path.dirname(main_mod.__file__), "pipeline", "publish.py"), encoding="utf-8") as f_main:
            src_main = f_main.read()
        with open(admin_mod.__file__, encoding="utf-8") as f_admin:
            src_admin = f_admin.read()
        # Callback handlers live in admin/callbacks/ after the refactor.
        import glob as _glob
        import os as _os
        for _cb_path in sorted(_glob.glob(_os.path.join(_os.path.dirname(admin_mod.__file__), "admin", "**", "*.py"), recursive=True)):
            with open(_cb_path, encoding="utf-8") as _f_cb:
                src_admin += _f_cb.read()

        self.assertEqual(
            src_main.count("queue_forwarding"),
            1,
            "main.py must enqueue ONLY inside enqueue_destination_forwardings "
            "(monitoring / pipeline paths may never call it)",
        )
        self.assertIn("async def enqueue_destination_forwardings", src_main)
        self.assertIn("db.queue_forwarding", src_main)

        approve_blocks = src_admin.count("db.queue_forwarding")
        self.assertGreaterEqual(
            approve_blocks, 1, "admin approve-publish must enqueue forwarding"
        )
        for needle in ("destadd", "desttoggle", "destdel", "destdelyes",
                       "menu:destinations", "adddestination"):
            self.assertIn(needle, src_admin)

    def test_destinations_reply_keyboard_button_exact_text(self):
        """Destinations is an inline Home button labelled exactly
        '📥 Destinations'; the reply keyboard column is Pending / Published / Home."""
        import admin_bot as admin_mod

        with mock.patch("storage.db.is_paused", return_value=False), \
             mock.patch("storage.db.is_buyer_asleep", return_value=False):
            labels = [b.button.text for row in admin_mod._home_keyboard() for b in row]
        self.assertTrue(labels[0].startswith("🟡 Pending"))
        self.assertEqual(labels[1], "🟢 Published")
        self.assertEqual(labels[2], "🏠 Home")
        inline = [b.text for row in admin_mod._home_inline_keyboard() for b in row]
        self.assertIn("📤 Destinations", inline)

    def test_destinations_button_text_routes_to_menu(self):
        """Logical routing check mirroring Telethon's own matching: the
        destinations text-tap router is wired to the SAME constant as the reply
        keyboard button, and Telethon runs `re.compile(pattern).match(raw_text)`;
        the exact text sent by the '📥 Destinations' button must therefore reach
        the handler — just like '📋 Sources' does for Sources."""
        import re

        import admin_bot as admin_mod

        with mock.patch("storage.db.is_paused", return_value=False), \
             mock.patch("storage.db.is_buyer_asleep", return_value=False):
            labels = [b.button.text for row in admin_mod._home_keyboard() for b in row]

        for text in (
            "📥 Destinations",            # the label the admin actually sees
            admin_mod.DESTINATIONS_BTN,   # the shared constant
            "/destinations",              # command entry point still routes
            "📤 Destinations",            # legacy label keyboards keep working
        ):
            self.assertIsNotNone(
                re.compile(admin_mod.DESTINATIONS_ROUTE_RE).match(text),
                f"'{text}' must route to the Destinations menu",
            )

        # Old reply keyboards still send the label as text; router matches it.
        self.assertIsNotNone(
            re.compile(admin_mod.DESTINATIONS_ROUTE_RE).match("📥 Destinations")
        )

        self.assertIsNone(
            re.compile(admin_mod.DESTINATIONS_ROUTE_RE).match("📋 Sources"),
            "Sources text must not be swallowed by the Destinations router",
        )

    def test_to_peer_reference_numeric_and_username(self):
        """to_peer_reference must convert numeric strings to int, leaving usernames as str."""
        self.assertEqual(db.to_peer_reference("-1004444128274"), -1004444128274)
        self.assertEqual(db.to_peer_reference("4444128274"), 4444128274)
        self.assertEqual(db.to_peer_reference(-1004444128274), -1004444128274)
        self.assertEqual(db.to_peer_reference("@mygroup"), "@mygroup")
        self.assertEqual(db.to_peer_reference("  @MyGroup  "), "@MyGroup")
        self.assertIsNone(db.to_peer_reference(None))

    def test_reset_unresolved_forwardings(self):
        """F3: only FAILED rows for still-published listings + active
        destinations are revived at startup."""
        db_path = self._fresh_db("reset_fwd.db")
        db.add_destination("-100999", "Group", db_path=db_path)
        lid = db.insert_listing(
            None, 1, None, None, "published", "x", "x",
            published_message_id=100, published_chat_id="@chan",
            db_path=db_path,
        )
        db.queue_forwarding(lid, "@chan", 100, db_path=db_path)
        pending = db.get_pending_forwardings(db_path=db_path)
        fwd_id = pending[0]["id"]
        db.mark_forward_failed(
            fwd_id,
            'Cannot find any entity corresponding to "-100999"',
            permanent=False,
            db_path=db_path,
        )
        row = self._sql(fwd_id, db_path=db_path)
        self.assertEqual(row["retry_count"], 1)
        self.assertIsNotNone(row["retry_at"])
        # Still pending (not failed): startup reset must NOT touch it.
        self.assertEqual(db.reset_unresolved_forwardings(db_path=db_path), 0)
        db.mark_forward_failed(
            fwd_id,
            'Cannot find any entity corresponding to "-100999"',
            permanent=True,
            db_path=db_path,
        )

        count = db.reset_unresolved_forwardings(db_path=db_path)
        self.assertEqual(count, 1)
        row = self._sql(fwd_id, db_path=db_path)
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["retry_count"], 0)
        self.assertIsNone(row["retry_at"])
        os.remove(db_path)

    def test_forward_queue_drain_retries_with_dialog_refresh(self):
        """When an entity is not cached in the session, _drain_forward_queue refreshes dialogs and retries."""
        db_path = self._fresh_db("dest_dialog_refresh.db")
        db.add_destination("-1004444128274", "Private Group", db_path=db_path)
        db.queue_forwarding(1, "@chan", 900, db_path=db_path)

        calls = {"forward": 0, "dialogs": 0}

        class _MockClient:
            async def get_dialogs(self, limit=50):
                calls["dialogs"] += 1

            async def forward_messages(self, to_entity, messages, from_peer):
                calls["forward"] += 1
                if calls["forward"] == 1:
                    raise ValueError('Cannot find any entity corresponding to "-1004444128274"')
                return object()

        import asyncio
        import main as _main
        old_default = db.DEFAULT_DB_PATH
        db.DEFAULT_DB_PATH = db_path
        try:
            asyncio.run(_main._drain_forward_queue(_MockClient()))
        finally:
            db.DEFAULT_DB_PATH = old_default

        self.assertEqual(calls["dialogs"], 1, "get_dialogs must be called to refresh entity cache")
        self.assertEqual(calls["forward"], 2, "forward_messages must retry after get_dialogs")
        row = self._sql(1, db_path=db_path)
        self.assertEqual(row["status"], "forwarded")
        os.remove(db_path)

    def test_supplier_ref_from_text_private_chat_links(self):
        """_supplier_ref_from_text handles t.me/c/<id>/<msg> and t.me/+hash invite links."""
        import admin_bot as admin_mod
        str_ref, num_ref = admin_mod._supplier_ref_from_text("https://t.me/c/4444128274/123")
        self.assertEqual(num_ref, -1004444128274)
        self.assertEqual(str_ref, "-1004444128274")

        str_inv, num_inv = admin_mod._supplier_ref_from_text("https://t.me/+AbCdEf_123")
        self.assertIsNone(num_inv)
        self.assertEqual(str_inv, "https://t.me/+AbCdEf_123")
