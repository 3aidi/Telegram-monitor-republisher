"""Tests: TestPhase2Verification (split from test_system.py, asserts unchanged)."""

from tests._common import *  # noqa: F401,F403
from tests._common import _P5FakeBot, _P5FakeEvent, _P5FakeFwdFrom, _P5FakeMsg, _P5FakeUserClient, _utf16_to_char  # noqa: F401


class TestPhase2Verification(unittest.TestCase):
    """Unit tests verifying Phase 2 fixes."""

    def setUp(self):
        self._test_db = f"test_phase2_{int(time.time() * 1000)}_{os.getpid()}.db"
        db.init_db(self._test_db)
        self._old_db = db.DEFAULT_DB_PATH
        db.DEFAULT_DB_PATH = self._test_db

    def tearDown(self):
        db.DEFAULT_DB_PATH = self._old_db
        import gc
        gc.collect()
        for suffix in ("", "-wal", "-shm"):
            path = self._test_db + suffix
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass

    def test_claim_stale_received_listing_recovers_claimed_status(self):
        """claim_stale_received_listing recovers both stale 'received' and 'claimed' listings atomically."""
        sid = db.add_supplier("@test_stale_src", channel_id=-100777, db_path=self._test_db)
        past_iso = (datetime.now(timezone.utc) - timedelta(seconds=300)).isoformat()
        recent_iso = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()

        # 1. Stale listing with status 'claimed'
        lid_stale_claimed = db.insert_listing(
            sid, 701, "Stale claimed post", None, "claimed",
            "Stale claimed post", "Stale claimed post",
            db_path=self._test_db,
        )
        with db.db_session(self._test_db) as conn:
            conn.execute("UPDATE listings SET received_at = ?, updated_at = ? WHERE id = ?", (past_iso, past_iso, lid_stale_claimed))

        # 2. Stale listing with status 'received'
        lid_stale_received = db.insert_listing(
            sid, 702, "Stale received post", None, "received",
            "Stale received post", "Stale received post",
            db_path=self._test_db,
        )
        with db.db_session(self._test_db) as conn:
            conn.execute("UPDATE listings SET received_at = ?, updated_at = ? WHERE id = ?", (past_iso, past_iso, lid_stale_received))

        # 3. Fresh listing with status 'claimed' (should NOT be claimed)
        lid_fresh_claimed = db.insert_listing(
            sid, 703, "Fresh claimed post", None, "claimed",
            "Fresh claimed post", "Fresh claimed post",
            db_path=self._test_db,
        )
        with db.db_session(self._test_db) as conn:
            conn.execute("UPDATE listings SET received_at = ?, updated_at = ? WHERE id = ?", (recent_iso, recent_iso, lid_fresh_claimed))

        # Run recovery
        claimed = db.claim_stale_received_listing(stale_threshold_seconds=120, limit=10, db_path=self._test_db)
        claimed_ids = [c["id"] for c in claimed]

        self.assertIn(lid_stale_claimed, claimed_ids)
        self.assertIn(lid_stale_received, claimed_ids)
        self.assertNotIn(lid_fresh_claimed, claimed_ids)

        # Verify atomic update touched received_at to present (now > past_iso)
        updated_row = db.get_listing_by_id(lid_stale_claimed, db_path=self._test_db)
        self.assertGreater(updated_row["received_at"], past_iso)

        # Immediate second claim attempt with same threshold should return nothing
        second_claimed = db.claim_stale_received_listing(stale_threshold_seconds=120, limit=10, db_path=self._test_db)
        self.assertEqual(len(second_claimed), 0)

    def test_claim_listing_for_publish_supports_claimed_and_received(self):
        """claim_listing_for_publish transitions claimed and received listings to publishing."""
        sid = db.add_supplier("@test_claim_pub_src", channel_id=-100778, db_path=self._test_db)
        lid1 = db.insert_listing(sid, 801, "Auto listing 1", "fp_pub1", "claimed", "Auto 1", "Auto 1", db_path=self._test_db)
        lid2 = db.insert_listing(sid, 802, "Auto listing 2", "fp_pub2", "received", "Auto 2", "Auto 2", db_path=self._test_db)

        self.assertTrue(db.claim_listing_for_publish(lid1, post_number=50, db_path=self._test_db))
        row1 = db.get_listing_by_id(lid1, db_path=self._test_db)
        self.assertEqual(row1["status"], "publishing")
        self.assertEqual(row1["post_number"], 50)

        self.assertTrue(db.claim_listing_for_publish(lid2, post_number=51, db_path=self._test_db))
        row2 = db.get_listing_by_id(lid2, db_path=self._test_db)
        self.assertEqual(row2["status"], "publishing")
        self.assertEqual(row2["post_number"], 51)

    def test_expire_stale_pending_listings_expires_claimed_and_received(self):
        """expire_stale_pending_listings transitions ancient claimed and received rows to skipped_expired."""
        sid = db.add_supplier("@test_expire_src", channel_id=-100779, db_path=self._test_db)
        past_iso = (datetime.now(timezone.utc) - timedelta(hours=10)).isoformat()
        lid_claimed = db.insert_listing(sid, 901, "Old claimed", None, "claimed", "Old claimed", "Old claimed", db_path=self._test_db)
        lid_received = db.insert_listing(sid, 902, "Old received", None, "received", "Old received", "Old received", db_path=self._test_db)

        with db.db_session(self._test_db) as conn:
            conn.execute("UPDATE listings SET created_at = ? WHERE id IN (?, ?)", (past_iso, lid_claimed, lid_received))

        expired_count = db.expire_stale_pending_listings(max_age_hours=4, db_path=self._test_db)
        self.assertGreaterEqual(expired_count, 2)
        self.assertEqual(db.get_listing_by_id(lid_claimed, db_path=self._test_db)["status"], "skipped_expired")
        self.assertEqual(db.get_listing_by_id(lid_received, db_path=self._test_db)["status"], "skipped_expired")

    def test_wizard_state_nested_update_persistence_across_reload(self):
        """Nested mutations and top-level reassignments on PersistentDict persist across reloads."""
        import json
        from services.fsm import PersistentDict

        # Phase A: In-place nested mutation
        wiz = PersistentDict(prefix="wiz_test:")
        wiz.clear()
        admin_id = 99887766
        wiz[admin_id] = {"step": "post_search"}
        # In-place mutation of the nested dictionary
        wiz[admin_id]["prompt_message_id"] = 123456

        # Verify direct SQLite persistence
        raw_val = db.get_setting(f"wiz_test:{admin_id}", db_path=self._test_db)
        self.assertIsNotNone(raw_val)
        data = json.loads(raw_val)
        self.assertEqual(data.get("prompt_message_id"), 123456)
        self.assertEqual(data.get("step"), "post_search")

        # Reload with a brand new PersistentDict instance
        wiz_reloaded = PersistentDict(prefix="wiz_test:")
        self.assertIn(admin_id, wiz_reloaded)
        self.assertEqual(wiz_reloaded[admin_id]["prompt_message_id"], 123456)

        # Phase B: Top-level reassignment pattern
        state = dict(wiz_reloaded.get(admin_id) or {})
        state["prompt_message_id"] = 654321
        state["extra_field"] = "confirmed"
        wiz_reloaded[admin_id] = state

        # Verify direct SQLite persistence after reassignment
        raw_val2 = db.get_setting(f"wiz_test:{admin_id}", db_path=self._test_db)
        data2 = json.loads(raw_val2)
        self.assertEqual(data2.get("prompt_message_id"), 654321)
        self.assertEqual(data2.get("extra_field"), "confirmed")

        # Reload again with another new PersistentDict instance
        wiz_reloaded2 = PersistentDict(prefix="wiz_test:")
        self.assertEqual(wiz_reloaded2[admin_id]["prompt_message_id"], 654321)
        self.assertEqual(wiz_reloaded2[admin_id]["extra_field"], "confirmed")
        wiz_reloaded2.clear()
