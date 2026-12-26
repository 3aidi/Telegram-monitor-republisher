"""Package A+B identity/no-loss tests (audit F1,F2,F3,F5,F6,F7,F8,F9,F10,
F11,F18,F19,F21,F26-part,F28-part)."""

import asyncio
import os
import sqlite3
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import storage.db as db
import services.publish_guard as publish_guard


def _iso(dt):
    return dt.isoformat()


class IdentityNoLossBase(unittest.TestCase):
    def setUp(self):
        self._old_env_dest = os.environ.pop("DEST_CHANNEL", None)
        self._old_default = db.DEFAULT_DB_PATH
        fd, self.db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.db_path)
        db.init_db(self.db_path)
        db.DEFAULT_DB_PATH = self.db_path

    def tearDown(self):
        db.DEFAULT_DB_PATH = self._old_default
        if self._old_env_dest is not None:
            os.environ["DEST_CHANNEL"] = self._old_env_dest
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.db_path + suffix)
            except OSError:
                pass

    def sql(self, query, params=()):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(query, params).fetchall()
            conn.commit()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def make_listing(self, status="published", msg_id=100, chat="@mainchan",
                     src=1, published_at=None):
        lid = db.insert_listing(
            None, src, None, None, status, "body", "body",
            published_message_id=msg_id, published_chat_id=chat,
            db_path=self.db_path,
        )
        if published_at is not None:
            self.sql(
                "UPDATE listings SET published_at = ?, updated_at = ? WHERE id = ?",
                (_iso(published_at), _iso(published_at), lid),
            )
        return lid


class TestPublishedChatId(IdentityNoLossBase):
    def test_update_status_pins_channel_and_backfills_from_setting(self):
        db.set_dest_channel("@oldmain", db_path=self.db_path)
        lid = db.insert_listing(
            None, 1, None, None, "publishing", "x", "x", db_path=self.db_path
        )
        db.update_listing_status(
            lid, "published", published_message_id=42, db_path=self.db_path
        )
        row = db.get_listing_by_id(lid, db_path=self.db_path)
        self.assertEqual(row["published_chat_id"], "@oldmain")
        # Main changes afterwards: the listing still points at the old one.
        db.set_dest_channel("@newmain", db_path=self.db_path)
        row = db.get_listing_by_id(lid, db_path=self.db_path)
        self.assertEqual(row["published_chat_id"], "@oldmain")

    def test_migration_backfills_from_forwardings(self):
        dest = db.add_destination("-100777", "G", db_path=self.db_path)
        lid = self.make_listing(chat=None)
        self.sql(
            "INSERT INTO forwardings (listing_id, published_chat_id, "
            "published_message_id, destination_id, status, created_at, "
            "updated_at) VALUES (?, '-100999000', 100, ?, 'forwarded', ?, ?)",
            (lid, dest, _iso(datetime.now(timezone.utc)),
             _iso(datetime.now(timezone.utc))),
        )
        db.init_db(self.db_path)  # migration reconcile
        row = db.get_listing_by_id(lid, db_path=self.db_path)
        self.assertEqual(row["published_chat_id"], "-100999000")

    def test_view_link_uses_published_channel(self):
        import admin_bot as ab

        listing = {
            "published_message_id": 55,
            "published_chat_id": "@oldmain",
            "status": "published",
        }
        with mock.patch.object(ab, "get_dest_channel", return_value="@newmain"):
            self.assertEqual(
                ab._destination_url(listing), "https://t.me/oldmain/55"
            )


class TestDestinationIdentity(IdentityNoLossBase):
    def test_numeric_then_username_is_one_row(self):
        a = db.add_destination(
            "-100555001", "Group", db_path=self.db_path, peer_id=-100555001
        )
        b = db.add_destination(
            "@groupx", "Group X", db_path=self.db_path,
            peer_id=-100555001, username="groupx",
        )
        self.assertEqual(a, b)
        rows = db.list_destinations(db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["peer_id"], -100555001)
        self.assertEqual(rows[0]["username"], "groupx")
        # Delivery ref is the numeric peer, not the mutable username (F19).
        lid = self.make_listing()
        db.queue_forwarding(lid, "@mainchan", 100, db_path=self.db_path)
        pending = db.get_pending_forwardings(db_path=self.db_path)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["destination_chat_id"], "-100555001")

    def test_username_then_numeric_is_one_row(self):
        a = db.add_destination("@groupy", "Y", db_path=self.db_path)
        b = db.add_destination(
            "-100555002", "Y2", db_path=self.db_path,
            peer_id=-100555002, username="groupy",
        )
        self.assertEqual(a, b)
        self.assertEqual(len(db.list_destinations(db_path=self.db_path)), 1)

    def test_add_merges_peer_row_and_username_row(self):
        db.add_destination("-100555003", "P", db_path=self.db_path)
        db.add_destination("@groupz", "Z", db_path=self.db_path)
        self.assertEqual(len(db.list_destinations(db_path=self.db_path)), 2)
        survivor = db.add_destination(
            "@groupz", "Z", db_path=self.db_path,
            peer_id=-100555003, username="groupz",
        )
        rows = db.list_destinations(db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], survivor)
        self.assertEqual(rows[0]["peer_id"], -100555003)

    def test_migration_merges_known_duplicates_keeping_forwarded(self):
        # Simulate legacy duplicates whose identity overlap is known.
        now = _iso(datetime.now(timezone.utc))
        self.sql("DROP INDEX idx_destinations_peer_id")
        self.sql("DROP INDEX idx_destinations_username")
        self.sql(
            "INSERT INTO destinations (chat_id, peer_id, username, title, "
            "active, created_at, updated_at) VALUES "
            "('-100555004', -100555004, NULL, 'Num', 1, ?, ?), "
            "('@groupw', -100555004, 'groupw', 'Name', 1, ?, ?)",
            (now, now, now, now),
        )
        lid = self.make_listing()
        dests = db.list_destinations(db_path=self.db_path)
        for d, status in zip(dests, ("pending", "forwarded")):
            self.sql(
                "INSERT INTO forwardings (listing_id, published_chat_id, "
                "published_message_id, destination_id, status, "
                "destination_message_id, created_at, updated_at) "
                "VALUES (?, '@mainchan', 100, ?, ?, 900, ?, ?)",
                (lid, d["id"], status, now, now),
            )
        db.init_db(self.db_path)
        rows = db.list_destinations(db_path=self.db_path)
        self.assertEqual(len(rows), 1)
        fwds = db.get_forwardings_for_listing(lid, db_path=self.db_path)
        self.assertEqual(len(fwds), 1)
        self.assertEqual(fwds[0]["status"], "forwarded")

    def test_main_and_source_cannot_be_destination(self):
        db.set_dest_channel("@mainchan", db_path=self.db_path)
        with self.assertRaises(ValueError):
            db.add_destination("@mainchan", db_path=self.db_path)
        with self.assertRaises(ValueError):
            db.add_destination(
                "-100555005", db_path=self.db_path,
                peer_id=-100555005, username="mainchan",
            )
        db.add_supplier("sourcechan", channel_id=-100555006,
                        db_path=self.db_path)
        with self.assertRaises(ValueError):
            db.add_destination("@sourcechan", db_path=self.db_path)
        with self.assertRaises(ValueError):
            db.add_destination("-100555006", db_path=self.db_path)

    def test_main_cannot_be_existing_destination(self):
        db.add_destination("@groupv", "V", db_path=self.db_path)
        with self.assertRaises(ValueError):
            db.set_dest_channel("@groupv", db_path=self.db_path)

    def test_queue_skips_main_destination_row(self):
        # Even if a main-as-destination row somehow exists and is active.
        dest = db.add_destination("@groupu", "U", db_path=self.db_path)
        lid = self.make_listing(chat="@groupu")
        created = db.queue_forwarding(lid, "@groupu", 100, db_path=self.db_path)
        self.assertEqual(created, 0)
        self.assertIsNotNone(dest)


class TestStartupReset(IdentityNoLossBase):
    def _failed_row(self, listing_status="published", active=True, src=1):
        dest = db.add_destination(
            f"-10066600{src}", "G", active=active, db_path=self.db_path
        )
        lid = self.make_listing(status=listing_status, src=src)
        # queue only fans out to active/published; insert directly otherwise
        if active and listing_status == "published":
            db.queue_forwarding(lid, "@mainchan", 100, db_path=self.db_path)
            fid = db.get_pending_forwardings(db_path=self.db_path)[0]["id"]
        else:
            now = _iso(datetime.now(timezone.utc))
            self.sql(
                "INSERT INTO forwardings (listing_id, published_chat_id, "
                "published_message_id, destination_id, status, created_at, "
                "updated_at) VALUES (?, '@mainchan', 100, ?, 'pending', ?, ?)",
                (lid, dest, now, now),
            )
            fid = self.sql("SELECT MAX(id) AS id FROM forwardings")[0]["id"]
        db.mark_forward_failed(
            fid, "ChatWriteForbiddenError", permanent=True,
            db_path=self.db_path,
        )
        return lid, fid

    def test_only_failed_published_active_revived(self):
        _, fid_ok = self._failed_row(src=1)
        _, fid_sold = self._failed_row(listing_status="sold", src=2)
        _, fid_paused = self._failed_row(active=False, src=3)
        count = db.reset_unresolved_forwardings(db_path=self.db_path)
        self.assertEqual(count, 1)
        rows = {r["id"]: r for r in self.sql("SELECT * FROM forwardings")}
        self.assertEqual(rows[fid_ok]["status"], "pending")
        self.assertEqual(rows[fid_sold]["status"], "failed")
        self.assertEqual(rows[fid_paused]["status"], "failed")


class TestConfirmUnknown(IdentityNoLossBase):
    def test_checked_distinguishes_unknown_from_absent(self):
        class Dead:
            async def get_messages(self, peer, limit=100):
                raise ConnectionError("down")

        class Empty:
            async def get_messages(self, peer, limit=100):
                return []

        found, scanned = asyncio.run(
            publish_guard.confirm_message_on_destination_checked(
                Dead(), "@main", "text"
            )
        )
        self.assertEqual((found, scanned), (None, False))
        found, scanned = asyncio.run(
            publish_guard.confirm_message_on_destination_checked(
                Empty(), "@main", "text"
            )
        )
        self.assertEqual((found, scanned), (None, True))

    def test_publish_unknown_never_resends(self):
        import main as main_mod
        from pipeline.publish import publish_to_destination

        sends = {"n": 0}

        class Client:
            async def send_message(self, peer, text, formatting_entities=None):
                sends["n"] += 1
                raise ConnectionError("response lost")

            async def get_messages(self, peer, limit=100):
                raise ConnectionError("cannot look")

        old_dest = main_mod.DEST_CHANNEL
        main_mod.DEST_CHANNEL = "@mainchan"
        try:
            with mock.patch.object(
                publish_guard, "throttle", new=mock.AsyncMock()
            ):
                with self.assertRaises(publish_guard.PublishUnknownError):
                    asyncio.run(
                        publish_to_destination(Client(), "hello", [])
                    )
        finally:
            main_mod.DEST_CHANNEL = old_dest
        self.assertEqual(sends["n"], 1, "unknown outcome must not resend")

    def test_heartbeat_touches_claim(self):
        lid = db.insert_listing(
            None, 9, None, None, "publishing", "x", "x", db_path=self.db_path
        )
        old = _iso(datetime.now(timezone.utc) - timedelta(hours=1))
        self.sql("UPDATE listings SET updated_at = ? WHERE id = ?", (old, lid))

        async def run():
            async with publish_guard.publish_claim_heartbeat(lid, interval=0.01):
                await asyncio.sleep(0.05)

        asyncio.run(run())
        row = db.get_listing_by_id(lid, db_path=self.db_path)
        self.assertGreater(row["updated_at"], old)
        # A touched claim is no longer stale.
        self.assertEqual(
            db.get_stale_publish_claims(300, db_path=self.db_path), []
        )


class TestReconciliation(IdentityNoLossBase):
    def test_published_without_rows_gets_queued_once(self):
        db.add_destination("-100777001", "G", db_path=self.db_path)
        past = _iso(datetime.now(timezone.utc) - timedelta(hours=1))
        self.sql("UPDATE destinations SET created_at = ?", (past,))
        lid = self.make_listing(
            published_at=datetime.now(timezone.utc) - timedelta(minutes=5)
        )
        counts = db.reconcile_forwardings(db_path=self.db_path)
        self.assertEqual(counts["queued"], 1)
        counts = db.reconcile_forwardings(db_path=self.db_path)
        self.assertEqual(counts["queued"], 0, "idempotent")
        pending = db.get_pending_forwardings(db_path=self.db_path)
        self.assertEqual(pending[0]["listing_id"], lid)

    def test_new_destination_gets_no_backlog(self):
        lid = self.make_listing(
            published_at=datetime.now(timezone.utc) - timedelta(hours=2)
        )
        db.add_destination("-100777002", "New", db_path=self.db_path)
        counts = db.reconcile_forwardings(db_path=self.db_path)
        self.assertEqual(counts["queued"], 0)
        self.assertIsNotNone(lid)

    def test_old_published_not_reconciled(self):
        db.add_destination("-100777003", "G", db_path=self.db_path)
        # destination created before publish, but publish is beyond window
        past = _iso(datetime.now(timezone.utc) - timedelta(days=3))
        self.sql("UPDATE destinations SET created_at = ?", (past,))
        self.make_listing(
            published_at=datetime.now(timezone.utc) - timedelta(days=2)
        )
        counts = db.reconcile_forwardings(db_path=self.db_path)
        self.assertEqual(counts["queued"], 0)

    def test_stale_forwarding_claim_reset_periodically(self):
        db.add_destination("-100777004", "G", db_path=self.db_path)
        lid = self.make_listing()
        db.queue_forwarding(lid, "@mainchan", 100, db_path=self.db_path)
        fid = db.get_pending_forwardings(db_path=self.db_path)[0]["id"]
        self.assertTrue(db.claim_forwarding(fid, db_path=self.db_path))
        old = _iso(datetime.now(timezone.utc) - timedelta(seconds=1000))
        self.sql("UPDATE forwardings SET updated_at = ? WHERE id = ?", (old, fid))
        counts = db.reconcile_forwardings(db_path=self.db_path)
        self.assertEqual(counts["stale_reset"], 1)
        row = self.sql("SELECT * FROM forwardings WHERE id = ?", (fid,))[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["error"], "stale_claim_reset")


class TestClaimRecheckAndSold(IdentityNoLossBase):
    def _queued(self, src=1):
        db.add_destination(f"-10088800{src}", "G", db_path=self.db_path)
        lid = self.make_listing(src=src)
        db.queue_forwarding(lid, "@mainchan", 100, db_path=self.db_path)
        fid = db.get_pending_forwardings(db_path=self.db_path)[0]["id"]
        return lid, fid

    def test_claim_rechecks_paused_destination(self):
        lid, fid = self._queued()
        dest = db.list_destinations(db_path=self.db_path)[0]
        db.set_destination_active(dest["id"], False, db_path=self.db_path)
        self.assertFalse(db.claim_forwarding(fid, db_path=self.db_path))

    def test_claim_rechecks_sold_and_sold_cancels_forwarding(self):
        lid, fid = self._queued()
        self.assertTrue(db.claim_forwarding(fid, db_path=self.db_path))
        cancelled = db.cancel_pending_forwardings_for_listing(
            lid, db_path=self.db_path
        )
        self.assertEqual(cancelled, 1, "in-flight claim is cancelled too")
        self.assertFalse(db.forwarding_still_claimed(fid, db_path=self.db_path))
        # And a fresh pending row for a sold listing cannot be claimed.
        lid2, fid2 = self._queued(src=2)
        db.mark_listing_sold(lid2, db_path=self.db_path)
        self.assertFalse(db.claim_forwarding(fid2, db_path=self.db_path))
        self.assertEqual(
            [r for r in db.get_pending_forwardings(db_path=self.db_path)
             if r["id"] == fid2],
            [],
        )

    def test_cancelled_row_not_resurrected_by_failure_or_defer(self):
        lid, fid = self._queued()
        db.cancel_pending_forwardings_for_listing(lid, db_path=self.db_path)
        db.mark_forward_failed(fid, "boom", db_path=self.db_path)
        db.defer_forwarding(fid, "throttled", 60, db_path=self.db_path)
        row = self.sql("SELECT * FROM forwardings WHERE id = ?", (fid,))[0]
        self.assertEqual(row["status"], "cancelled")


class TestForwardVerifySource(IdentityNoLossBase):
    def _client(self, msgs):
        class Client:
            async def get_messages(self, peer, limit=100):
                return msgs

        return Client()

    def _msg(self, mid, channel_post, from_channel_id):
        fwd = types.SimpleNamespace(
            channel_post=channel_post,
            from_id=types.SimpleNamespace(channel_id=from_channel_id),
        )
        return types.SimpleNamespace(id=mid, fwd_from=fwd, date=None)

    def test_other_channel_same_post_number_does_not_match(self):
        from pipeline.publish import _confirm_forward_checked

        # Our source is -1000000123456 (bare 123456); group contains a forward
        # of post 100 from a DIFFERENT channel (bare 999).
        client = self._client([self._msg(500, 100, 999)])
        found, scanned = asyncio.run(
            _confirm_forward_checked(
                client, -100777, 100, expected_source="-1000000123456"
            )
        )
        self.assertEqual((found, scanned), (None, True))

        client = self._client(
            [self._msg(500, 100, 999), self._msg(501, 100, 123456)]
        )
        found, scanned = asyncio.run(
            _confirm_forward_checked(
                client, -100777, 100, expected_source="-1000000123456"
            )
        )
        self.assertEqual((found, scanned), (501, True))


class TestDeletePreservesCopies(IdentityNoLossBase):
    def test_sold_cleanup_sees_deleted_destination_copies(self):
        dest = db.add_destination(
            "@groupt", "T", db_path=self.db_path,
            peer_id=-100999001, username="groupt",
        )
        lid = self.make_listing()
        db.queue_forwarding(lid, "@mainchan", 100, db_path=self.db_path)
        fid = db.get_pending_forwardings(db_path=self.db_path)[0]["id"]
        db.mark_forwarded(fid, 777, db_path=self.db_path, forwarded_by="acct")
        self.assertTrue(db.delete_destination(dest, db_path=self.db_path))
        fwds = db.get_forwardings_for_listing(lid, db_path=self.db_path)
        self.assertEqual(len(fwds), 1)
        self.assertEqual(fwds[0]["status"], "forwarded")
        self.assertEqual(fwds[0]["destination_chat_id"], "-100999001")
        self.assertEqual(fwds[0]["destination_message_id"], 777)


class TestPauseResumePolicy(IdentityNoLossBase):
    def test_resume_expires_stale_queued_keeps_fresh(self):
        dest = db.add_destination(
            "-100111222", "G", active=False, db_path=self.db_path
        )
        now = datetime.now(timezone.utc)
        for src, created in ((1, now - timedelta(hours=30)), (2, now)):
            lid = self.make_listing(src=src, msg_id=100 + src)
            self.sql(
                "INSERT INTO forwardings (listing_id, published_chat_id, "
                "published_message_id, destination_id, status, created_at, "
                "updated_at) VALUES (?, '@mainchan', ?, ?, 'pending', ?, ?)",
                (lid, 100 + src, dest, _iso(created), _iso(created)),
            )
        self.assertEqual(
            db.count_pending_forwardings(dest, db_path=self.db_path), 2
        )
        self.assertTrue(
            db.set_destination_active(dest, True, db_path=self.db_path)
        )
        pending = db.get_pending_forwardings(db_path=self.db_path)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["published_message_id"], 102)
        rows = self.sql("SELECT * FROM forwardings ORDER BY id")
        self.assertEqual(rows[0]["status"], "cancelled")
        self.assertIn("expired", rows[0]["error"])


class TestDeferralCap(IdentityNoLossBase):
    def test_deferrals_are_capped(self):
        db.add_destination("-100333444", "G", db_path=self.db_path)
        lid = self.make_listing()
        db.queue_forwarding(lid, "@mainchan", 100, db_path=self.db_path)
        fid = db.get_pending_forwardings(db_path=self.db_path)[0]["id"]
        with mock.patch(
            "storage.repositories.destinations.FORWARD_MAX_DEFERRALS", 3
        ):
            for _ in range(4):
                db.defer_forwarding(fid, "throttled", 60, db_path=self.db_path)
        row = self.sql("SELECT * FROM forwardings WHERE id = ?", (fid,))[0]
        self.assertEqual(row["status"], "failed")
        self.assertIn("deferred", row["error"])


if __name__ == "__main__":
    unittest.main()
