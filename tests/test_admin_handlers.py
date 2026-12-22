"""Tests: TestPhase5Handlers (split from test_system.py, asserts unchanged)."""

from tests._common import *  # noqa: F401,F403
from tests._common import _P5FakeBot, _P5FakeFwdFrom, _P5FakeMsg, _P5FakeUserClient


class TestPhase5Handlers(unittest.TestCase):
    """Real handler-level (never source-inspection) tests for the F1/F2/F3/F6
    fixes and the smaller Phase-4 items. Runs the ACTUAL nested admin handlers
    and ACTUAL main worker/recovery/drain functions against fake Telegram."""

    ADMIN = 777001

    def setUp(self):
        import admin_bot
        import main
        from pipeline import ingest as _ingest, workers as _workers

        self.admin_mod = admin_bot
        self.main_mod = main
        self.ingest_mod = _ingest
        self.workers_mod = _workers
        self._seq = next(_P5_SEQ)

        # ---- a FRESH database per test: every handler/worker call below routes
        # through db.DEFAULT_DB_PATH (db_path=None), so each test is fully
        # isolated from the shared TEST_DB and from every other test. ----
        self._db_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), f"test_p5_{self._seq}.db"
        )
        db.init_db(self._db_path)

        # ---- save state for tearDown ----
        self._old_admin_bot_id = admin_bot.ADMIN_USER_ID
        self._old_main_admin_id = main.ADMIN_USER_ID
        self._old_main_dest = main.DEST_CHANNEL
        self._old_admin_dest = admin_bot.DEST_CHANNEL
        self._old_main_grace = main.PUBLISH_CLAIM_GRACE_SECONDS
        self._old_contact = main.CONTACT_USERNAME
        self._old_db_default = db.DEFAULT_DB_PATH
        self._old_interval = publish_guard.PUBLISH_INTERVAL
        self._old_lock = publish_guard._publish_lock
        self._old_user_ref = admin_bot.user_client_ref

        # ---- isolate from the rest of the suite ----
        db.DEFAULT_DB_PATH = self._db_path
        publish_guard.set_publish_interval(0.0)
        publish_guard._publish_lock = asyncio.Lock()
        admin_bot.ADMIN_USER_ID = self.ADMIN
        main.ADMIN_USER_ID = self.ADMIN
        main.DEST_CHANNEL = "-1007770001"
        admin_bot.DEST_CHANNEL = "-1007770001"
        main.PUBLISH_CLAIM_GRACE_SECONDS = 300
        # Pin the contact line: published posts only carry it when
        # CONTACT_USERNAME is set, and the suite must not depend on the
        # ambient .env of whoever runs it (CI has none).
        main.CONTACT_USERNAME = "testcontact"
        admin_bot._wizard_state.clear()
        admin_bot._drafts.clear()

        self.dest_chat = "-1007770001"
        self.dest_peer = -1007770001

        self.user_client = _P5FakeUserClient()
        admin_bot.set_user_client(self.user_client)
        self.bot = _P5FakeBot()
        admin_bot.setup_admin_handlers(self.bot)

    def tearDown(self):
        import admin_bot
        import main

        admin_bot.set_user_client(self._old_user_ref)
        admin_bot._wizard_state.clear()
        admin_bot._drafts.clear()
        admin_bot.ADMIN_USER_ID = self._old_admin_bot_id
        main.ADMIN_USER_ID = self._old_main_admin_id
        main.DEST_CHANNEL = self._old_main_dest
        admin_bot.DEST_CHANNEL = self._old_admin_dest
        main.PUBLISH_CLAIM_GRACE_SECONDS = self._old_main_grace
        main.CONTACT_USERNAME = self._old_contact
        db.DEFAULT_DB_PATH = self._old_db_default
        publish_guard.set_publish_interval(self._old_interval)
        publish_guard._publish_lock = self._old_lock
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self._db_path + suffix)
            except OSError:
                pass

    # ---------------- helpers ----------------------------------------
    def _new_supplier_id(self, label):
        chan = next(_P5_SUPPLIER_CHANNELS)
        return db.add_supplier(
            f"@p5_{label}_{self._seq}",
            channel_id=-1008830000 + chan,
        )

    def _add_supplier(self, label):
        self._new_supplier_id(label)
        return db.get_supplier_by_chat(username=f"p5_{label}_{self._seq}")

    def _src_id(self):
        return 510000 + self._seq * 1000 + self._seq

    def _add_listing(self, status="pending_approval", text="WTS Bybit verified account $100",
                     supplier_id=None, src_msg_id=None):
        if supplier_id is None:
            supplier_id = self._new_supplier_id(f"l{self._seq}")
        if src_msg_id is None:
            src_msg_id = self._src_id()
        return db.insert_listing(
            supplier_id,
            src_msg_id,
            game_name="Bybit",
            rank_tier=None,
            status=status,
            raw_text=text,
            clean_text=text,
            fingerprint=db.make_listing_fingerprint(text, price=100.0),
        )

    def _add_destination(self):
        chat = f"-10077700{40 + self._seq}"
        db.add_destination(chat, f"Dest{self._seq}")
        return chat

    def _forward_rows(self, listing_id):
        with db.db_session() as conn:
            rows = conn.execute(
                "SELECT * FROM forwardings WHERE listing_id = ?", (listing_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def _release_hold(self):
        """Force every held listing's quarantine to have expired.

        QUARANTINE: ingest only parks a row as 'held'; the real 100s wait is
        exercised by the held-listings worker, not by unit tests. Tests that want
        a final decision call this so drain_held_listings picks the row up.
        """
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        with db.db_session() as conn:
            conn.execute(
                "UPDATE listings SET hold_until = ? WHERE status = 'held'", (past,)
            )

    async def _ingest_and_drain(self, sup, msg, limit=50):
        """Run the FULL pipeline for one message: ingest, then drain the hold.

        Mirrors production end-to-end (Telegram event -> quarantine -> claim ->
        decide) without waiting out the real hold, so a test asserting a final
        status exercises the same code path the worker runs.
        """
        await self.ingest_mod._process_supplier_message(
            self.user_client, self.bot, sup, msg
        )
        self._release_hold()
        return await self.workers_mod.drain_held_listings(
            self.user_client, self.bot, limit
        )

    def _age_row(self, table, row_id, seconds=400):
        old = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        with db.db_session() as conn:
            conn.execute(f"UPDATE {table} SET updated_at = ? WHERE id = ?", (old, row_id))

    def _age_created(self, table, row_id, seconds=400):
        """Backdate created_at.

        Dedup windows are measured from created_at (when the message arrived),
        not updated_at, so ageing a row out of a dedup window needs this.
        """
        old = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
        with db.db_session() as conn:
            conn.execute(
                f"UPDATE {table} SET created_at = ? WHERE id = ?", (old, row_id)
            )

    async def _drain_worker_once(self, client):
        """Run one full iteration of the real approved_listings_worker loop and
        then stop it (the loop always processes BEFORE waiting on stop)."""
        stop = asyncio.Event()
        task = asyncio.create_task(self.main_mod.approved_listings_worker(client, stop, None))
        deadline = time.time() + 10
        while time.time() < deadline:
            if client.sent or not db.get_approved_listings_to_publish():
                break
            await asyncio.sleep(0.02)
        stop.set()
        await asyncio.wait_for(task, timeout=10)

    # ---------------- publish-once crash windows (F3) ----------------
    def test_two_workers_cannot_both_claim_a_listing(self):
        """A second claim on the same listing loses atomically — the once-only
        guard that stops two workers (or a worker + admin) double-publishing."""
        lid = self._add_listing(status="approved")
        pn = db.next_post_number()
        self.assertTrue(db.claim_listing_for_publish(lid, pn))
        self.assertFalse(
            db.claim_listing_for_publish(lid, pn + 1),
            "the second claimer must lose",
        )
        self.assertEqual(db.get_approved_listings_to_publish(), [],
                         "claimed rows must not be re-drainable")
        self.assertTrue(db.release_publish_claim(lid))
        reopened = db.get_approved_listings_to_publish()
        self.assertEqual([r["id"] for r in reopened], [lid],
                         "releasing the claim must put the listing back on the queue")

    # ---------------- Dedup quarantine + rejection memory ----------------

    def test_quarantine_burst_collapses_to_one_publish_and_one_alert(self):
        """Five identical re-posts inside the quarantine window produce exactly
        ONE publish, four skipped_duplicate rows pointing at the winner, and a
        SINGLE grouped admin card. This is the failure the quarantine exists to
        stop: the old decide-on-arrival pipeline published the first copy before
        its twins had even landed, then flooded the admin with per-copy alerts."""

        async def _run():
            self._add_destination()
            sup = self._add_supplier("burst_src")
            chat = _types.SimpleNamespace(id=-1009990009)
            text = "WTS Bybit verified account $250"

            for i in range(5):
                msg = _P5FakeMsg(700000 + self._seq * 10 + i, text=text,
                                 media=None, chat=chat)
                await self.ingest_mod._process_supplier_message(
                    self.user_client, self.bot, sup, msg
                )

            rows = [
                db.get_listing_by_source(sup["id"], 700000 + self._seq * 10 + i)
                for i in range(5)
            ]
            self.assertTrue(all(r is not None for r in rows))
            self.assertTrue(
                all(r["status"] == "held" for r in rows),
                "ingest only parks rows; nothing is decided on arrival",
            )

            self._release_hold()
            await self.workers_mod.drain_held_listings(self.user_client, self.bot, 50)

            rows = [db.get_listing_by_id(r["id"]) for r in rows]
            dupes = [r for r in rows if r["status"] == "skipped_duplicate"]
            kept = [r for r in rows if r["status"] != "skipped_duplicate"]
            self.assertEqual(
                len(dupes), 4, "four of the five identical copies must be dropped"
            )
            self.assertEqual(
                len(kept), 1, "exactly one copy may survive a burst"
            )
            self.assertLessEqual(
                len(self.user_client.sent), 1,
                "at most one send may leave the burst (0 here: with AI "
                "unavailable the survivor routes to manual review, which is "
                "still the point — the other four never get a send)",
            )

            # Whichever copy survived, the four dropped ones point at it and it
            # is the OLDEST id: arrival order decides, not drain timing.
            winner = kept[0]["id"]
            self.assertEqual(winner, min(r["id"] for r in rows))
            self.assertTrue(
                all(r["duplicate_of"] == winner for r in dupes),
                "every dropped copy must point at the listing that was kept",
            )

            alerts = [
                m for m in self.bot.sent
                if "Duplicate burst collapsed" in m.get("text", "")
            ]
            self.assertEqual(
                len(alerts), 1,
                "a burst of five must raise ONE grouped alert, not five",
            )
            for r in dupes:
                self.assertIn(f"#{r['id']}", alerts[0]["text"])
            self.assertIn(f"#{winner}", alerts[0]["text"])

        asyncio.run(_run())

    def test_rejected_listing_blocks_an_identical_repost_within_memory_window(self):
        """An admin rejection must suppress an identical held re-post for
        REJECT_MEMORY_MINUTES (3h) via claim_held_listing — the gap that let #95
        publish 1m43s after #94 was rejected. A rejection older than the window
        does not block."""

        async def _run():
            sup = self._add_supplier("reject_src")
            text = "WTS Bybit account $100"
            fp = db.make_listing_fingerprint(text, price=100.0)
            src_id = 710000 + self._seq * 10

            rejected = db.insert_listing(
                sup["id"], src_id, game_name="Bybit", rank_tier=None,
                status="rejected", raw_text=text, clean_text=text,
                fingerprint=fp,
            )
            db.update_listing_status(rejected, "rejected")
            # Dedup windows run from created_at, so backdate arrival time.
            self._age_created("listings", rejected, seconds=60 * 60)  # 1h old

            repost_within_window = db.insert_listing(
                sup["id"], src_id + 1, game_name="Bybit", rank_tier=None,
                status="held", raw_text=text, clean_text=text,
                fingerprint=fp,
            )
            self.assertEqual(
                db.claim_held_listing(repost_within_window, hours=8),
                rejected,
                "a 1h-old rejection must block the held re-post in claim_held_listing",
            )
            db.mark_duplicate_of(repost_within_window, rejected)

            # Past the 3h rejection memory (even inside the 8h DEDUP_HOURS window)
            # a fresh copy wins its claim again.
            self._age_created("listings", rejected, seconds=60 * 60 * 4)
            repost_after_window = db.insert_listing(
                sup["id"], src_id + 2, game_name="Bybit", rank_tier=None,
                status="held", raw_text=text, clean_text=text,
                fingerprint=fp,
            )
            self.assertEqual(
                db.claim_held_listing(repost_after_window, hours=8),
                repost_after_window,
                "a 4h-old rejection must have aged out of REJECT_MEMORY_MINUTES",
            )

        asyncio.run(_run())

    def test_admin_skip_blocks_repost_end_to_end_within_reject_memory_window(self):
        """End-to-end R4 regression: tapping Skip on a pending listing marks it
        skipped_admin, which blocks an identical repost through _ingest_and_drain
        within REJECT_MEMORY_MINUTES and allows it once the window expires."""

        async def _run():
            sup = self._add_supplier("admin_skip_mem_src")
            chat = _types.SimpleNamespace(id=-1009990042)
            text = "WTB Wise Business verified account EU $150"
            base_id = 715000 + self._seq * 10

            first = db.insert_listing(
                sup["id"], base_id, game_name="Wise", rank_tier=None,
                status="pending_approval", raw_text=text, clean_text=text,
                fingerprint=db.make_listing_fingerprint(text, price=150.0),
            )
            await _dispatch_callback(self.bot, f"skip:{first}", self.ADMIN)
            self.assertEqual(db.get_listing_by_id(first)["status"], "skipped_admin")

            # Identical repost arrives 30 minutes later (< 180m window) -> blocked!
            self._age_created("listings", first, seconds=30 * 60)
            msg_blocked = _P5FakeMsg(base_id + 1, text=text, media=None, chat=chat)
            await self._ingest_and_drain(sup, msg_blocked)

            blocked_row = db.get_listing_by_source(sup["id"], base_id + 1)
            self.assertIsNotNone(blocked_row)
            self.assertEqual(blocked_row["status"], "skipped_duplicate")
            self.assertEqual(blocked_row["duplicate_of"], first)
            self.assertEqual(self.user_client.sent, [])

            # Once the admin skip is 4h old (> 180m window), a new repost claims cleanly.
            self._age_created("listings", first, seconds=4 * 3600)
            repost_due = db.insert_listing(
                sup["id"], base_id + 2, game_name="Wise", rank_tier=None,
                status="held", raw_text=text, clean_text=text,
                fingerprint=db.make_listing_fingerprint(text, price=150.0),
            )
            self.assertEqual(db.claim_held_listing(repost_due, hours=8), repost_due)

        asyncio.run(_run())

    def test_null_fingerprint_never_dedups(self):
        """Rows with no fingerprint (unparseable price/text) must never block or
        be blocked — otherwise legacy rows would silently swallow fresh posts."""

        sup = self._add_supplier("nullfp_src")
        a = db.insert_listing(
            sup["id"], 720000 + self._seq, game_name=None, rank_tier=None,
            status="published", raw_text="WTS something", clean_text="WTS something",
            fingerprint=None,
        )
        db.update_listing_status(a, "published", published_message_id=1,
                                 post_number=1)
        held_null = db.insert_listing(
            sup["id"], 720002 + self._seq, game_name=None, rank_tier=None,
            status="held", raw_text="WTS something", clean_text="WTS something",
            fingerprint=None,
        )
        self.assertEqual(
            db.claim_held_listing(held_null, hours=8),
            held_null,
            "a null fingerprint must never be blocked in claim_held_listing",
        )
        self.assertTrue(
            db.claim_listing_for_publish(
                db.insert_listing(
                    sup["id"], 720001 + self._seq, game_name=None, rank_tier=None,
                    status="approved", raw_text="WTS something",
                    clean_text="WTS something", fingerprint=None,
                ),
                db.next_post_number(), 8,
            ),
            "a null fingerprint must never be blocked by another null fingerprint",
        )
        ok, twin = db.assert_still_unique(a, 8)
        self.assertTrue(ok)
        self.assertIsNone(twin)

    def test_publish_claim_is_the_atomic_final_dedup_gate(self):
        """Two identical listings both sitting in the review queue: the publish
        claim itself must let only one through, closing the TOCTOU window where
        admin-Approve and the worker both read 'no twin' and both sent."""

        text = "WTS Bybit verified account $500"
        sup_id = self._new_supplier_id(f"gate{self._seq}")
        first = self._add_listing(status="approved", text=text, supplier_id=sup_id,
                                  src_msg_id=self._src_id())
        twin = self._add_listing(status="approved", text=text, supplier_id=sup_id,
                                 src_msg_id=self._src_id() + 1)
        self.assertNotEqual(
            first, twin,
            "the fixture must create two genuinely distinct rows",
        )

        pn = db.next_post_number()
        self.assertTrue(
            db.claim_listing_for_publish(first, pn, 8),
            "the first claimer wins",
        )
        self.assertFalse(
            db.claim_listing_for_publish(twin, pn + 1, 8),
            "an identical copy must not also claim — even from a different path",
        )
        self.assertEqual(
            db.get_earlier_duplicate_twin(twin, 8), first,
            "the loser must be able to name the twin that beat it",
        )
        # A plain double-claim on the SAME row is not a duplicate.
        self.assertIsNone(
            db.get_earlier_duplicate_twin(first, 8),
            "a listing must never be its own twin",
        )

    def test_review_queue_twin_blocked_when_copied_while_awaiting_admin(self):
        """A listing that sat in the review queue for hours must not publish if
        an identical copy shipped in the meantime (dedup used to run at ingest
        only, so this case published with no check at all)."""

        text = "WTS Bybit verified account $700"
        sup_id = self._new_supplier_id(f"q{self._seq}")
        old = self._add_listing(status="approved", text=text, supplier_id=sup_id,
                                src_msg_id=self._src_id())
        twin = self._add_listing(status="pending_review", text=text,
                                 supplier_id=sup_id, src_msg_id=self._src_id() + 1)
        self.assertNotEqual(old, twin)

        self.assertTrue(db.claim_listing_for_publish(old, db.next_post_number(), 8))
        db.update_listing_status(old, "published", published_message_id=555,
                                 post_number=1)

        ok, winner = db.assert_still_unique(twin, 8)
        self.assertFalse(ok, "the twin must be blocked by the published copy")
        self.assertEqual(winner, old)
        self.assertFalse(
            db.claim_listing_for_publish(twin, db.next_post_number(), 8),
            "and the claim must refuse it even if the pre-check were bypassed",
        )

    def test_stale_claim_with_message_verified_recovered_no_resend(self):
        """Claim -> send lands -> process crashes before bookkeeping. Recovery
        must verify the exact deterministic text on the channel and record it as
        published — NEVER send a second copy."""

        async def _run():
            lid = self._add_listing(status="approved")
            pn = db.next_post_number()
            self.assertTrue(db.claim_listing_for_publish(lid, pn))
            self._age_row("listings", lid)

            self.main_mod.PUBLISH_CLAIM_GRACE_SECONDS = 0
            listing = db.get_listing_by_id(lid)
            content_lines = [
                ln.strip() for ln in (listing["clean_text"] or "").split("\n") if ln.strip()
            ]
            expected_text, _ = parser.build_ai_message(
                content_lines=content_lines,
                platform=None,
                contact_username=self.main_mod.CONTACT_USERNAME,
                post_number=pn,
                source_text=None,
            )
            self.user_client.set_channel(self.dest_peer, [_P5FakeMsg(55555, text=expected_text)])

            await self.workers_mod._recover_stale_publish_claims(self.user_client)

            row = db.get_listing_by_id(lid)
            self.assertEqual(row["status"], "published")
            self.assertEqual(row["published_message_id"], 55555)
            self.assertIsNotNone(row["post_number"])
            self.assertEqual(self.user_client.sent, [],
                             "recovery must never re-send an already-landed post")

        asyncio.run(_run())

    def test_stale_claim_without_message_released_for_retry(self):
        """Claim -> crash before the send left the app. Recovery finds nothing on
        the channel and releases the claim so the normal drain republishes it."""

        async def _run():
            lid = self._add_listing(status="approved")
            pn = db.next_post_number()
            self.assertTrue(db.claim_listing_for_publish(lid, pn))
            self._age_row("listings", lid)
            self.main_mod.PUBLISH_CLAIM_GRACE_SECONDS = 0

            await self.workers_mod._recover_stale_publish_claims(self.user_client)

            row = db.get_listing_by_id(lid)
            self.assertEqual(row["status"], "approved", "claim must be released")
            self.assertIsNone(row["published_message_id"])
            self.assertEqual(self.user_client.sent, [])
            self.assertEqual(
                [r["id"] for r in db.get_approved_listings_to_publish()],
                [lid],
            )

        asyncio.run(_run())

    def test_worker_publishes_approved_listing_once(self):
        """A full real worker tick publishes one approved listing exactly once
        and a second tick must not re-publish it."""

        async def _run():
            self._add_destination()
            lid = self._add_listing(status="approved")
            # The order line is rendered from CONTACT_USERNAME, which is empty
            # unless the deployment sets it. Pin it here so the assertion below
            # does not depend on the environment the tests happen to run in.
            old_contact = self.main_mod.CONTACT_USERNAME
            self.main_mod.CONTACT_USERNAME = "@buyer"
            try:
                await self._drain_worker_once(self.user_client)
            finally:
                self.main_mod.CONTACT_USERNAME = old_contact

            row = db.get_listing_by_id(lid)
            self.assertEqual(row["status"], "published")
            self.assertEqual(len(self.user_client.sent), 1, "exactly one send")
            sent_text = self.user_client.sent[0]["text"]
            self.assertIn("DM", sent_text, "price must surface as DM, never as a number")
            self.assertIn("Contact  : @buyer", sent_text)
            self.assertNotRegex(sent_text, r"Price\s*\d",
                                "the structured price line must never carry a number")
            self.assertEqual(len(self._forward_rows(lid)), 1,
                             "one forwarding row per active destination")

            await self._drain_worker_once(self.user_client)
            self.assertEqual(len(self.user_client.sent), 1, "worker must not re-publish")

        asyncio.run(_run())

    def test_bookkeeping_failure_after_send_recovered_without_duplicate(self):
        """Publish ok -> DB bookkeeping fails twice (listing stuck 'publishing')
        -> restart -> recovery verifies the message and records it as published.
        Total Telegram sends across the whole saga: ONE."""

        async def _run():
            lid = self._add_listing(status="approved")
            with mock.patch.object(
                db, "update_listing_status",
                side_effect=[RuntimeError("db boom"), RuntimeError("db boom")],
            ):
                await self._drain_worker_once(self.user_client)

            row = db.get_listing_by_id(lid)
            self.assertEqual(row["status"], "publishing", "failed bookkeeping leaves the claim")
            self.assertEqual(len(self.user_client.sent), 1)

            self._age_row("listings", lid)
            self.main_mod.PUBLISH_CLAIM_GRACE_SECONDS = 0
            await self.workers_mod._recover_stale_publish_claims(self.user_client)

            row = db.get_listing_by_id(lid)
            self.assertEqual(row["status"], "published")
            self.assertIsNotNone(row["published_message_id"])
            self.assertEqual(len(self.user_client.sent), 1,
                             "recovery must never resend an already-landed post")

            await self._drain_worker_once(self.user_client)
            self.assertEqual(len(self.user_client.sent), 1)

        asyncio.run(_run())

    def test_admin_approve_and_worker_race_publishes_once(self):
        """Admin Approve wins the race (claims + publishes). A concurrent worker
        tick afterwards finds nothing to claim and never sends a second copy."""

        async def _run():
            lid = self._add_listing(status="pending_approval")
            await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)

            row = db.get_listing_by_id(lid)
            self.assertEqual(row["status"], "published")
            self.assertEqual(len(self.user_client.sent), 1)

            await self._drain_worker_once(self.user_client)
            self.assertEqual(len(self.user_client.sent), 1, "worker must stay silent")

            self.assertFalse(
                db.claim_listing_for_publish(lid, 99999),
                "the claim guard must reject a late worker claim on a published row",
            )

        asyncio.run(_run())

    # ---------------- forwarding claim (F6) --------------------------
    def _seed_published_and_forward(self, published_msg_id=556, post_number=9):
        dest_chat = self._add_destination()
        supplier_id = self._new_supplier_id(f"fw{self._seq}")
        lid = self._add_listing(status="published", supplier_id=supplier_id)
        db.update_listing_status(lid, "published", published_message_id=published_msg_id,
                                 post_number=post_number)
        db.queue_forwarding(lid, dest_chat, published_msg_id)
        rows = db.get_pending_forwardings()
        row = next(r for r in rows if r["published_message_id"] == published_msg_id)
        return lid, row["id"], row, dest_chat

    def test_forward_crash_recovery_verifies_and_does_not_resend(self):
        """Forward landed -> crash before bookkeeping -> row reset with the
        stale_claim_reset marker -> drain VERIFIES by fwd_from.channel_post and
        records it; the forward is NEVER sent a second time."""

        async def _run():
            lid, fid, _, dest_chat = self._seed_published_and_forward()
            self.assertTrue(db.claim_forwarding(fid))
            self._age_row("forwardings", fid)
            self.assertEqual(db.reset_stale_forward_claims(grace_seconds=0), 1)

            dest_peer = db.to_peer_reference(dest_chat)
            self.user_client.set_channel(
                dest_peer, [_P5FakeMsg(1234, fwd_from=_P5FakeFwdFrom(556))]
            )

            await self.main_mod._drain_forward_queue(self.user_client)

            self.assertEqual(self.user_client.forwarded, [],
                             "a verified landing must never be re-forwarded")
            rows = self._forward_rows(lid)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "forwarded")

        asyncio.run(_run())

    def test_forward_stale_without_match_forwarded_once(self):
        """Stale claim with the message provably ABSENT is forwarded exactly
        once and marked forwarded."""

        async def _run():
            lid, fid, _, _ = self._seed_published_and_forward()
            self.assertTrue(db.claim_forwarding(fid))
            self._age_row("forwardings", fid)
            self.assertEqual(db.reset_stale_forward_claims(grace_seconds=0), 1)

            await self.main_mod._drain_forward_queue(self.user_client)

            self.assertEqual(len(self.user_client.forwarded), 1, "absent -> re-forward once")
            rows = self._forward_rows(lid)
            self.assertEqual(rows[0]["status"], "forwarded")

        asyncio.run(_run())

    def test_forward_ambiguous_failure_verified_as_forwarded(self):
        """A lost-response forward error is VERIFIED against the destination: a
        match marks it forwarded (never re-sent by a retry)."""

        async def _run():
            lid, fid, _, dest_chat = self._seed_published_and_forward()
            dest_peer = db.to_peer_reference(dest_chat)
            self.user_client.set_channel(
                dest_peer, [_P5FakeMsg(4321, fwd_from=_P5FakeFwdFrom(556))]
            )
            self.user_client.fail_forward = RuntimeError("network timeout")

            await self.main_mod._drain_forward_queue(self.user_client)

            rows = self._forward_rows(lid)
            self.assertEqual(rows[0]["status"], "forwarded",
                             "verified landing after ambiguous error = forwarded")
            self.assertEqual(self.user_client.forward_calls, 1,
                             "one forward attempt happened before the failure")

        asyncio.run(_run())

    def test_forward_ambiguous_failure_not_on_dest_requeues(self):
        """Ambiguous failure + provably absent = transient mark_forward_failed:
        the row goes back to pending with a retry; never a permanent failure for
        a mere network timeout."""

        async def _run():
            lid, fid, _, _ = self._seed_published_and_forward()
            self.user_client.fail_forward = RuntimeError("network timeout")

            await self.main_mod._drain_forward_queue(self.user_client)

            with db.db_session() as conn:
                row = conn.execute("SELECT * FROM forwardings WHERE id = ?", (fid,)).fetchone()
            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["retry_count"], 1)
            self.assertIsNotNone(row["retry_at"])
            self.assertIn("network timeout", row["error"] or "")

        asyncio.run(_run())

    # ---------------- admin handlers (F1 / F2) -----------------------
    def test_admin_pending_command_renders_page_and_cards(self):
        """/pending renders exactly ONE review card (inbox mode) whose header
        carries the position indicator ('1/N'); there is no separate count banner
        anymore. Subsequent cards appear via _advance_review after each decision —
        there is no multi-card dump."""

        async def _run():
            lid = self._add_listing(status="pending_approval")
            ev = await _dispatch_message(self.bot, "/pending", self.ADMIN)
            self.assertTrue(
                any("📬 1/1 " in m["text"] for m in self.bot.sent),
                "review card header must carry the queue position",
            )
            self.assertFalse(
                any("listing(s) pending review" in m["text"] for m in self.bot.sent),
                "no count banner may be sent",
            )
            self.assertTrue(
                f"approve:{lid}" in _all_button_datas(self.bot),
                "the single review card must carry an Approve button",
            )
            # Exactly one card per /pending invocation (inbox, not a dump)
            approve_count = sum(
                1 for m in self.bot.sent
                if any(
                    any(getattr(b, 'data', b'').decode('utf-8', 'replace').startswith('approve:')
                        for b in (row if isinstance(row, list) else [row]))
                    for row in (m.get('buttons') or [])
                )
            )
            self.assertEqual(approve_count, 1, "inbox entry must show exactly ONE review card")
            self.assertEqual(ev._deleted, 1)

        asyncio.run(_run())

    def test_admin_home_pending_button_renders_page(self):
        """Tapping Pending on the home inline keyboard shows ONE review card
        (inbox mode — second F2 call site) with the position in its header."""

        async def _run():
            lid = self._add_listing(status="pending_approval")
            await _dispatch_callback(self.bot, "home:pending", self.ADMIN)
            self.assertTrue(
                any("📬 1/1 " in m["text"] for m in self.bot.sent),
                "review card header must carry the queue position",
            )
            self.assertFalse(
                any("listing(s) pending review" in m["text"] for m in self.bot.sent),
                "no count banner may be sent",
            )
            self.assertTrue(f"approve:{lid}" in _all_button_datas(self.bot),
                            "the single review card must carry an Approve button")

        asyncio.run(_run())

    def test_admin_pending_pagination_callback(self):
        """pend:page:N routes through the same inbox renderer (third F2 call site).
        The page argument is accepted for API compat but the inbox always starts
        from the oldest pending listing — one card is sent with its position."""

        async def _run():
            lid = self._add_listing(status="pending_approval")
            await _dispatch_callback(self.bot, "pend:page:0", self.ADMIN)
            self.assertTrue(
                any("📬 1/1 " in m["text"] for m in self.bot.sent),
                "review card header must carry the queue position",
            )
            self.assertFalse(
                any("listing(s) pending review" in m["text"] for m in self.bot.sent),
                "no count banner may be sent",
            )
            self.assertTrue(f"approve:{lid}" in _all_button_datas(self.bot),
                            "the single review card must be shown")

        asyncio.run(_run())

    def test_admin_preview_sends_replacement_before_delete(self):
        """👁️ Preview: the replacement preview is sent BEFORE the tapped card is
        deleted (no silent card loss). Regression for F1: the card's action
        buttons are built from the full listing dict."""

        async def _run():
            lid = self._add_listing(status="pending_review")
            ev = await _dispatch_callback(self.bot, f"preview:{lid}", self.ADMIN)
            self.assertIn("Building preview of Listing", ev.answers[-1])
            self.assertTrue(
                any(f"Preview of Listing #{lid}" in m["text"] for m in self.bot.sent),
                "replacement preview must be sent",
            )
            self.assertEqual(ev._deleted, 1)
            send_at = next(i for i, entry in enumerate(self.bot.log) if entry[0] == "send")
            delete_at = next(i for i, entry in enumerate(self.bot.log) if entry[0] == "event.delete")
            self.assertLess(send_at, delete_at, "send MUST happen before delete")
            data = _all_button_datas(self.bot)
            self.assertTrue(
                {f"edit:{lid}", f"approve:{lid}", f"skip:{lid}"} <= set(data),
                "the F1 fix must build Edit/Approve/Skip from the listing dict",
            )

        asyncio.run(_run())

    def test_admin_edit_draft_then_approve_publishes_draft(self):
        """The full wizard: Edit -> type a draft -> the draft preview carries
        a working Approve button (the second F1 call site) -> Approve publishes
        the DRAFT content, not the original."""

        async def _run():
            self._add_destination()
            lid = self._add_listing(status="pending_approval", text="WTS Bybit full $100")
            await _dispatch_callback(self.bot, f"edit:{lid}", self.ADMIN)

            ev = await _dispatch_wizard(self.bot, "KYC CURVE PAY\nANY EU", self.ADMIN)
            draft_card = ev.replies[-1]
            self.assertIn("Draft for Listing", draft_card["text"])
            self.assertIn(f"approve:{lid}",
                          [d for d in _button_datas({"buttons": draft_card["buttons"]})])
            self.assertEqual(admin_mod_drafts(), {lid: "KYC CURVE PAY\nANY EU"})

            await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)

            row = db.get_listing_by_id(lid)
            self.assertEqual(row["status"], "published")
            self.assertEqual(len(self.user_client.sent), 1)
            self.assertIn("KYC CURVE PAY", self.user_client.sent[0]["text"],
                          "Approving a drafted listing must publish the DRAFT")
            self.assertTrue(any("Published!" in m["text"] for m in self.bot.sent))

        asyncio.run(_run())

    def test_add_row_captures_custom_emoji_and_stores_them(self):
        """The ➕ Add Header row in the /headers list arms the capture (there is
        no /addheader command); the admin's very next message (3 real custom
        emoji, nothing else) is saved into the pool. The generic wizard
        fallback must NOT also claim that message."""

        async def _run():
            self._add_destination()
            await _dispatch_callback(self.bot, "headeradd", self.ADMIN)
            # The callback path replaces the message it was tapped on, so the
            # prompt lands in bot.sent rather than event.replies.
            self.assertIn("custom emoji", next(m["text"] for m in self.bot.sent
                                               if "custom emoji" in m["text"]))
            self.assertEqual(self.admin_mod._wizard_state.get(self.ADMIN),
                             {"step": "addheader"})

            msg = _emoji_message("WTB", [("W", 9001), ("T", 9002), ("B", 9003)])
            ev = await _dispatch_wizard(self.bot, "WTB", self.ADMIN, message=msg)
            self.assertNotIn(self.ADMIN, self.admin_mod._wizard_state,
                             "a consumed capture must disarm the wizard")
            self.assertIn("saved", ev.replies[-1]["text"].lower())

            saved = db.list_headers()
            self.assertEqual(len(saved), 1)
            self.assertEqual([p["doc_id"] for p in saved[0]["emoji"]],
                             [9001, 9002, 9003])
            self.assertEqual([p["alt"] for p in saved[0]["emoji"]], ["W", "T", "B"])
            # No draft may be created by the generic wizard on the same message.
            self.assertEqual(admin_mod_drafts(), {})

        asyncio.run(_run())

    def test_rejected_capture_offers_a_way_back(self):
        """The Home keyboard no longer has a Headers button, so a refused
        capture must still hand back a route out (➕ retry / 🏠 Home) instead of
        stranding the admin on a dead-end error message."""

        async def _run():
            await _dispatch_callback(self.bot, "headeradd", self.ADMIN)
            msg = _emoji_message("WT", [("W", 1), ("T", 2)])
            ev = await _dispatch_wizard(self.bot, "WT", self.ADMIN, message=msg)
            datas = [b.data.decode()
                     for row in (ev.replies[-1].get("buttons") or [])
                     for b in row]
            self.assertIn("headeradd", datas)
            self.assertIn("menu:home", datas)

        asyncio.run(_run())

    def test_capture_rejects_wrong_emoji_count(self):
        """Two emoji is not a header: the bot says so and stores nothing."""

        async def _run():
            await _dispatch_callback(self.bot, "headeradd", self.ADMIN)
            msg = _emoji_message("WT", [("W", 1), ("T", 2)])
            ev = await _dispatch_wizard(self.bot, "WT", self.ADMIN, message=msg)
            self.assertIn("exactly", ev.replies[-1]["text"])
            self.assertIn("custom emoji", ev.replies[-1]["text"])
            self.assertEqual(db.list_headers(), [])
            self.assertNotIn(self.ADMIN, self.admin_mod._wizard_state)

        asyncio.run(_run())

    def test_capture_rejects_emoji_glued_to_other_text(self):
        """Emoji plus a price must be refused, not silently half-saved."""

        async def _run():
            await _dispatch_callback(self.bot, "headeradd", self.ADMIN)
            msg = _emoji_message("WTB $50 dm me",
                                 [("W", 1), ("T", 2), ("B", 3)])
            ev = await _dispatch_wizard(self.bot, "WTB $50 dm me", self.ADMIN, message=msg)
            self.assertIn("other text", ev.replies[-1]["text"])
            self.assertIn("$50 dm me", ev.replies[-1]["text"])
            self.assertEqual(db.list_headers(), [])

        asyncio.run(_run())

    def test_headers_callback_deletes_and_relists(self):
        """The 🗑 row removes exactly that header and redraws the list."""

        async def _run():
            keep = db.add_header([{"alt": a, "doc_id": 10 + i} for i, a in enumerate("WTB")])
            doomed = db.add_header([{"alt": a, "doc_id": 20 + i} for i, a in enumerate("XYZ")])
            # First tap only asks, with a preview; nothing is deleted yet.
            await _dispatch_callback(self.bot, f"delheader:{doomed}", self.ADMIN)
            self.assertIsNotNone(db.get_header(doomed))
            ev = await _dispatch_callback(self.bot, f"delheader_yes:{doomed}", self.ADMIN)
            self.assertIsNone(db.get_header(doomed))
            self.assertIsNotNone(db.get_header(keep))
            self.assertEqual([h["id"] for h in db.list_headers()], [keep])
            self.assertTrue(any("deleted" in a for a in ev.answers), ev.answers)
            # The redrawn menu is sent to the chat (the callback edits in place
            # in the real bot, so the assertion is on what reached the chat).
            card = next(m for m in self.bot.sent if "Deleted header" in m["text"])
            card_datas = [b.data for row in card["buttons"] for b in row]
            # Redrawn list has the fixed Delete Header entry + Undo, no #n rows.
            self.assertIn(b"headerremove", card_datas)
            self.assertIn(f"undoheader:{doomed}".encode(), card_datas)
            self.assertNotIn(f"delheader:{keep}".encode(), card_datas)
            self.assertNotIn(f"delheader:{doomed}".encode(), card_datas)

        asyncio.run(_run())

    def test_headeradd_callback_arms_the_capture(self):
        async def _run():
            await _dispatch_callback(self.bot, "headeradd", self.ADMIN)
            self.assertEqual(self.admin_mod._wizard_state.get(self.ADMIN),
                             {"step": "addheader"})
            self.assertIn("custom emoji", next(m["text"] for m in self.bot.sent
                                               if "custom emoji" in m["text"]))

        asyncio.run(_run())

    def test_addheader_is_not_a_command(self):
        """Adding goes through the ➕ row, so no handler should answer the
        text /addheader — otherwise a removed command lingers as a half-working
        duplicate entry point."""
        import admin_bot

        # Telethon stores NewMessage(pattern=...) as a bound .match method,
        # so the way to ask "does this handler answer?" is to call it.
        def _matches(filt, text):
            pat = getattr(filt, "pattern", None)
            if pat is None:
                return False
            try:
                return pat(text) is not None
            except Exception:
                return False

        matching = [fn.__name__ for filt, fn in self.bot.new_message_handlers()
                    if _matches(filt, "/addheader")]
        self.assertEqual(matching, [])
        # …and it must not be advertised in the bot command menu either.
        menu = [c for c, _ in admin_bot.BOT_MENU]
        self.assertNotIn("addheader", menu)
        self.assertNotIn("headers", menu)
        # Every menu entry must still have a live handler behind it, so removing
        # a command can never leave a dead row in Telegram's menu.
        for cmd in menu:
            self.assertTrue(
                any(_matches(filt, f"/{cmd}") for filt, _ in self.bot.new_message_handlers()),
                f"/{cmd} is in the bot menu but no handler answers it",
            )

    def test_header_is_sticky_across_preview_and_approve(self):
        """The preview the admin sees must be the post that ships: both renders
        go through the same pinned header."""

        async def _run():
            self._add_destination()
            for d in (31, 32):
                db.add_header([{"alt": a, "doc_id": d * 100 + i}
                               for i, a in enumerate("WTB")])
            lid = self._add_listing(status="pending_approval", text="WTS Bybit full $100")

            await _dispatch_callback(self.bot, f"preview:{lid}", self.ADMIN)
            preview = next(m["text"] for m in self.bot.sent
                           if f"Preview of Listing #{lid}" in m["text"])
            pinned = db.get_listing_by_id(lid)["header_id"]
            self.assertIsNotNone(pinned, "preview must pin a header")
            header = db.get_header(pinned)
            self.assertEqual([p["doc_id"] for p in header["emoji"]], [3100, 3101, 3102]
                             if pinned == 1 else [3200, 3201, 3202])

            await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)
            sent = self.user_client.sent[0]["text"]
            self.assertEqual(db.get_listing_by_id(lid)["header_id"], pinned,
                             "approve must reuse the preview's header, not repick")
            # Same header line, same position, in both renders.
            self.assertIn("WTB", preview)
            self.assertIn("WTB", sent)
            self.assertEqual(sent.split("\n")[1], "WTB")

        asyncio.run(_run())

    def test_admin_wizard_cancel_drops_draft(self):

        async def _run():
            lid = self._add_listing(status="pending_approval", text="WTS Bybit full $100")
            await _dispatch_callback(self.bot, f"edit:{lid}", self.ADMIN)
            await _dispatch_wizard(self.bot, "KYC CURVE PAY\nANY EU", self.ADMIN)
            self.assertIn(lid, admin_mod_drafts())

            # Re-open the wizard (its prompt still carries the Cancel button)
            # and cancel there — the wizard's step is still 'edit'.
            await _dispatch_callback(self.bot, f"edit:{lid}", self.ADMIN)
            await _dispatch_callback(self.bot, "wiz:cancel", self.ADMIN)

            self.assertEqual(admin_mod_drafts(), {}, "cancel must clear the saved draft")
            await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)
            published_text = self.user_client.sent[0]["text"] if self.user_client.sent else ""
            self.assertNotIn("CURVE", published_text,
                             "stale draft must NOT be published after cancel")

        asyncio.run(_run())

    def test_admin_double_tap_approve_publishes_once(self):
        """Fast double-tap on Approve: the listing is claimed once, published
        once; the second tap is answered 'Already processed' and never sends."""

        async def _run():
            self._add_destination()
            lid = self._add_listing(status="pending_approval")
            await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)
            self.assertEqual(len(self.user_client.sent), 1)
            self.assertEqual(db.get_listing_by_id(lid)["status"], "published")

            ev = await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)
            self.assertTrue(any("Already processed" in a for a in ev.answers))
            self.assertEqual(len(self.user_client.sent), 1, "second tap must not re-publish")
            self.assertEqual(len(self._forward_rows(lid)), 1, "no duplicate forwarding rows")

        asyncio.run(_run())

    def test_admin_double_tap_skip_no_resend(self):
        """Double-tap Skip: the listing is skipped once; the second tap is
        answered 'Already processed' and nothing is ever published."""

        async def _run():
            lid = self._add_listing(status="pending_approval")
            await _dispatch_callback(self.bot, f"skip:{lid}", self.ADMIN)
            self.assertEqual(db.get_listing_by_id(lid)["status"], "skipped_admin")

            ev = await _dispatch_callback(self.bot, f"skip:{lid}", self.ADMIN)
            self.assertTrue(any("Already processed" in a for a in ev.answers))
            self.assertEqual(self.user_client.sent, [], "a skipped listing is never published")

        asyncio.run(_run())

    def test_admin_reskip_reopens_skipped_listing(self):
        """A skipped listing's Re-review button reopens it to pending_approval
        and re-sends the approval prompt card."""

        async def _run():
            sid = self._new_supplier_id(f"r{self._seq}")
            lid = self._add_listing(status="skipped_duplicate", supplier_id=sid)
            skip_id = db.log_skip(sid, self._src_id(), "duplicate", "noise")

            # First tap warns (reason/age) and does not resurrect anything.
            await _dispatch_callback(self.bot, f"reskip:{skip_id}", self.ADMIN)
            self.assertEqual(db.get_listing_by_id(lid)["status"], "skipped_duplicate")
            await _dispatch_callback(self.bot, f"reskip_yes:{skip_id}", self.ADMIN)

            self.assertEqual(db.get_listing_by_id(lid)["status"], "pending_approval")
            self.assertTrue(f"approve:{lid}" in _all_button_datas(self.bot),
                            "re-reopened listing must get a fresh approval card")

        asyncio.run(_run())

    def test_reopened_duplicate_manual_approve_publishes_once(self):
        """Duplicate-skipped -> Review anyway -> Approve must publish (human
        override), not loop back to skipped_duplicate; double approve no resend."""

        async def _run():
            self._add_destination()
            text = "WTS Bybit verified account $100"
            winner = self._add_listing(status="published", text=text)
            db.update_listing_status(winner, "published", published_message_id=4242)
            sid = self._new_supplier_id(f"d{self._seq}")
            lid = self._add_listing(status="skipped_duplicate", text=text, supplier_id=sid)
            skip_id = db.log_skip(sid, self._src_id(), "duplicate", text)

            await _dispatch_callback(self.bot, f"reskip_yes:{skip_id}", self.ADMIN)
            self.assertEqual(db.get_listing_by_id(lid)["manual_override"], 1)
            await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)

            self.assertEqual(db.get_listing_by_id(lid)["status"], "published")
            self.assertEqual(len(self.user_client.sent), 1)
            await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)
            self.assertEqual(len(self.user_client.sent), 1, "double approve must not re-publish")

        asyncio.run(_run())

    def test_non_override_duplicate_approve_still_blocked(self):
        """Without manual override, dedup at publish still blocks a twin."""

        async def _run():
            self._add_destination()
            text = "WTS Bybit verified account $100"
            winner = self._add_listing(status="published", text=text)
            db.update_listing_status(winner, "published", published_message_id=4343)
            sid = self._new_supplier_id(f"n{self._seq}")
            lid = self._add_listing(status="pending_approval", text=text, supplier_id=sid)
            await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)
            self.assertEqual(db.get_listing_by_id(lid)["status"], "skipped_duplicate")
            self.assertEqual(self.user_client.sent, [])

        asyncio.run(_run())

    def test_admin_stale_callback_for_unknown_listing(self):
        """A callback for a listing that no longer exists answers 'Listing not
        found' instead of crashing."""

        async def _run():
            ev = await _dispatch_callback(self.bot, "approve:999991", self.ADMIN)
            self.assertTrue(any("Listing not found" in a for a in ev.answers))
            self.assertEqual(self.user_client.sent, [])

        asyncio.run(_run())

    # ---------------- pipeline small fixes (Phase 4) --------------
    def test_media_only_post_routed_to_review_not_dropped(self):
        """An image/screenshot ad with no caption is NEVER silently dropped: it
        becomes a pending_review listing, gets an audit trail, a manual-review
        prompt for the admin, and produces NO forwarding work."""

        async def _run():
            sup = self._add_supplier("media_src")
            chat = _types.SimpleNamespace(id=-1009990001)
            msg = _P5FakeMsg(610000 + self._seq, text="", media=object(), chat=chat)

            await self._ingest_and_drain(sup, msg)

            listing = db.get_listing_by_source(sup["id"], 610000 + self._seq)
            self.assertIsNotNone(listing, "media-only posts must never be dropped")
            self.assertEqual(listing["status"], "pending_review")
            self.assertEqual(self.user_client.sent, [], "media-only posts are never auto-published")
            self.assertEqual(self._forward_rows(listing["id"]), [],
                             "monitoring events must never create forwarding work")

            with db.db_session() as conn:
                audits = conn.execute(
                    "SELECT COUNT(*) AS c FROM audit_log WHERE listing_id = ? AND action = 'media_only_review'",
                    (listing["id"],),
                ).fetchone()
            self.assertEqual(audits["c"], 1)

            self.assertTrue(
                any(f"Listing #{listing['id']}" in m["text"] for m in self.bot.sent),
                "admin must receive a manual-review prompt",
            )

        asyncio.run(_run())

    def test_textless_medialess_message_still_dropped(self):
        """Purely textless AND medialess noise remains dropped (an early return,
        so no listing row and no admin spam)."""

        async def _run():
            sup = self._add_supplier("textless_src")
            chat = _types.SimpleNamespace(id=123)
            msg = _P5FakeMsg(620000 + self._seq, text="", media=None, chat=chat)
            await self.ingest_mod._process_supplier_message(
                self.user_client, self.bot, sup, msg
            )
            self.assertIsNone(
                db.get_listing_by_source(sup["id"], 620000 + self._seq)
            )
            self.assertEqual(self.user_client.sent, [])

        asyncio.run(_run())

    def test_manual_routed_message_never_enters_forwarding_queue(self):
        """The forwarding queue is created ONLY by the successful-publish path.
        Processing arbitrary manual/channel content (here: a filter-skipped
        duplicate) must not create any forwarding rows or publishes."""

        async def _run():
            self._add_destination()
            sup = self._add_supplier("noise_src")
            chat = _types.SimpleNamespace(id=-1009990002)
            text = "WTS Bybit verified account $100"
            sup_id = sup["id"]
            sid_listing = db.insert_listing(
                sup_id, 630000 + self._seq, game_name="Bybit", rank_tier=None,
                status="published", raw_text=text, clean_text=text,
                fingerprint=db.make_listing_fingerprint(text, price=100.0),
            )
            db.update_listing_status(sid_listing, "published",
                                     published_message_id=700, post_number=70)

            msg = _P5FakeMsg(640000 + self._seq, text=text, media=None, chat=chat)
            await self._ingest_and_drain(sup, msg)

            new_listing = db.get_listing_by_source(sup_id, 640000 + self._seq)
            self.assertIsNotNone(new_listing)
            self.assertEqual(new_listing["status"], "skipped_duplicate")
            self.assertEqual(new_listing["duplicate_of"], sid_listing)
            self.assertEqual(self.user_client.sent, [], "never published")
            self.assertEqual(self._forward_rows(new_listing["id"]), [],
                             "skipped content must never be forwarded")
            # The admin gets ONE grouped card naming the winner that was kept
            # and the copy that was dropped, not a per-copy "skipped" line.
            dup_alerts = [
                m for m in self.bot.sent
                if "Duplicate burst collapsed" in m.get("text", "")
            ]
            self.assertEqual(
                len(dup_alerts), 1,
                "a duplicate burst must produce exactly one grouped alert",
            )
            self.assertIn(f"#{sid_listing}", dup_alerts[0]["text"])
            self.assertIn(f"#{new_listing['id']}", dup_alerts[0]["text"])

        asyncio.run(_run())

    def test_self_echo_guard_removed_message_is_processed(self):
        """Self-echo is no longer a skip reason: a message whose text carries the
        old destination-footer signature now flows through the normal pipeline
        (reaching the AI step) instead of being short-circuited as 'self_echo'."""

        async def _run():
            prev_chatter = self.main_mod.PRE_FILTER_CHATTER
            prev_analyze = self.main_mod.ai_rephraser.analyze_message
            self.main_mod.PRE_FILTER_CHATTER = False

            async def fake_analyze(text):
                return {"is_listing": False, "blocked": False, "block_reason": ""}

            self.main_mod.ai_rephraser.analyze_message = fake_analyze
            try:
                sup = self._add_supplier("echo_src")
                chat = _types.SimpleNamespace(id=-1009990003)
                text = "WTS Bybit full $100\nContact  : @fwfwdsf"
                msg = _P5FakeMsg(650000 + self._seq, text=text, media=None, chat=chat)
                await self._ingest_and_drain(sup, msg)

                listing = db.get_listing_by_source(sup["id"], 650000 + self._seq)
                self.assertIsNotNone(listing, "the self-echo-looking message must be processed")
                self.assertEqual(
                    listing["status"], "skipped_filter",
                    "it must reach the AI step and be classified, not short-circuited",
                )
                with db.db_session() as conn:
                    echo_skips = conn.execute(
                        "SELECT COUNT(*) AS c FROM skips WHERE reason = 'self_echo'"
                    ).fetchone()
                self.assertEqual(echo_skips["c"], 0, "'self_echo' must never be logged again")
                self.assertTrue(
                    any("Skipped — not_a_listing" in m.get("text", "") for m in self.bot.sent),
                    "admin must be DM'd on the AI not-a-listing skip",
                )
            finally:
                self.main_mod.ai_rephraser.analyze_message = prev_analyze
                self.main_mod.PRE_FILTER_CHATTER = prev_chatter

        asyncio.run(_run())

    def test_skip_chatter_notifies_admin(self):
        """The chatter pre-filter skip DMs the admin instead of being silent."""

        async def _run():
            prev_chatter = self.main_mod.PRE_FILTER_CHATTER
            self.main_mod.PRE_FILTER_CHATTER = True
            try:
                sup = self._add_supplier("chat_src")
                chat = _types.SimpleNamespace(id=-1009990004)
                msg = _P5FakeMsg(660000 + self._seq, text="Hi everyone, welcome!",
                                 media=None, chat=chat)
                await self._ingest_and_drain(sup, msg)

                listing = db.get_listing_by_source(sup["id"], 660000 + self._seq)
                self.assertIsNotNone(listing)
                self.assertEqual(listing["status"], "skipped_chatter")
                self.assertTrue(
                    any("Skipped — chatter" in m.get("text", "") for m in self.bot.sent),
                    "admin must be DM'd on a chatter skip",
                )
            finally:
                self.main_mod.PRE_FILTER_CHATTER = prev_chatter

        asyncio.run(_run())

    def test_next_post_number_fresh_db_race_safe(self):
        """next_post_number on a fresh database seeds its counter via ON CONFLICT
        (no PK violation on concurrent first callers) and always increments."""
        fresh = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "test_p5_next_post.db")
        try:
            db.init_db(fresh)
            self.assertEqual(db.next_post_number(db_path=fresh), 1)
            self.assertEqual(db.next_post_number(db_path=fresh), 2)
            self.assertEqual(db.next_post_number(db_path=fresh), 3)
        finally:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(fresh + suffix)
                except OSError:
                    pass

    # ---------------- Next-Pending Review inbox (Phase 6) -------------
    def _seed_two_pending(self, text_a="WTS Bybit full $100",
                          text_b="WTS Revolut account $150"):
        lid_a = self._add_listing(status="pending_approval", text=text_a)
        lid_b = self._add_listing(
            status="pending_approval", text=text_b,
            supplier_id=self._new_supplier_id(f"nb{self._seq}"),
        )
        return lid_a, lid_b

    def _sent_texts(self):
        return [m.get("text", "") for m in self.bot.sent]

    def _has_next_card(self, listing_id):
        return (
            f"approve:{listing_id}" in _all_button_datas(self.bot)
            and any("Next Review" in t for t in self._sent_texts())
        )

    def test_approve_advances_to_next_listing(self):
        """Approve publishes the current listing AND immediately shows the next
        pending listing's review card (the inbox flow)."""

        async def _run():
            self._add_destination()
            lid_a, lid_b = self._seed_two_pending()
            await _dispatch_callback(self.bot, f"approve:{lid_a}", self.ADMIN)

            row_a = db.get_listing_by_id(lid_a)
            self.assertEqual(row_a["status"], "published")
            self.assertEqual(len(self.user_client.sent), 1, "A published exactly once")
            self.assertTrue(
                any(f"#{lid_a} Published" in t for t in self._sent_texts()),
                "publish confirmation shown",
            )
            self.assertTrue(
                self._has_next_card(lid_b),
                "the next pending listing B must be surfaced automatically",
            )

        asyncio.run(_run())

    def test_skip_advances_to_next_listing(self):
        """Skip leaves the review queue, is logged + audited, never publishes,
        and the next listing is shown."""

        async def _run():
            lid_a, lid_b = self._seed_two_pending()
            await _dispatch_callback(self.bot, f"skip:{lid_a}", self.ADMIN)

            row_a = db.get_listing_by_id(lid_a)
            self.assertEqual(row_a["status"], "skipped_admin")
            self.assertEqual(self.user_client.sent, [], "skipped -> never published")
            with db.db_session() as conn:
                audit = conn.execute(
                    "SELECT COUNT(*) AS c FROM audit_log WHERE listing_id = ? AND action = 'skipped_admin'",
                    (lid_a,),
                ).fetchone()
                skip_row = conn.execute(
                    "SELECT COUNT(*) AS c FROM skips WHERE supplier_id = ? AND message_id = ?",
                    (row_a["supplier_id"], row_a["source_message_id"]),
                ).fetchone()
            self.assertEqual(audit["c"], 1, "skip must be audited")
            self.assertEqual(skip_row["c"], 1, "skip must be logged for the /skipped screen")
            self.assertTrue(
                self._has_next_card(lid_b),
                "the next pending listing B must be surfaced after a skip",
            )

        asyncio.run(_run())

    def test_review_position_counts_across_advances(self):
        """Each review card carries its position in the inbox: the /pending entry
        card reads '1/N' and every _advance_review card bumps it ('2/4', '3/4')."""

        async def _run():
            lids = [
                self._add_listing(
                    status="pending_approval",
                    text=f"WTS Bybit pos {i} $100",
                    supplier_id=self._new_supplier_id(f"pos{i}"),
                )
                for i in range(4)
            ]
            await _dispatch_message(self.bot, "/pending", self.ADMIN)
            self.assertTrue(
                any("📬 1/4 " in m["text"] for m in self.bot.sent),
                "entry card must show its position in the queue",
            )

            await _dispatch_callback(self.bot, f"skip:{lids[0]}", self.ADMIN)
            self.assertTrue(
                any("📬 Next Review · 2/4 " in m["text"] for m in self.bot.sent),
                "after one decision the next card must show an incremented position",
            )

            await _dispatch_callback(self.bot, f"skip:{lids[1]}", self.ADMIN)
            self.assertTrue(
                any("📬 Next Review · 3/4 " in m["text"] for m in self.bot.sent),
                "position must keep incrementing as the inbox advances",
            )

        asyncio.run(_run())

    def test_edit_save_advances_to_next_listing(self):
        """Edit -> type a draft -> Save (Approve) publishes the DRAFT and then
        shows the next pending listing."""

        async def _run():
            self._add_destination()
            lid_a, lid_b = self._seed_two_pending()
            await _dispatch_callback(self.bot, f"edit:{lid_a}", self.ADMIN)
            await _dispatch_wizard(self.bot, "KYC CURVE PAY\nANY EU", self.ADMIN)
            await _dispatch_callback(self.bot, f"approve:{lid_a}", self.ADMIN)

            self.assertEqual(db.get_listing_by_id(lid_a)["status"], "published")
            self.assertEqual(len(self.user_client.sent), 1)
            self.assertIn("KYC CURVE PAY", self.user_client.sent[0]["text"],
                          "the saved draft is what gets published")
            self.assertTrue(
                self._has_next_card(lid_b),
                "after saving an edit the inbox must advance to the next listing",
            )

        asyncio.run(_run())

    def test_no_pending_listings_after_action_shows_queue_finished(self):
        """When the queue empties after a decision, an explicit finished notice
        is shown instead of a listing card."""

        async def _run():
            self._add_destination()
            lid = self._add_listing(status="pending_approval")
            await _dispatch_callback(self.bot, f"approve:{lid}", self.ADMIN)

            texts = self._sent_texts()
            self.assertTrue(any("Review queue finished" in t for t in texts))
            self.assertTrue(any("No pending listings right now" in t for t in texts))
            self.assertFalse(any("Next Review" in t for t in texts),
                             "no card may be sent for an empty queue")

        asyncio.run(_run())

    def test_failed_publish_does_not_advance(self):
        """A provably-failed publish releases the claim and keeps the listing as
        the focus — the inbox must NOT advance as if it succeeded."""

        async def _run():
            self._add_destination()
            lid_a, lid_b = self._seed_two_pending()
            self.user_client.fail_send = RuntimeError("network timeout")

            await _dispatch_callback(self.bot, f"approve:{lid_a}", self.ADMIN)

            row_a = db.get_listing_by_id(lid_a)
            self.assertEqual(row_a["status"], "approved",
                             "claim released back to the worker queue")
            self.assertIsNone(row_a["published_message_id"])
            texts = self._sent_texts()
            self.assertTrue(any("Queued for retry" in t or "send failed" in t for t in texts))
            self.assertFalse(any("Next Review" in t for t in texts),
                             "failed publish must not advance the inbox")
            self.assertFalse(any("Review queue finished" in t for t in texts))
            self.assertNotIn(f"approve:{lid_b}", _all_button_datas(self.bot))

        asyncio.run(_run())

    def test_double_tap_approve_stays_safe_and_advances(self):
        """A second Approve tap on an already-published card never publishes
        again; it is answered 'Already processed' and the inbox still moves."""

        async def _run():
            self._add_destination()
            lid_a, lid_b = self._seed_two_pending()
            await _dispatch_callback(self.bot, f"approve:{lid_a}", self.ADMIN)
            self.assertEqual(len(self.user_client.sent), 1)

            ev2 = await _dispatch_callback(self.bot, f"approve:{lid_a}", self.ADMIN)

            self.assertTrue(any("Already processed" in a for a in ev2.answers),
                            "second tap must be answered, not re-published")
            self.assertEqual(len(self.user_client.sent), 1, "never a second publish")
            self.assertEqual(db.get_listing_by_id(lid_a)["status"], "published")
            self.assertEqual(len(self._forward_rows(lid_a)), 1, "no duplicate forward rows")
            self.assertTrue(
                self._has_next_card(lid_b),
                "the already-processed card still advances the inbox to the next listing",
            )

        asyncio.run(_run())
