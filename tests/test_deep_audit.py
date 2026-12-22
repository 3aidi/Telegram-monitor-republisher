"""Deep-audit regression tests (offline, fake transports/DB only)."""

import asyncio
import json
import sqlite3
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import services.ai_rephraser as ai
import storage.db as db
from tests._common import fresh_db

VALID = json.dumps({
    "is_listing": True, "blocked": False, "block_reason": "",
    "platform": "wise", "price": None, "intent": "sell",
    "dm_request": False, "content": ["Wise account for sale"],
})


def _resp(content=VALID, model="m"):
    return types.SimpleNamespace(
        model=model,
        choices=[types.SimpleNamespace(
            message=types.SimpleNamespace(content=content))])


class TestDeepAuditDb(unittest.TestCase):
    def setUp(self):
        self.path = fresh_db("test_deep_audit.db")

    def _listing(self, msg_id, status, age_hours=0):
        lid = db.insert_listing(
            None, msg_id, None, None, status, "raw", "clean",
            db_path=self.path)
        if age_hours:
            old = (datetime.now(timezone.utc)
                   - timedelta(hours=age_hours)).isoformat()
            conn = sqlite3.connect(self.path)
            conn.execute("UPDATE listings SET created_at=? WHERE id=?",
                         (old, lid))
            conn.commit()
            conn.close()
        return lid

    def test_manual_review_does_not_resurrect_published(self):
        lid = self._listing(1, "published")
        db.send_to_manual_review(lid, db_path=self.path)
        self.assertEqual(
            db.get_listing_by_id(lid, db_path=self.path)["status"], "published")

    def test_reopened_old_skip_does_not_instantly_expire(self):
        lid = self._listing(2, "skipped_duplicate", age_hours=10)
        db.send_to_manual_review(lid, db_path=self.path)
        row = db.get_listing_by_id(lid, db_path=self.path)
        self.assertEqual(row["status"], "pending_approval")
        db.expire_stale_pending_listings(db_path=self.path)
        self.assertEqual(
            db.get_listing_by_id(lid, db_path=self.path)["status"],
            "pending_approval")

    def test_mark_duplicate_never_overwrites_published(self):
        lid = self._listing(3, "published")
        db.mark_duplicate_of(lid, 999, db_path=self.path)
        self.assertEqual(
            db.get_listing_by_id(lid, db_path=self.path)["status"], "published")

    def test_media_only_fingerprints_differ_per_message(self):
        a = db.make_listing_fingerprint("media-only:1:10")
        b = db.make_listing_fingerprint("media-only:2:10")
        self.assertNotEqual(a, b)


class TestDeepAuditAi(unittest.TestCase):
    def setUp(self):
        self._saved = {k: getattr(ai, k) for k in (
            "_client", "_gemini_api_key", "_openrouter_api_key",
            "_gemini_next_attempt_ts", "_openrouter_next_attempt_ts",
            "_semaphore", "_ai_cache_ttl_hours", "_model_resolution_failed")}
        ai._gemini_next_attempt_ts = 0.0
        ai._openrouter_next_attempt_ts = 0.0
        ai._semaphore = None
        ai._ai_cache_ttl_hours = 0
        ai._model_resolution_failed = False

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(ai, k, v)

    def test_schema_invalid_gemini_falls_through_to_openrouter(self):
        ai._client = types.SimpleNamespace(chat=types.SimpleNamespace(
            completions=types.SimpleNamespace(
                create=mock.AsyncMock(side_effect=RuntimeError("down")))))
        with mock.patch.object(
                ai, "_create_gemini_completion",
                new=mock.AsyncMock(return_value=_resp('{"nope": 1}', "g"))), \
             mock.patch.object(
                ai, "_create_openrouter_completion",
                new=mock.AsyncMock(return_value=_resp(model="o"))):
            result = asyncio.run(ai.analyze_message("Wise account for sale"))
        self.assertIsNotNone(result)
        self.assertEqual(result["platform"], "wise")

    def test_no_groq_client_still_uses_fallback(self):
        ai._client = None
        with mock.patch.object(
                ai, "_create_gemini_completion",
                new=mock.AsyncMock(return_value=_resp(model="g"))):
            result = asyncio.run(ai.analyze_message("Wise account for sale"))
        self.assertIsNotNone(result)

    def test_platform_handle_is_rejected(self):
        bad = json.dumps({
            "is_listing": True, "blocked": False, "platform": "@seller99",
            "intent": "sell", "dm_request": False, "content": ["x"]})
        parsed = ai._parse_analysis_json(bad)
        self.assertIsNone(parsed["platform"])


if __name__ == "__main__":
    unittest.main()
