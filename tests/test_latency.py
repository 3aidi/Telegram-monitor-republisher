"""Tests: TestLatencyAndDelaysPerformance (split from test_system.py, asserts unchanged)."""

from tests._common import *  # noqa: F401,F403
from tests._common import _P5FakeBot, _P5FakeMsg, _P5FakeUserClient


class TestLatencyAndDelaysPerformance(unittest.IsolatedAsyncioTestCase):
    """Verify elimination of all pipeline delays and event-driven wakeups."""

    async def asyncSetUp(self):
        self._test_db = f"test_perf_{int(time.time() * 1000)}_{os.getpid()}.db"
        db.init_db(self._test_db)
        self._orig_db_path = db.DEFAULT_DB_PATH
        db.DEFAULT_DB_PATH = self._test_db

    async def asyncTearDown(self):
        db.DEFAULT_DB_PATH = self._orig_db_path
        if os.path.exists(self._test_db):
            try:
                os.remove(self._test_db)
            except Exception:
                pass

    async def test_instant_quarantine_hold_zero(self):
        """When QUARANTINE_SECONDS is 0, messages are immediately due upon arrival."""
        import main
        from pipeline.ingest import _process_supplier_message
        orig_q = main.QUARANTINE_SECONDS
        try:
            main.QUARANTINE_SECONDS = 0
            sid = db.add_supplier("@fast_src", channel_id=-100888, db_path=self._test_db)
            msg = _P5FakeMsg(88001, text="WTB Binance account $100", media=None, chat=_types.SimpleNamespace(id=-100888))
            fake_user = _P5FakeUserClient()
            fake_bot = _P5FakeBot()

            # Ensure wake event starts clear
            main.get_wake_held_worker().clear()
            await _process_supplier_message(fake_user, fake_bot, {"id": sid, "channel_username": "fast_src", "channel_id": -100888}, msg)

            # 1. Wake event is fired immediately
            self.assertTrue(main.get_wake_held_worker().is_set())

            # 2. Row is immediately due in DB without needing any _release_hold
            due = db.get_held_listings_due(limit=10, db_path=self._test_db)
            self.assertEqual(len(due), 1)
            self.assertEqual(due[0]["source_message_id"], 88001)
        finally:
            main.QUARANTINE_SECONDS = orig_q

    async def test_wake_forward_worker_on_enqueue(self):
        """Enqueueing destination forwardings instantly triggers wake_forward_worker."""
        import main
        main.get_wake_forward_worker().clear()
        self.assertFalse(main.get_wake_forward_worker().is_set())

        main.wake_forward_worker()
        self.assertTrue(main.get_wake_forward_worker().is_set())

    async def test_wake_approved_worker_on_approval(self):
        """Admin bot approval triggers wake_approved_worker instantly."""
        import main
        import admin_bot
        admin_bot.set_on_approve_callback(main.wake_approved_worker)
        main.get_wake_approved_worker().clear()
        self.assertFalse(main.get_wake_approved_worker().is_set())

        admin_bot.notify_approved()
        self.assertTrue(main.get_wake_approved_worker().is_set())

    async def test_supplier_cache_fast_path(self):
        """Verified supplier chat_id is resolved and cached without repeated DB queries."""
        import main
        main.invalidate_supplier_cache()
        sid = db.add_supplier("@cache_src", channel_id=-100999, db_path=self._test_db)

        fake_event = _types.SimpleNamespace(
            chat_id=-100999,
            chat=_types.SimpleNamespace(username="cache_src"),
        )
        # First lookup
        sup1 = await main.resolve_supplier_for_event(fake_event)
        self.assertIsNotNone(sup1)
        self.assertEqual(sup1["id"], sid)

        # Second lookup hits in-memory cache directly
        self.assertIn(-100999, main._supplier_cache_by_chat_id)
        sup2 = await main.resolve_supplier_for_event(fake_event)
        self.assertEqual(sup2["id"], sid)

        # Non-supplier chat is negative cached
        from pipeline.ingest import _supplier_neg_cache
        non_event = _types.SimpleNamespace(chat_id=-100123456, chat=_types.SimpleNamespace(username=None))
        res = await main.resolve_supplier_for_event(non_event)
        self.assertIsNone(res)
        self.assertIn(-100123456, _supplier_neg_cache)

    def test_forward_accounts_db_operations(self):
        """Forward accounts repository supports add, list, get, and delete."""
        a1_id = db.add_forward_account(
            "session_alpha", phone="+1111111111", username="alpha_user", display_name="Alpha", db_path=self._test_db
        )
        self.assertIsNotNone(a1_id)
        a2_id = db.add_forward_account(
            "session_beta", phone="+2222222222", username="beta_user", display_name="Beta", db_path=self._test_db
        )
        self.assertIsNotNone(a2_id)

        all_accts = db.list_forward_accounts(db_path=self._test_db)
        self.assertEqual(len(all_accts), 2)
        sessions = [a["session_name"] for a in all_accts]
        self.assertIn("session_alpha", sessions)
        self.assertIn("session_beta", sessions)

        by_s = next((a for a in all_accts if a["session_name"] == "session_alpha"), None)
        self.assertIsNotNone(by_s)
        self.assertEqual(by_s["username"], "alpha_user")

        del_ok = db.delete_forward_account(a1_id, db_path=self._test_db)
        self.assertTrue(del_ok)
        rem = db.list_forward_accounts(db_path=self._test_db)
        self.assertEqual(len(rem), 1)
        self.assertEqual(rem[0]["session_name"], "session_beta")

    def test_forward_queue_cascading_failover(self):
        """When account #1 is banned/forbidden in a group, account #2 takes over and succeeds."""
        import main
        from telethon.errors import ChatWriteForbiddenError

        db_path = self._test_db
        dest_id = db.add_destination("@cascade_group", title="Cascade Group", db_path=db_path)
        db.queue_forwarding(1, "@mainchan", 777, db_path=db_path)

        calls_1 = []
        calls_2 = []

        class FakeFwd1:
            def is_connected(self):
                return True
            async def forward_messages(self, entity, messages, from_peer):
                calls_1.append((entity, messages))
                raise ChatWriteForbiddenError(request=None)
            async def get_dialogs(self, limit=50):
                return []

        class FakeFwd2:
            def is_connected(self):
                return True
            async def forward_messages(self, entity, messages, from_peer):
                calls_2.append((entity, messages))
                fake_msg = _types.SimpleNamespace(id=8888)
                return [fake_msg]
            async def get_dialogs(self, limit=50):
                return []

        fwd1 = FakeFwd1()
        fwd2 = FakeFwd2()

        old_default = db.DEFAULT_DB_PATH
        old_restrict = main.FORWARD_SESSION_RESTRICT
        db.DEFAULT_DB_PATH = db_path
        main.FORWARD_SESSION_RESTRICT = False
        try:
            asyncio.run(main._drain_forward_queue(client=None, forward_client=[fwd1, fwd2]))
        finally:
            db.DEFAULT_DB_PATH = old_default
            main.FORWARD_SESSION_RESTRICT = old_restrict

        # Account 1 was tried and failed
        self.assertEqual(len(calls_1), 1)
        # Account 2 was tried and succeeded
        self.assertEqual(len(calls_2), 1)

        # Check DB: row is marked 'forwarded' with msg id 8888!
        pending = db.get_pending_forwardings(10, db_path=db_path)
        self.assertEqual(len(pending), 0)

        with db.db_session(db_path) as conn:
            row = conn.execute("SELECT status, destination_message_id FROM forwardings WHERE destination_id = ?", (dest_id,)).fetchone()
            self.assertEqual(row["status"], "forwarded")
            self.assertEqual(row["destination_message_id"], 8888)

    def test_forward_queue_all_failover_marks_failed(self):
        """When all accounts fail in a group, row is marked failed."""
        import main
        from telethon.errors import ChatWriteForbiddenError

        db_path = self._test_db
        dest_id = db.add_destination("@all_fail_group", title="Fail Group", db_path=db_path)
        db.queue_forwarding(1, "@mainchan", 778, db_path=db_path)

        class FailingFwd:
            def is_connected(self):
                return True
            async def forward_messages(self, entity, messages, from_peer):
                raise ChatWriteForbiddenError(request=None)
            async def get_dialogs(self, limit=50):
                return []

        old_default = db.DEFAULT_DB_PATH
        old_restrict = main.FORWARD_SESSION_RESTRICT
        db.DEFAULT_DB_PATH = db_path
        main.FORWARD_SESSION_RESTRICT = False
        try:
            asyncio.run(main._drain_forward_queue(client=None, forward_client=[FailingFwd(), FailingFwd()]))
        finally:
            db.DEFAULT_DB_PATH = old_default
            main.FORWARD_SESSION_RESTRICT = old_restrict

        with db.db_session(db_path) as conn:
            row = conn.execute("SELECT status FROM forwardings WHERE destination_id = ?", (dest_id,)).fetchone()
            self.assertEqual(row["status"], "failed")

    def test_admin_bot_forward_clients_pool_management(self):
        """admin_bot manages pool of forward clients and renders dashboard."""
        import admin_bot

        class DummyClient:
            def __init__(self, name):
                self.name = name
            def is_connected(self):
                return True

        c1 = DummyClient("c1")
        c2 = DummyClient("c2")

        admin_bot.set_forward_clients([c1, c2])
        self.assertEqual(len(admin_bot.forward_clients_ref), 2)
        self.assertEqual(admin_bot.forward_client_ref, c1)

        c3 = DummyClient("c3")
        admin_bot.add_forward_client(c3)
        self.assertEqual(len(admin_bot.forward_clients_ref), 3)

        admin_bot.remove_forward_client(c1)
        self.assertEqual(len(admin_bot.forward_clients_ref), 2)
        self.assertEqual(admin_bot.forward_client_ref, c2)

        # Dashboard rendering
        db.add_forward_account("sess_1", phone="+12345", username="user1", display_name="User 1", db_path=self._test_db)
        text, buttons = asyncio.run(admin_bot._forwarders_menu_payload())
        self.assertIn("Forwarder Accounts Pool", text)
        self.assertTrue(any("Add" in getattr(b, "text", "") for row in buttons for b in row))

        # Cleanup
        admin_bot.set_forward_clients([])

    def test_forwarders_manager_phone_normalization_and_auth(self):
        import services.forwarders_manager as fwd_mgr

        # 1. Phone normalization
        ok, _, p1 = fwd_mgr.normalize_phone_number("+1234567890")
        self.assertTrue(ok)
        self.assertEqual(p1, "+1234567890")

        ok, _, p2 = fwd_mgr.normalize_phone_number("+1 (234) 567-890")
        self.assertTrue(ok)
        self.assertEqual(p2, "+1234567890")

        ok, _, p3 = fwd_mgr.normalize_phone_number("0044123456789")
        self.assertTrue(ok)
        self.assertEqual(p3, "+44123456789")

        ok, _, p4 = fwd_mgr.normalize_phone_number("96170123456")
        self.assertTrue(ok)
        self.assertEqual(p4, "+96170123456")

        # Local number starting with 0 without country code rejected
        ok, msg, _ = fwd_mgr.normalize_phone_number("0501234567")
        self.assertFalse(ok)
        self.assertIn("country code", msg.lower())

        # Too short rejected
        ok, msg, _ = fwd_mgr.normalize_phone_number("123")
        self.assertFalse(ok)

        # 2. Mocked login flow
        class MockSentCode:
            def __init__(self, code_type="app"):
                self.phone_code_hash = "fake_hash_123"
                self.timeout = 60
                if code_type == "app":
                    from telethon.tl.types.auth import SentCodeTypeApp
                    self.type = SentCodeTypeApp(length=5)
                else:
                    from telethon.tl.types.auth import SentCodeTypeSms
                    self.type = SentCodeTypeSms(length=5)

        class MockTeleClient:
            def __init__(self, *args, **kwargs):
                self.signed_in = False
                self.connected = False
            async def connect(self):
                self.connected = True
            def is_connected(self):
                return self.connected
            async def disconnect(self):
                self.connected = False
            async def send_code_request(self, phone):
                return MockSentCode("app")
            async def __call__(self, request):
                return MockSentCode("sms")
            async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
                self.signed_in = True
                return self
            async def get_me(self):
                class MockMe:
                    id = 111
                    username = "fwd_user"
                    first_name = "Forward"
                    last_name = "Account"
                    phone = "+1234567890"
                return MockMe()

        import tempfile
        test_dir = tempfile.mkdtemp()
        with unittest.mock.patch("services.forwarders_manager.create_forwarder_client", lambda *args, **kwargs: MockTeleClient()):
            admin_id = 999888
            ok, msg, code_hash = asyncio.run(
                fwd_mgr.start_login_flow(admin_id, "+1234567890", 1234, "hash", base_dir=test_dir)
            )
            self.assertTrue(ok)
            self.assertEqual(code_hash, "fake_hash_123")
            in_fl = fwd_mgr._in_flight_logins.get(admin_id)
            self.assertIsNotNone(in_fl)

            # Test Submit Code (with spaces and dashes from user)
            ok_code, status, cl = asyncio.run(fwd_mgr.submit_login_code(admin_id, "1 2 - 3 4 5"))
            self.assertTrue(ok_code)
            self.assertEqual(status, "SUCCESS")

            # Save and activate
            with unittest.mock.patch("services.forwarders_manager.db", db):
                acct = asyncio.run(fwd_mgr.save_and_activate_account(admin_id))
                self.assertIsNotNone(acct)
                self.assertEqual(acct["username"], "fwd_user")

            # Test QR login flow
            class MockQR:
                url = "tg://login?token=mock_token_123"
                async def wait(self, timeout=120.0):
                    return MockTeleClient()

            mock_cl = MockTeleClient()
            mock_cl.qr_login = unittest.mock.AsyncMock(return_value=MockQR())

            with unittest.mock.patch("services.forwarders_manager.create_forwarder_client", return_value=mock_cl):
                ok_qr, msg_qr, png_bytes = asyncio.run(
                    fwd_mgr.start_qr_login_flow(admin_id, 1234, "hash", base_dir=test_dir)
                )
                self.assertTrue(ok_qr)
                self.assertIsNotNone(png_bytes)
                self.assertGreater(len(png_bytes), 100)

                ok_wait, status_wait, cl_wait = asyncio.run(
                    fwd_mgr.wait_for_qr_login(admin_id)
                )
                self.assertTrue(ok_wait)
                self.assertEqual(status_wait, "SUCCESS")
