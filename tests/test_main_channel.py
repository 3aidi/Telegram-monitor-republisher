"""Tests: MainChannelConfigTests (split from test_system.py, asserts unchanged)."""

from tests._common import *  # noqa: F401,F403


class MainChannelConfigTests(unittest.TestCase):
    def setUp(self):
        self._test_db = f"test_main_chan_{int(time.time() * 1000)}.db"
        db.init_db(self._test_db)
        self._old_db = db.DEFAULT_DB_PATH
        db.DEFAULT_DB_PATH = self._test_db
        import admin_bot
        import main as main_mod
        self.admin_bot = admin_bot
        self.main_mod = main_mod
        self._orig_admin_dest = admin_bot.DEST_CHANNEL
        self._orig_main_dest = main_mod.DEST_CHANNEL
        self._orig_env_dest = os.environ.get("DEST_CHANNEL", "")

    def tearDown(self):
        db.DEFAULT_DB_PATH = self._old_db
        self.admin_bot.DEST_CHANNEL = self._orig_admin_dest
        self.main_mod.DEST_CHANNEL = self._orig_main_dest
        os.environ["DEST_CHANNEL"] = self._orig_env_dest
        import gc
        gc.collect()
        for suffix in ("", "-wal", "-shm"):
            path = self._test_db + suffix
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass

    def test_db_get_set_dest_channel(self):
        """db.set_dest_channel stores normalized values and get_dest_channel retrieves them."""
        # Username
        saved = db.set_dest_channel("@new_test_channel", db_path=self._test_db)
        self.assertEqual(saved, "@new_test_channel")
        self.assertEqual(db.get_dest_channel(db_path=self._test_db), "@new_test_channel")

        # Positive numeric bare ID -> normalized to -100
        saved_num = db.set_dest_channel("1234567890", db_path=self._test_db)
        self.assertEqual(saved_num, "-1001234567890")
        self.assertEqual(db.get_dest_channel(db_path=self._test_db), "-1001234567890")

        # t.me link
        saved_link = db.set_dest_channel("https://t.me/channel_link", db_path=self._test_db)
        self.assertEqual(saved_link, "@channel_link")
        self.assertEqual(db.get_dest_channel(db_path=self._test_db), "@channel_link")

        # Empty raises ValueError
        with self.assertRaises(ValueError):
            db.set_dest_channel("", db_path=self._test_db)

    def test_sync_dest_channel_across_modules(self):
        """set_dest_channel updates admin_bot, main, os.environ, and database."""
        self.admin_bot.set_dest_channel("@dynamically_set")
        self.assertEqual(self.admin_bot.DEST_CHANNEL, "@dynamically_set")
        self.assertEqual(self.main_mod.DEST_CHANNEL, "@dynamically_set")
        self.assertEqual(os.environ.get("DEST_CHANNEL"), "@dynamically_set")
        self.assertEqual(db.get_dest_channel(db_path=self._test_db), "@dynamically_set")

    def test_bot_menu_is_core_six(self):
        """BOT_MENU is trimmed to the six core commands; /setchannel still
        works as a typed command but is not in the menu."""
        commands = [c for c, _ in self.admin_bot.BOT_MENU]
        self.assertEqual(commands, ["start", "pending", "published",
                                    "sources", "destinations", "status"])

    def test_main_channel_button_lives_in_settings(self):
        """Main Channel moved from Destinations to Settings."""
        flat = [b for row in self.admin_bot._destinations_buttons([]) for b in row]
        self.assertNotIn(b"mainchan:view", [getattr(b, "data", None) for b in flat])
        _text, buttons = self.admin_bot._settings_payload()
        datas = [b.data for row in buttons for b in row]
        self.assertIn(b"mainchan:view", datas)
        self.assertIn(b"menu:headers", datas)


    def _publisher_that_can_post(self):
        """Fake publishing account: connected, resolves, may post (F18 precheck)."""
        import types as _t

        class _Publisher:
            def is_connected(self):
                return True

            async def get_entity(self, target):
                return _t.SimpleNamespace(
                    id=987654321, username="fresh_signals", title="Fresh",
                    broadcast=True, creator=True, admin_rights=None,
                    default_banned_rights=None, left=False,
                )

            async def get_permissions(self, entity, user):
                return _t.SimpleNamespace(
                    is_creator=True, is_admin=True, post_messages=True
                )

        return _Publisher()

    def test_run_set_main_channel_flow_with_username(self):
        """_run_set_main_channel_flow sets channel and replies with confirmation."""
        class FakeEvent:
            def __init__(self, admin_id):
                self.replies = []
                self.sender_id = admin_id
            async def reply(self, text, buttons=None, parse_mode=None):
                self.replies.append({"text": text, "buttons": buttons})

        ev = FakeEvent(self.admin_bot.ADMIN_USER_ID)
        self.admin_bot.set_user_client(self._publisher_that_can_post())
        try:
            asyncio.run(self.admin_bot._run_set_main_channel_flow(ev, "@fresh_signals"))
        finally:
            self.admin_bot.set_user_client(None)
        self.assertEqual(self.admin_bot.DEST_CHANNEL, "@fresh_signals")
        self.assertEqual(len(ev.replies), 1)
        self.assertIn("Main Channel Updated", ev.replies[0]["text"])
        self.assertIn("@fresh_signals", ev.replies[0]["text"])

    def test_run_set_main_channel_flow_with_forward(self):
        """_run_set_main_channel_flow handles forwarded messages to detect channel ID."""
        from telethon.tl.types import PeerChannel

        class FakeFwd:
            from_id = PeerChannel(channel_id=987654321)

        class FakeEvent:
            def __init__(self, admin_id):
                self.replies = []
                self.sender_id = admin_id
            async def reply(self, text, buttons=None, parse_mode=None):
                self.replies.append({"text": text, "buttons": buttons})

        ev = FakeEvent(self.admin_bot.ADMIN_USER_ID)
        self.admin_bot.set_user_client(self._publisher_that_can_post())
        try:
            asyncio.run(self.admin_bot._run_set_main_channel_flow(ev, fwd=FakeFwd()))
        finally:
            self.admin_bot.set_user_client(None)
        self.assertEqual(self.admin_bot.DEST_CHANNEL, "-1000987654321")
        self.assertEqual(len(ev.replies), 1)
        self.assertIn("Main Channel Updated", ev.replies[0]["text"])

    def test_edit_prompt_copyable_code_block(self):
        """✏️ Edit prompt includes an unquoted monospace code block for 1-tap mobile copying."""
        import admin_bot

        listing = {
            "id": 99,
            "clean_text": "ACCOUNT DETAILS LINE 1\nREGION EU",
        }
        prompt = admin_bot._edit_prompt(listing, None)
        self.assertIn("Tap below to copy", prompt)
        self.assertIn("```ACCOUNT DETAILS LINE 1\nREGION EU```", prompt)

    def test_sold_workflow_replies_main_and_deletes_forwards(self):
        """Marking a post sold replies SOLD OUT to main channel and deletes forwarded copies."""
        import admin_bot
        import storage.db as db
        sid = db.add_supplier("@sold_src", channel_id=-100911, db_path=self._test_db)
        post_num = db.next_post_number(db_path=self._test_db)
        lid = db.insert_listing(
            sid, 1001, "Game Account", None, "published",
            "Game Account", "Game Account", published_message_id=500,
            db_path=self._test_db,
        )
        db.update_listing_status(
            listing_id=lid, status="published",
            published_message_id=500, post_number=post_num, db_path=self._test_db,
        )
        db.add_destination("-10099901", "Dest Group 1", active=True, db_path=self._test_db)
        db.queue_forwarding(lid, "@main_dest", 500, db_path=self._test_db)
        fwds = db.get_forwardings_for_listing(lid, db_path=self._test_db)
        self.assertEqual(len(fwds), 1)
        fwd_id = fwds[0]["id"]
        db.mark_forwarded(fwd_id, destination_message_id=777, db_path=self._test_db)

        class MockSender:
            def __init__(self):
                self.sent = []
                self.deleted = []
                self._connected = True
            def is_connected(self):
                return self._connected
            async def send_message(self, peer, text, **kw):
                self.sent.append({"peer": peer, "text": text, "kw": kw})
            async def delete_messages(self, peer, ids):
                self.deleted.append({"peer": peer, "ids": list(ids)})

        mock_user = MockSender()
        mock_fwd = MockSender()
        admin_bot.set_user_client(mock_user)
        admin_bot.set_forward_clients([mock_fwd])
        old_dest = admin_bot.DEST_CHANNEL
        admin_bot.DEST_CHANNEL = "@main_dest"

        class MockEvent:
            def __init__(self):
                self.sender_id = admin_bot.ADMIN_USER_ID
                self.replies = []
                self.answered = False
            async def answer(self, text=None, alert=False):
                self.answered = True
            async def reply(self, text, parse_mode=None):
                self.replies.append(text)

        ev = MockEvent()
        try:
            asyncio.run(admin_bot._execute_sold(ev, post_number=post_num))
            # 1. Main channel reply
            self.assertEqual(len(mock_user.sent), 1)
            self.assertEqual(mock_user.sent[0]["text"], f"STOP Game Account (post #{post_num}) Already Got")
            self.assertEqual(mock_user.sent[0]["kw"].get("reply_to"), 500)

            # 2. Forwarded message deleted from destination
            self.assertEqual(len(mock_fwd.deleted), 1)
            self.assertEqual(mock_fwd.deleted[0]["ids"], [777])

            # 3. Status in DB is sold
            updated_listing = db.get_listing_by_id(lid, db_path=self._test_db)
            self.assertEqual(updated_listing["status"], "sold")

            # 4. Confirmation sent
            self.assertTrue(any("marked as SOLD" in r for r in ev.replies))

            import core.texts as texts
            self.assertEqual(texts.format_sold_reply(100, "Binance"), "STOP Binance (post #100) Already Got")
            self.assertEqual(texts.format_sold_reply(100, None), "STOP post #100 Already Got")
            self.assertEqual(texts.format_sold_reply(100, ""), "STOP post #100 Already Got")
            self.assertEqual(texts.format_sold_reply(100, "?"), "STOP post #100 Already Got")
        finally:
            admin_bot.DEST_CHANNEL = old_dest
            admin_bot.set_user_client(None)
            admin_bot.set_forward_clients([])

    def test_migration_v15_adds_forwarded_by(self):
        """A pre-v15 DB gains forwardings.forwarded_by; the marker reaches 15."""
        mig_db = "test_migration_v15.db"
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(mig_db + suffix):
                os.remove(mig_db + suffix)
        conn = sqlite3.connect(mig_db)
        conn.execute(
            """
            CREATE TABLE forwardings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                listing_id INTEGER,
                published_chat_id TEXT NOT NULL,
                published_message_id INTEGER NOT NULL,
                destination_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                retry_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                forwarded_at TEXT,
                destination_message_id INTEGER,
                UNIQUE(published_chat_id, published_message_id, destination_id)
            )
            """
        )
        conn.execute("PRAGMA user_version = 14")
        conn.commit()
        conn.close()

        db.init_db(mig_db)
        conn = sqlite3.connect(mig_db)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(forwardings)").fetchall()}
            self.assertIn("forwarded_by", cols)
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertGreaterEqual(version, 15)
        finally:
            conn.close()
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(mig_db + suffix):
                os.remove(mig_db + suffix)

    def test_mark_forwarded_records_forwarder_account(self):
        """forwardings.forwarded_by stores which forwarder account sent the copy."""
        sid = db.add_supplier("@fwdby_src", channel_id=-100912, db_path=self._test_db)
        lid = db.insert_listing(
            sid, 1002, "Game Account", None, "published",
            "Game Account", "Game Account", published_message_id=501,
            db_path=self._test_db,
        )
        db.add_destination("-10099902", "Dest Group 2", active=True, db_path=self._test_db)
        db.queue_forwarding(lid, "@main_dest", 501, db_path=self._test_db)
        fwd = db.get_forwardings_for_listing(lid, db_path=self._test_db)[0]
        self.assertIsNone(fwd.get("forwarded_by"))

        db.mark_forwarded(
            fwd["id"], destination_message_id=778,
            db_path=self._test_db, forwarded_by="forwarder_b",
        )
        fwd = db.get_forwardings_for_listing(lid, db_path=self._test_db)[0]
        self.assertEqual(fwd["status"], "forwarded")
        self.assertEqual(fwd["destination_message_id"], 778)
        self.assertEqual(fwd["forwarded_by"], "forwarder_b")

        # A later mark without the argument keeps the recorded account.
        db.mark_forwarded(fwd["id"], db_path=self._test_db)
        fwd = db.get_forwardings_for_listing(lid, db_path=self._test_db)[0]
        self.assertEqual(fwd["forwarded_by"], "forwarder_b")

    def test_sold_cleanup_deletes_with_the_account_that_sent(self):
        """Each forwarded copy is deleted by the forwarder account that sent it."""
        import admin_bot

        sid = db.add_supplier("@sold_two_src", channel_id=-100913, db_path=self._test_db)
        post_num = db.next_post_number(db_path=self._test_db)
        lid = db.insert_listing(
            sid, 1003, "Game Account", None, "published",
            "Game Account", "Game Account", published_message_id=600,
            db_path=self._test_db,
        )
        db.update_listing_status(
            listing_id=lid, status="published",
            published_message_id=600, post_number=post_num, db_path=self._test_db,
        )
        db.add_destination("-10099911", "Dest A", active=True, db_path=self._test_db)
        db.add_destination("-10099912", "Dest B", active=True, db_path=self._test_db)
        db.queue_forwarding(lid, "@main_dest", 600, db_path=self._test_db)
        fwds = db.get_forwardings_for_listing(lid, db_path=self._test_db)
        self.assertEqual(len(fwds), 2)
        by_dest = {f["destination_chat_id"]: f for f in fwds}
        db.mark_forwarded(
            by_dest["-10099911"]["id"], destination_message_id=901,
            db_path=self._test_db, forwarded_by="acct_a",
        )
        db.mark_forwarded(
            by_dest["-10099912"]["id"], destination_message_id=902,
            db_path=self._test_db, forwarded_by="acct_b",
        )

        class _Session:
            def __init__(self, name):
                self.filename = "/srv/%s.session" % name

        class MockFwdSender:
            def __init__(self, session_name):
                self.session = _Session(session_name)
                self.deleted = []
            def is_connected(self):
                return True
            async def delete_messages(self, peer, ids):
                self.deleted.append({"peer": peer, "ids": list(ids)})

        class MockUserSender:
            def __init__(self):
                self.sent = []
            def is_connected(self):
                return True
            async def send_message(self, peer, text, **kw):
                self.sent.append({"peer": peer, "text": text, "kw": kw})

        sender_a = MockFwdSender("acct_a")
        sender_b = MockFwdSender("acct_b")
        mock_user = MockUserSender()
        admin_bot.set_user_client(mock_user)
        admin_bot.set_forward_clients([sender_a, sender_b])
        old_dest = admin_bot.DEST_CHANNEL
        admin_bot.DEST_CHANNEL = "@main_dest"

        class MockEvent:
            def __init__(self):
                self.sender_id = admin_bot.ADMIN_USER_ID
                self.replies = []
            async def answer(self, text=None, alert=False):
                pass
            async def reply(self, text, parse_mode=None):
                self.replies.append(text)

        ev = MockEvent()
        try:
            asyncio.run(admin_bot._execute_sold(ev, post_number=post_num))
            self.assertEqual([d["ids"] for d in sender_a.deleted], [[901]])
            self.assertEqual([d["ids"] for d in sender_b.deleted], [[902]])
            self.assertTrue(any("Deleted 2/2 forwarded copies" in r for r in ev.replies))
        finally:
            admin_bot.DEST_CHANNEL = old_dest
            admin_bot.set_user_client(None)
            admin_bot.set_forward_clients([])

    def test_forwarder_identity_reads_session_name(self):
        """forwarder_identity uses the session file name, and tolerates mocks."""
        import admin_bot

        class _Session:
            def __init__(self, name):
                self.filename = "/srv/%s.session" % name

        class _Client:
            def __init__(self, name):
                self.session = _Session(name)

        class _Bare:
            pass

        self.assertEqual(admin_bot.forwarder_identity(_Client("fwd_pool_2")), "fwd_pool_2")
        self.assertIsNone(admin_bot.forwarder_identity(_Bare()))
        self.assertIsNone(admin_bot.forwarder_identity(None))

    def test_spawn_background_tracks_and_cancels(self):
        """TASK-1: tracked background tasks are cancelled on shutdown."""
        import admin_bot

        async def run():
            started = asyncio.Event()

            async def sleeper():
                started.set()
                await asyncio.sleep(3600)

            task = admin_bot._spawn_background(sleeper())
            await started.wait()
            self.assertIn(task, admin_bot._background_tasks)
            pending = admin_bot.cancel_tracked_background_tasks()
            self.assertIn(task, pending)
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(task.cancelled())

        try:
            asyncio.run(run())
        finally:
            admin_bot._background_tasks.clear()

    def test_spawn_background_drops_finished_tasks(self):
        """TASK-1: completed tasks are removed from the tracking set."""
        import admin_bot

        async def run():
            async def quick():
                return 1

            task = admin_bot._spawn_background(quick())
            await task
            for _ in range(10):
                await asyncio.sleep(0)
            self.assertNotIn(task, admin_bot._background_tasks)
            self.assertEqual(admin_bot.cancel_tracked_background_tasks(), [])

        try:
            asyncio.run(run())
        finally:
            admin_bot._background_tasks.clear()

    def test_esc_md_escapes_markdown_metacharacters(self):
        """MD-1: dynamic names are escaped before entering Markdown messages."""
        import admin_bot

        self.assertEqual(admin_bot._esc_md("a_b*c[d]`e\\f"), "a\\_b\\*c\\[d]\\`e\\\\f")
        self.assertEqual(admin_bot._esc_md(None), "")
        self.assertEqual(admin_bot._esc_md("@plain"), "@plain")

    def test_skip_notification_escapes_supplier_name(self):
        """MD-1: a display name with Markdown characters stays literal in the card."""
        import admin_bot  # noqa: F401
        from admin.notifications import _skip_notification

        text, buttons = _skip_notification({
            "skip_id": 1,
            "reason": "no_content",
            "listing_id": 5,
            "channel_username": None,
            "display_name": "Weird_Name [x]",
            "message_id": 9,
        })
        self.assertIn("Weird\\_Name \\[x]", text)

    def test_backfill_reingests_only_after_high_water_mark(self):
        """BACKFILL-1: the sweep fetches min_id=<high-water mark>, oldest first."""
        import main as main_mod
        from unittest import mock

        sid = db.add_supplier("@bf_src", channel_id=-100914, db_path=self._test_db)
        db.insert_listing(
            sid, 100, "Game", None, "published", "x", "x", db_path=self._test_db,
        )

        class FakeMsg:
            def __init__(self, mid):
                self.id = mid

        class FakeClient:
            def __init__(self):
                self.calls = []
            async def get_messages(self, ref, min_id=0, limit=None):
                self.calls.append({"ref": ref, "min_id": min_id, "limit": limit})
                return [FakeMsg(102), FakeMsg(101)]  # newest first, like Telethon

        seen = []

        async def fake_process(client, bot_client, supplier, msg):
            seen.append(msg.id)

        client = FakeClient()
        with mock.patch.object(main_mod, "process_supplier_message", fake_process):
            summary = asyncio.run(main_mod.run_backfill(client))
        self.assertEqual(client.calls[0]["min_id"], 100)
        self.assertEqual(seen, [101, 102])
        self.assertEqual(summary["fetched"], 2)
        self.assertEqual(summary["errors"], 0)

    def test_purge_high_water_mark_survives_retention(self):
        """BACKFILL-1: the purge-saved high-water mark is actually read back.

        Regression: purge_expired_data wrote src_hwm:<id> while the reader
        consulted hwm:<id>, so the mark was lost and a backfill after retention
        would have re-ingested (and re-published) purged history.
        """
        sid = db.add_supplier("@hwm_src", channel_id=-100915, db_path=self._test_db)
        db.insert_listing(
            sid, 555, "Game", None, "published", "x", "x", db_path=self._test_db,
        )
        db.purge_expired_data(0, db_path=self._test_db)
        self.assertIsNone(db.get_listing_by_source(sid, 555, db_path=self._test_db))
        self.assertEqual(
            db.get_last_source_message_id(sid, db_path=self._test_db), 555
        )

    def test_wizard_unresolved_confirm_accepts_typed_correction(self):
        """WIZ-1: typing a corrected reference during 'Add anyway?' retries the flow."""
        import admin_bot

        admin_bot._wizard_state[admin_bot.ADMIN_USER_ID] = {
            "step": "add_confirm_unresolved", "raw": "@bad_name",
        }
        calls = []

        async def fake_flow(event, text, fwd=None):
            calls.append(text)

        class FakeEvent:
            sender_id = admin_bot.ADMIN_USER_ID
            text = "@corrected_name"
            message = None
            async def reply(self, *a, **kw):
                pass
            async def delete(self):
                pass

        orig = admin_bot._run_add_supplier_flow
        admin_bot._run_add_supplier_flow = fake_flow
        try:
            # handle_wizard_input is nested inside setup_admin_handlers; exercise
            # the dispatch through a captured handler.
            captured = {}
            class FakeBot:
                def on(self, *a, **kw):
                    def deco(fn):
                        captured[fn.__name__] = fn
                        return fn
                    return deco
                def add_event_handler(self, fn, *a, **kw):
                    captured[fn.__name__] = fn
            admin_bot.setup_admin_handlers(FakeBot())
            asyncio.run(captured["handle_wizard_input"](FakeEvent()))
            self.assertEqual(calls, ["@corrected_name"])
            self.assertNotIn(admin_bot.ADMIN_USER_ID, admin_bot._wizard_state)
        finally:
            admin_bot._run_add_supplier_flow = orig
            admin_bot._wizard_state.clear()

    def test_health_command(self):
        """/health reports system status, connected clients, and source counts."""
        import admin_bot

        class FakeBot:
            def __init__(self):
                self.handlers = []
            def on(self, filt):
                def deco(fn):
                    self.handlers.append((filt, fn))
                    return fn
                return deco
            def is_connected(self):
                return True

        fake_bot = FakeBot()
        admin_bot.setup_admin_handlers(fake_bot)

        health_handler = next(
            (fn for _, fn in fake_bot.handlers if getattr(fn, "__name__", "") == "handle_health"),
            None,
        )

        self.assertIsNotNone(health_handler)
        replies = []
        class MockEvent:
            sender_id = admin_bot.ADMIN_USER_ID
            async def reply(self, text, **kw):
                replies.append(text)

        asyncio.run(health_handler(MockEvent()))
        self.assertEqual(len(replies), 1)
        self.assertIn("System Health & Heartbeat", replies[0])
    def test_sold_callback_dispatches_correctly(self):
        """Callback 'sold:<id>' and 'sold_info:<id>' must NOT trigger 'Unknown action'."""
        import admin_bot
        import core.texts as texts
        class FakeBot:
            def __init__(self):
                self.handlers = []
            def on(self, filt):
                def deco(fn):
                    self.handlers.append((filt, fn))
                    return fn
                return deco
            def is_connected(self):
                return True

        fake_bot = FakeBot()
        admin_bot.setup_admin_handlers(fake_bot)

        callback_handler = next(
            (fn for _, fn in fake_bot.handlers if getattr(fn, "__name__", "") == "handle_callback"),
            None,
        )
        self.assertIsNotNone(callback_handler)

        answered = []
        class MockCbEvent:
            sender_id = admin_bot.ADMIN_USER_ID
            data = b"sold_info:99"
            async def answer(self, text=None, alert=False):
                answered.append({"text": text, "alert": alert})

        asyncio.run(callback_handler(MockCbEvent()))
        self.assertTrue(len(answered) > 0)
        self.assertNotEqual(answered[0]["text"], texts.UNKNOWN_ACTION)
        self.assertIn("already marked as SOLD", answered[0]["text"])

    def test_delete_all_dead_destinations_leaves_chats(self):
        """Callback 'destdel:confirm_dead' leaves groups on forward_client_ref."""
        import admin_bot

        class FakeClient:
            def __init__(self):
                self.left_dialogs = []
            def is_connected(self):
                return True
            async def delete_dialog(self, entity):
                self.left_dialogs.append(entity)

        fake_fwd = FakeClient()
        fake_fwd2 = FakeClient()
        admin_bot.set_forward_clients([fake_fwd, fake_fwd2])

        class FakeBot:
            def __init__(self):
                self.handlers = []
            def on(self, filt):
                def deco(fn):
                    self.handlers.append((filt, fn))
                    return fn
                return deco
            def is_connected(self):
                return True
            async def send_message(self, *args, **kwargs):
                pass

        fake_bot = FakeBot()
        admin_bot.setup_admin_handlers(fake_bot)

        callback_handler = next(
            (fn for _, fn in fake_bot.handlers if getattr(fn, "__name__", "") == "handle_callback"),
            None,
        )
        self.assertIsNotNone(callback_handler)

        class MockEvent:
            sender_id = admin_bot.ADMIN_USER_ID
            data = b"destdel:confirm_dead"
            client = fake_bot
            answered = []
            deleted = False
            async def answer(self, text=None, alert=False):
                self.answered.append(text)
            async def delete(self):
                self.deleted = True

        # Mock get_destination_health to return 1 dead destination
        with mock.patch("storage.db.get_destination_health", return_value=[{"id": 42, "chat_id": "-100999888", "is_dead": True}]):
            with mock.patch("storage.db.delete_destination", return_value=True):
                asyncio.run(callback_handler(MockEvent()))

        self.assertEqual(len(fake_fwd.left_dialogs), 1)
        self.assertEqual(str(fake_fwd.left_dialogs[0]), "-100999888")
        self.assertEqual(len(fake_fwd2.left_dialogs), 1)
        self.assertEqual(str(fake_fwd2.left_dialogs[0]), "-100999888")
        admin_bot.set_forward_clients([])
