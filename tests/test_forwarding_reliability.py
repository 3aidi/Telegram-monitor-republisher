"""Reliability + forwarding batch: PEER_FLOOD breaker, no main fallback,
poison-row quarantine, FloodWait idempotence, round-robin distribution."""

import time as _time
import types as _types

from tests._common import *  # noqa: F401,F403

from telethon.errors import PeerFloodError

import main
import services.forwarding_health as forwarding_health
from services.forwarding_health import ForwardingHealth


def _flood(seconds):
    err = FloodWaitError.__new__(FloodWaitError)
    err.seconds = seconds
    return err


class _Sender:
    """Fake forwarder/main account. ``behavior(dest)`` may raise or return."""

    def __init__(self, name, behavior=None, scan_ok=True, delay=0.0, tracker=None):
        self.name = name
        self.behavior = behavior
        self.scan_ok = scan_ok
        self.delay = delay
        self.tracker = tracker
        self.calls = []
        self.sent = []

    async def forward_messages(self, to_entity, messages, from_peer):
        self.calls.append(to_entity)
        if self.tracker is not None:
            self.tracker["inflight"] += 1
            self.tracker["max"] = max(self.tracker["max"], self.tracker["inflight"])
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.behavior is not None:
                self.behavior(to_entity)
            self.sent.append(to_entity)
            return [_types.SimpleNamespace(id=9000 + len(self.sent))]
        finally:
            if self.tracker is not None:
                self.tracker["inflight"] -= 1

    async def get_messages(self, peer, limit=25):
        if not self.scan_ok:
            raise RuntimeError("cannot scan destination")
        return []

    async def get_dialogs(self, limit=50):
        return []

    def is_connected(self):
        return True


class _Bot:
    def __init__(self):
        self.sent = []

    async def send_message(self, peer, text, parse_mode=None, **kwargs):
        self.sent.append({"peer": peer, "text": text})
        return _types.SimpleNamespace(id=len(self.sent))


class TestForwardingReliability(unittest.TestCase):
    def setUp(self):
        forwarding_health.health.reset()
        self._old_default = db.DEFAULT_DB_PATH
        self._old_pool = main.forward_clients_pool
        self._saved = {
            name: getattr(main, name)
            for name in (
                "FORWARD_PACING_SECONDS",
                "FORWARD_FLOODWAIT_BUDGET_SECONDS",
                "FORWARD_SESSION_RESTRICT",
                "FORWARD_SESSION_NAMES",
                "FORWARD_SESSION_NAME",
                "ADMIN_USER_ID",
            )
        }
        main.FORWARD_PACING_SECONDS = 0
        main.FORWARD_SESSION_RESTRICT = False
        main.FORWARD_SESSION_NAMES = []
        main.FORWARD_SESSION_NAME = None
        main.ADMIN_USER_ID = 999888
        main.forward_clients_pool = []
        self._db_paths = []

    def tearDown(self):
        forwarding_health.health.reset()
        db.DEFAULT_DB_PATH = self._old_default
        main.forward_clients_pool = self._old_pool
        for name, value in self._saved.items():
            setattr(main, name, value)
        for path in self._db_paths:
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(path + suffix):
                    os.remove(path + suffix)

    def _fresh(self, name):
        path = fresh_db(name)
        self._db_paths.append(path)
        db.DEFAULT_DB_PATH = path
        return path

    def _queue(self, db_path, dests, msg_id=555):
        for dest in dests:
            db.add_destination(dest, f"G{dest}", db_path=db_path)
        db.queue_forwarding(1, "@mainchan", msg_id, db_path=db_path)

    def _rows(self, db_path):
        with db.db_session(db_path) as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT f.*, d.chat_id AS destination_chat_id FROM forwardings f "
                    "JOIN destinations d ON d.id = f.destination_id ORDER BY f.id"
                ).fetchall()
            ]

    # -- 1. PEER_FLOOD circuit breaker ------------------------------------
    def test_peer_flood_trips_breaker_alerts_and_falls_back(self):
        db_path = self._fresh("rel_peerflood.db")
        self._queue(db_path, ["-100101", "-100102"])

        def restricted(_dest):
            raise PeerFloodError(request=None)

        bad = _Sender("restricted-acct", restricted)
        good = _Sender("healthy-acct")
        bot = _Bot()
        asyncio.run(
            main._drain_forward_queue(None, [bad, good], bot_client=bot)
        )

        rows = self._rows(db_path)
        self.assertEqual([r["status"] for r in rows], ["forwarded", "forwarded"])
        self.assertEqual(len(bad.calls), 1, "restricted account tried once, then skipped")
        self.assertEqual(sorted(good.sent), [-100102, -100101])
        self.assertFalse(forwarding_health.health.is_available(bad))
        self.assertGreater(forwarding_health.health.cooldown_remaining(bad), 0)
        self.assertTrue(forwarding_health.health.is_available(good))
        alerts = [m for m in bot.sent if "PEER_FLOOD" in m["text"]]
        self.assertEqual(len(alerts), 1, "exactly one breaker alert")
        self.assertIn("restricted-acct", alerts[0]["text"])

        # Next post: breaker still open, restricted account not retried at all.
        db.queue_forwarding(2, "@mainchan", 556, db_path=db_path)
        asyncio.run(main._drain_forward_queue(None, [bad, good], bot_client=bot))
        self.assertEqual(len(bad.calls), 1)
        self.assertEqual(
            [r["status"] for r in self._rows(db_path)], ["forwarded"] * 4
        )
        self.assertEqual(len([m for m in bot.sent if "PEER_FLOOD" in m["text"]]), 1)

    def test_breaker_cooldown_expires(self):
        clock = {"now": 1000.0}
        health = ForwardingHealth(clock=lambda: clock["now"])
        acct = _Sender("acct")
        self.assertTrue(health.trip(acct, 60, "peer_flood"))
        self.assertFalse(health.trip(acct, 60, "peer_flood"), "no re-alert edge")
        self.assertFalse(health.is_available(acct))
        clock["now"] += 61
        self.assertTrue(health.is_available(acct))

    # -- 2. No silent main-account fallback --------------------------------
    def test_no_main_fallback_when_forwarders_unhealthy(self):
        db_path = self._fresh("rel_no_main.db")
        self._queue(db_path, ["-100201"])
        bad = _Sender("restricted-acct")
        forwarding_health.health.trip(bad, 3600, "peer_flood")
        main_sender = _Sender("main")
        bot = _Bot()

        asyncio.run(
            main._drain_forward_queue(main_sender, [bad], bot_client=bot)
        )

        self.assertEqual(main_sender.calls, [], "main account must not forward")
        self.assertEqual(bad.calls, [], "cooled-down account must not be tried")
        row = self._rows(db_path)[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["retry_count"], 0, "deferral keeps retry budget")
        self.assertIsNotNone(row["retry_at"])
        self.assertTrue(any("No healthy forwarder" in m["text"] for m in bot.sent))

    def test_no_main_fallback_when_forwarders_configured_but_disconnected(self):
        db_path = self._fresh("rel_no_main_disc.db")
        self._queue(db_path, ["-100202"])
        db.add_forward_account("forward_session", db_path=db_path)
        main_sender = _Sender("main")
        bot = _Bot()

        # Pool empty (sessions failed to connect), but a forwarder IS
        # configured in the DB: defer + alert, never shift onto main.
        asyncio.run(main._drain_forward_queue(main_sender, None, bot_client=bot))

        self.assertEqual(main_sender.calls, [])
        self.assertEqual(self._rows(db_path)[0]["status"], "pending")
        self.assertTrue(any("No healthy forwarder" in m["text"] for m in bot.sent))

    # -- 3. Poison approved row ---------------------------------------------
    def _add_approved(self, db_path, text, retry_count=0):
        now = datetime.now(timezone.utc).isoformat()
        with db.db_session(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO listings (supplier_id, source_message_id, status, "
                "raw_text, clean_text, retry_count, created_at, updated_at) "
                "VALUES (NULL, ?, 'approved', ?, ?, ?, ?, ?)",
                (abs(hash(text)) % 10**9, text, text, retry_count, now, now),
            )
            return cur.lastrowid

    def test_poison_row_backoff_then_quarantine_storage(self):
        db_path = self._fresh("rel_poison_db.db")
        lid = self._add_approved(db_path, "POISON")

        result = db.record_approved_publish_failure(
            lid, "boom", max_attempts=3, base_seconds=30, db_path=db_path
        )
        self.assertEqual(result["attempts"], 1)
        self.assertFalse(result["quarantined"])
        self.assertEqual(
            db.get_approved_listings_to_publish(db_path=db_path), [],
            "row in backoff is excluded, queue cannot hot-loop on it",
        )
        result = db.record_approved_publish_failure(
            lid, "boom", max_attempts=3, base_seconds=30, db_path=db_path
        )
        self.assertEqual(result["attempts"], 2)
        result = db.record_approved_publish_failure(
            lid, "boom", max_attempts=3, base_seconds=30, db_path=db_path
        )
        self.assertTrue(result["quarantined"])
        with db.db_session(db_path) as conn:
            row = dict(conn.execute(
                "SELECT status, last_error FROM listings WHERE id = ?", (lid,)
            ).fetchone())
        self.assertEqual(row["status"], "failed")
        self.assertIn("quarantined after 3", row["last_error"])

    def test_poison_row_does_not_stall_approved_queue_and_quarantines(self):
        db_path = self._fresh("rel_poison_worker.db")
        # One attempt away from the bound, queued BEFORE the healthy listing.
        poison_id = self._add_approved(
            db_path, "POISON listing body", retry_count=main.APPROVED_PUBLISH_MAX_ATTEMPTS - 1
        )
        good_id = self._add_approved(db_path, "healthy listing body")
        bot = _Bot()

        async def fake_publish(client, text, entities, listing=None):
            if "POISON" in text:
                raise RuntimeError("render exploded")
            return 4242

        old_publish = main.publish_to_destination
        main.publish_to_destination = fake_publish

        async def _run():
            stop = asyncio.Event()
            task = asyncio.create_task(
                main.approved_listings_worker(_Sender("main"), stop, bot)
            )
            try:
                deadline = _time.monotonic() + 5
                while _time.monotonic() < deadline:
                    with db.db_session(db_path) as conn:
                        states = {
                            r["id"]: r["status"]
                            for r in conn.execute(
                                "SELECT id, status FROM listings"
                            ).fetchall()
                        }
                    if states.get(good_id) == "published" and states.get(poison_id) == "failed":
                        break
                    await asyncio.sleep(0.05)
                return states
            finally:
                stop.set()
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        try:
            states = asyncio.run(_run())
        finally:
            main.publish_to_destination = old_publish

        self.assertEqual(states[good_id], "published", "queue continued past poison row")
        self.assertEqual(states[poison_id], "failed", "poison row quarantined")
        self.assertTrue(
            any("quarantined" in m["text"] for m in bot.sent),
            "admin alerted on quarantine",
        )

    # -- 4. FloodWait: no duplicates, resume only unsent ---------------------
    def test_floodwait_resume_only_unsent_no_duplicate(self):
        db_path = self._fresh("rel_flood_resume.db")
        self._queue(db_path, ["-100301"])
        main.FORWARD_FLOODWAIT_BUDGET_SECONDS = 1.0
        state = {"flood": True}

        def behavior(dest):
            if state["flood"] and dest == -100302:
                raise _flood(3600)

        acct = _Sender("acct-a", behavior)
        asyncio.run(main._drain_forward_queue(None, [acct]))
        self.assertEqual(self._rows(db_path)[0]["status"], "forwarded")

        # Second destination joins the same post; its forward flood-waits.
        db.add_destination("-100302", "G2", db_path=db_path)
        db.queue_forwarding(1, "@mainchan", 555, db_path=db_path)
        asyncio.run(main._drain_forward_queue(None, [acct]))

        rows = {r["destination_chat_id"]: r for r in self._rows(db_path)}
        self.assertEqual(rows["-100301"]["status"], "forwarded")
        self.assertEqual(rows["-100302"]["status"], "pending", "flooded dest deferred")
        self.assertEqual(rows["-100302"]["retry_count"], 0)
        self.assertFalse(forwarding_health.health.is_available(acct))

        # Cooldown over + flood cleared: only the unsent destination resumes.
        forwarding_health.health.reset()
        state["flood"] = False
        with db.db_session(db_path) as conn:
            conn.execute("UPDATE forwardings SET retry_at = NULL")
        asyncio.run(main._drain_forward_queue(None, [acct]))

        rows = {r["destination_chat_id"]: r for r in self._rows(db_path)}
        self.assertEqual(rows["-100302"]["status"], "forwarded")
        self.assertEqual(
            acct.sent.count(-100301), 1, "already-sent destination never re-sent"
        )
        self.assertEqual(acct.sent.count(-100302), 1)

        # A further drain is a no-op: sent rows are never attempted again.
        calls_before = len(acct.calls)
        asyncio.run(main._drain_forward_queue(None, [acct]))
        self.assertEqual(len(acct.calls), calls_before)

    def test_ambiguous_failure_unverifiable_does_not_fall_back(self):
        db_path = self._fresh("rel_ambiguous.db")
        self._queue(db_path, ["-100303"])

        def boom(_dest):
            raise RuntimeError("network timeout")

        first = _Sender("acct-a", boom, scan_ok=False)
        second = _Sender("acct-b")
        asyncio.run(main._drain_forward_queue(None, [first, second]))

        self.assertEqual(second.calls, [], "unverified fallback would risk a duplicate")
        row = self._rows(db_path)[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["error"], "stale_claim_reset")

        # Next drain verifies first (absent), then delivers exactly once.
        with db.db_session(db_path) as conn:
            conn.execute("UPDATE forwardings SET retry_at = NULL")
        asyncio.run(main._drain_forward_queue(None, [first, second]))
        self.assertEqual(self._rows(db_path)[0]["status"], "forwarded")
        self.assertEqual(len(first.sent) + len(second.sent), 1)

    # -- 5. Round-robin distribution + pacing + fallback/skip ----------------
    def test_round_robin_distribution_parallel(self):
        db_path = self._fresh("rel_round_robin.db")
        dests = [f"-10040{i}" for i in range(6)]
        self._queue(db_path, dests)
        tracker = {"inflight": 0, "max": 0}
        accounts = [
            _Sender(f"acct-{i}", delay=0.05, tracker=tracker) for i in range(3)
        ]

        started = _time.monotonic()
        asyncio.run(main._drain_forward_queue(None, accounts))
        elapsed = _time.monotonic() - started

        self.assertEqual(
            [len(a.sent) for a in accounts], [2, 2, 2],
            "destinations distributed round-robin across healthy accounts",
        )
        self.assertGreaterEqual(tracker["max"], 3, "accounts forward in parallel")
        self.assertLess(elapsed, 0.25, "not one account serially doing all six")
        self.assertEqual(
            [r["status"] for r in self._rows(db_path)], ["forwarded"] * 6
        )

    def test_per_account_pacing_serializes_one_account(self):
        db_path = self._fresh("rel_pacing.db")
        self._queue(db_path, ["-100501", "-100502", "-100503"])
        main.FORWARD_PACING_SECONDS = 0.05
        acct = _Sender("acct-a")

        started = _time.monotonic()
        asyncio.run(main._drain_forward_queue(None, [acct]))
        elapsed = _time.monotonic() - started

        self.assertEqual(len(acct.sent), 3)
        self.assertGreaterEqual(elapsed, 0.09, "two pacing gaps between three sends")

    def test_fallback_then_skip_destination_after_all_accounts_fail(self):
        db_path = self._fresh("rel_fallback_skip.db")
        self._queue(db_path, ["-100601", "-100602"])

        def fail_a(dest):
            raise ChatWriteForbiddenError(request=None)

        def fail_b(dest):
            if dest == -100602:
                raise ChatWriteForbiddenError(request=None)

        acct_a = _Sender("acct-a", fail_a)
        acct_b = _Sender("acct-b", fail_b)
        asyncio.run(main._drain_forward_queue(None, [acct_a, acct_b]))

        rows = {r["destination_chat_id"]: r for r in self._rows(db_path)}
        self.assertEqual(rows["-100601"]["status"], "forwarded", "fallback delivered")
        self.assertEqual(
            rows["-100602"]["status"], "failed",
            "destination skipped/failed after every healthy account failed",
        )
        self.assertEqual(acct_b.sent, [-100601], "no duplicate deliveries")
