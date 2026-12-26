"""Sold/Edit/publish package (F16/F17/F25/F27/F29 publish parts).

Real handler/service-level tests against fake Telegram clients + a real
SQLite DB: atomic/idempotent Sold with per-copy delete tracking, edit
propagation with stale+retry, album-as-unit + per-destination ordering,
empty forward result, persisted PEER_FLOOD, publish FloodWait deferral,
stable post number, photo-overflow atomicity, basic-group ids, invite
binding + audit redaction, main-channel precheck.
"""

import asyncio
import os
import types
import unittest
from unittest import mock

from tests._common import fresh_db  # noqa: F401  (also installs button compat)
import storage.db as db


class _Base(unittest.TestCase):
    def setUp(self):
        self.db_path = fresh_db(
            f"pkg_{self._testMethodName}_{os.getpid()}.db"
        )
        self._old_default = db.DEFAULT_DB_PATH
        db.DEFAULT_DB_PATH = self.db_path
        import services.forwarding_health as fh

        fh.health.reset()

    def tearDown(self):
        import services.forwarding_health as fh

        fh.health.reset()
        db.DEFAULT_DB_PATH = self._old_default
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self.db_path + suffix)
            except OSError:
                pass

    def _published_listing(self, msg_id=500, post_number=7):
        sid = db.add_supplier("@src", channel_id=-100911, db_path=self.db_path)
        lid = db.insert_listing(
            sid, msg_id, "Game", None, "published", "Game", "Game",
            published_message_id=msg_id, db_path=self.db_path,
        )
        db.update_listing_status(
            listing_id=lid, status="published",
            published_message_id=msg_id, post_number=post_number,
            db_path=self.db_path,
        )
        return lid


class TestSoldAtomicTracked(_Base):
    def test_sold_idempotent_honest_counts_and_retry(self):
        import admin_bot

        lid = self._published_listing()
        db.add_destination("-10099901", "A", db_path=self.db_path)
        db.add_destination("-10099902", "B", db_path=self.db_path)
        db.queue_forwarding(lid, "@main", 500, db_path=self.db_path)
        fwds = db.get_forwardings_for_listing(lid, db_path=self.db_path)
        for i, f in enumerate(fwds):
            db.mark_forwarded(
                f["id"], destination_message_id=700 + i, db_path=self.db_path
            )

        state = {"fail_b": True}

        class _User:
            def __init__(self):
                self.sent = []

            def is_connected(self):
                return True

            async def send_message(self, peer, text, **kw):
                self.sent.append(text)
                return types.SimpleNamespace(id=999)

        class _Fwd:
            def __init__(self):
                self.deleted = []

            def is_connected(self):
                return True

            async def delete_messages(self, peer, ids):
                if state["fail_b"] and peer == -10099902:
                    # Telegram confirms 0 removed: NOT a success.
                    return [types.SimpleNamespace(pts_count=0)]
                self.deleted.append((peer, list(ids)))
                return [types.SimpleNamespace(pts_count=1)]

        user, fwd = _User(), _Fwd()
        admin_bot.set_user_client(user)
        admin_bot.set_forward_clients([fwd])
        old_dest = admin_bot.DEST_CHANNEL
        admin_bot.DEST_CHANNEL = "@main"

        class _Event:
            sender_id = admin_bot.ADMIN_USER_ID
            client = user

            def __init__(self):
                self.replies = []

            async def answer(self, *a, **kw):
                pass

            async def reply(self, text, parse_mode=None, buttons=None):
                self.replies.append((text, buttons))

        try:
            ev = _Event()
            asyncio.run(admin_bot._execute_sold(ev, listing_id=lid))
            text, buttons = ev.replies[-1]
            self.assertIn("Deleted 1/2 forwarded copies", text)
            self.assertIn("still in destination", text)
            self.assertIsNotNone(buttons, "retry button while a copy remains")
            self.assertEqual(len(user.sent), 1)
            rows = db.get_forwardings_for_listing(lid, db_path=self.db_path)
            by_dest = {r["destination_chat_id"]: r for r in rows}
            self.assertEqual(by_dest["-10099901"]["delete_status"], "deleted")
            self.assertEqual(by_dest["-10099902"]["delete_status"], "failed")
            self.assertEqual(by_dest["-10099902"]["delete_attempts"], 1)

            # Double-tap / retry: no second reply, only the failed copy.
            state["fail_b"] = False
            ev2 = _Event()
            asyncio.run(admin_bot._execute_sold(ev2, listing_id=lid))
            text2, buttons2 = ev2.replies[-1]
            self.assertIn("Deleted 2/2 forwarded copies", text2)
            self.assertIsNone(buttons2)
            self.assertEqual(len(user.sent), 1, "Sold reply posted exactly once")
            self.assertEqual(
                db.get_listing_by_id(lid, db_path=self.db_path)["status"],
                "sold",
            )
            audits = db.get_audit_logs(action="sold", db_path=self.db_path)
            self.assertIn("deleted 1/2", audits[0]["detail"])
        finally:
            admin_bot.DEST_CHANNEL = old_dest
            admin_bot.set_user_client(None)
            admin_bot.set_forward_clients([])

    def test_claim_listing_sold_is_atomic(self):
        lid = self._published_listing()
        self.assertTrue(db.claim_listing_sold(lid, db_path=self.db_path))
        self.assertFalse(db.claim_listing_sold(lid, db_path=self.db_path))


class TestEditPropagation(_Base):
    def test_edit_copies_stale_notify_and_retry(self):
        import services.copy_sync as copy_sync

        lid = self._published_listing()
        db.add_destination("-10099901", "A", db_path=self.db_path)
        db.add_destination("-10099902", "B", db_path=self.db_path)
        db.queue_forwarding(lid, "@main", 500, db_path=self.db_path)
        # Album sibling row for destination A (photo, no text).
        db.queue_forwarding(lid, "@main", 501, db_path=self.db_path)
        fwds = db.get_forwardings_for_listing(lid, db_path=self.db_path)
        for i, f in enumerate(fwds):
            db.mark_forwarded(
                f["id"], destination_message_id=700 + i, db_path=self.db_path
            )

        state = {"fail_b": True}

        class _Client:
            name = "acct-a"

            def __init__(self):
                self.edited = []

            def is_connected(self):
                return True

            async def edit_message(self, peer, msg_id, text,
                                   formatting_entities=None):
                if state["fail_b"] and peer == -10099902:
                    raise RuntimeError("message can't be edited")
                self.edited.append((peer, msg_id, text))

        class _Bot:
            def __init__(self):
                self.sent = []

            async def send_message(self, peer, text, buttons=None, **kw):
                self.sent.append((text, buttons))

        client, bot = _Client(), _Bot()
        listing = db.get_listing_by_id(lid, db_path=self.db_path)
        result = asyncio.run(copy_sync.propagate_edit_to_copies(
            listing, "new text", None, [client],
            identity_of=lambda c: c.name,
            bot_client=bot, admin_user_id=123,
        ))
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["edited"], 1)
        self.assertEqual(result["stale"], 1)
        self.assertEqual(result["skipped"], 2, "album siblings carry no text")
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("still show the old text", bot.sent[0][0])
        rows = db.get_forwardings_for_listing(lid, db_path=self.db_path)
        stale = [r for r in rows if r["edit_status"] == "stale"]
        self.assertEqual(len(stale), 1)
        self.assertIn("can't be edited", stale[0]["edit_error"])

        state["fail_b"] = False
        fresh = db.get_listing_by_id(lid, db_path=self.db_path)
        result2 = asyncio.run(copy_sync.retry_stale_copy_edits(
            fresh, [client], identity_of=lambda c: c.name
        ))
        self.assertEqual(result2["stale"], 0)
        self.assertEqual(result2["edited"], 2)


class TestForwardOrderingAlbumEmpty(_Base):
    def _queue_album_and_next(self):
        lid1 = self._published_listing(msg_id=500, post_number=1)
        lid2 = self._published_listing(msg_id=600, post_number=2)
        db.add_destination("-10099901", "A", db_path=self.db_path)
        # Album: photo 499 + text 500 (ascending = channel order).
        db.queue_forwarding(lid1, "@main", 499, db_path=self.db_path)
        db.queue_forwarding(lid1, "@main", 500, db_path=self.db_path)
        db.queue_forwarding(lid2, "@main", 600, db_path=self.db_path)
        return lid1, lid2

    def test_album_forwards_as_unit_and_next_post_waits(self):
        import main as main_mod

        self._queue_album_and_next()
        pending = db.get_pending_forwardings(50, db_path=self.db_path)
        self.assertEqual(
            [r["published_message_id"] for r in pending], [499, 500],
            "later post for same destination is gated behind the album",
        )

        calls = []

        class _Fwd:
            name = "acct-a"

            def is_connected(self):
                return True

            async def forward_messages(self, to_peer, messages=None,
                                       from_peer=None):
                calls.append(list(messages))
                return [
                    types.SimpleNamespace(id=900 + i)
                    for i, _ in enumerate(messages)
                ]

            async def get_messages(self, peer, limit=25):
                return []

        asyncio.run(main_mod._drain_forward_queue(None, [_Fwd()]))
        self.assertEqual(calls, [[499, 500]], "album in ONE call, in order")
        asyncio.run(main_mod._drain_forward_queue(None, [_Fwd()]))
        self.assertEqual(calls, [[499, 500], [600]])

    def test_empty_forward_result_is_failure_not_success(self):
        import main as main_mod

        lid = self._published_listing()
        db.add_destination("-10099901", "A", db_path=self.db_path)
        db.queue_forwarding(lid, "@main", 500, db_path=self.db_path)

        class _Empty:
            name = "acct-a"

            def is_connected(self):
                return True

            async def forward_messages(self, to_peer, messages=None,
                                       from_peer=None):
                return []

            async def get_messages(self, peer, limit=25):
                return []

        asyncio.run(main_mod._drain_forward_queue(None, [_Empty()]))
        row = db.get_forwardings_for_listing(lid, db_path=self.db_path)[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["retry_count"], 1)
        self.assertIn("empty/short", row["error"])


class TestPeerFloodPersisted(_Base):
    def test_cooldown_survives_new_health_instance(self):
        from services.forwarding_health import ForwardingHealth

        acct = types.SimpleNamespace(name="acct-flood")
        health = ForwardingHealth()
        self.assertTrue(health.trip(acct, 3600, "peer_flood"))
        row = db.get_account_cooldown("acct-flood", db_path=self.db_path)
        self.assertIsNotNone(row)
        self.assertEqual(row["reason"], "peer_flood")
        # Simulated restart: a fresh registry still refuses the account.
        restarted = ForwardingHealth()
        self.assertFalse(restarted.is_available(acct))
        self.assertGreater(restarted.cooldown_remaining(acct), 3000)
        restarted.reset()
        self.assertTrue(ForwardingHealth().is_available(acct))


class TestPublishFloodWaitAndStableNumber(_Base):
    def test_long_floodwait_defers_without_eating_budget(self):
        import main as main_mod
        import pipeline.publish as publish
        from telethon.errors import FloodWaitError

        lid = self._published_listing()
        db.update_listing_status(
            listing_id=lid, status="publishing", db_path=self.db_path
        )
        # clear published id to look like a claim
        with db.db_session(self.db_path) as conn:
            conn.execute(
                "UPDATE listings SET published_message_id=NULL, "
                "retry_count=2 WHERE id=?", (lid,)
            )

        def _flood(seconds):
            err = FloodWaitError.__new__(FloodWaitError)
            err.seconds = seconds
            return err

        class _Client:
            def __init__(self):
                self.calls = 0

            async def send_message(self, peer, text, formatting_entities=None):
                self.calls += 1
                raise _flood(3600)

        client = _Client()
        with self.assertRaises(main_mod.PublishFloodWaitError) as ctx:
            asyncio.run(publish.publish_to_destination(
                client, "hello", [], listing={"id": lid}
            ))
        self.assertEqual(ctx.exception.seconds, 3600)
        self.assertEqual(client.calls, 1, "no inline sleep for hours")

        self.assertTrue(
            db.defer_publish_floodwait(lid, ctx.exception.seconds,
                                       db_path=self.db_path)
        )
        row = db.get_listing_by_id(lid, db_path=self.db_path)
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["retry_count"], 2, "budget untouched")
        self.assertIsNotNone(row["publish_retry_at"])

    def test_short_floodwait_does_not_eat_retry(self):
        import main as main_mod
        import pipeline.publish as publish
        from telethon.errors import FloodWaitError

        err = FloodWaitError.__new__(FloodWaitError)
        err.seconds = 5

        class _Client:
            def __init__(self):
                self.calls = 0

            async def send_message(self, peer, text, formatting_entities=None):
                self.calls += 1
                if self.calls == 1:
                    raise err
                return types.SimpleNamespace(id=42)

        old_retries = main_mod.PUBLISH_MAX_RETRIES
        main_mod.PUBLISH_MAX_RETRIES = 1
        try:
            with mock.patch.object(
                publish.asyncio, "sleep", new_callable=mock.AsyncMock
            ):
                sent = asyncio.run(publish.publish_to_destination(
                    _Client(), "hello", [], listing=None
                ))
            self.assertEqual(sent, 42)
        finally:
            main_mod.PUBLISH_MAX_RETRIES = old_retries

    def test_post_number_stable_across_retries(self):
        lid = self._published_listing(post_number=None)
        with db.db_session(self.db_path) as conn:
            conn.execute(
                "UPDATE listings SET post_number=NULL WHERE id=?", (lid,)
            )
        first = db.reserve_post_number(lid, db_path=self.db_path)
        second = db.reserve_post_number(lid, db_path=self.db_path)
        self.assertEqual(first, second)


class TestPhotoOverflowAtomicity(_Base):
    def test_overflow_ids_recorded_before_text_and_not_resent(self):
        import pipeline.photos as photos

        listing = {
            "id": 1,
            "photo_refs": '[{"kind":"photo","id":11,"access_hash":22,'
                          '"file_reference":"","source_message_id":1}]',
        }
        long_text = "x" * (photos.CAPTION_LIMIT + 10)
        recorded = []
        state = {"fail_text": True}

        class _Client:
            def __init__(self):
                self.file_calls = 0
                self.text_calls = 0

            async def send_file(self, peer, files, caption=None,
                                formatting_entities=None, buttons=None,
                                parse_mode=None):
                self.file_calls += 1
                return types.SimpleNamespace(id=800)

            async def send_message(self, peer, text, formatting_entities=None):
                self.text_calls += 1
                if state["fail_text"]:
                    raise RuntimeError("boom after photos")
                return types.SimpleNamespace(id=801)

        client = _Client()
        with self.assertRaises(RuntimeError):
            asyncio.run(photos.send_post_with_photos(
                client, "@main", long_text, [], listing,
                on_photo_ids=lambda ids: recorded.extend(ids),
            ))
        self.assertEqual(recorded, [800], "ids stored before the text send")

        # Retry: stored overflow ids mean only the text is sent.
        state["fail_text"] = False
        main_id, extras = asyncio.run(photos.send_post_with_photos(
            client, "@main", long_text, [], listing,
            on_photo_ids=lambda ids: recorded.extend(ids),
        ))
        self.assertEqual((main_id, extras), (801, [800]))
        self.assertEqual(client.file_calls, 1, "photos never re-sent")


class TestBasicGroupAndInviteBinding(_Base):
    def test_basic_group_id_never_becomes_channel(self):
        import admin_bot
        from telethon.tl.types import PeerChat, PeerChannel

        self.assertEqual(
            admin_bot._channel_id_from_fwd(
                types.SimpleNamespace(from_id=PeerChat(chat_id=12345))
            ),
            -12345,
        )
        self.assertEqual(
            admin_bot._channel_id_from_fwd(
                types.SimpleNamespace(from_id=PeerChannel(channel_id=12345))
            ),
            -1000000012345,
        )
        did = db.add_destination(-12345, "basic", db_path=self.db_path)
        row = db.get_destination_by_id(did, db_path=self.db_path)
        self.assertEqual(row["chat_id"], "-12345")
        self.assertTrue(db.is_basic_group_id("-12345"))
        self.assertFalse(db.is_basic_group_id("-1001234567890"))

    def test_invite_mismatch_refused_and_left(self):
        import services.forwarders_manager as fwd_mgr

        class _Client:
            def __init__(self):
                self.left = []

            async def __call__(self, request):
                name = type(request).__name__
                if name == "CheckChatInviteRequest":
                    return types.SimpleNamespace(title="Other group")
                # ImportChatInviteRequest: opens a DIFFERENT chat (id 888).
                return types.SimpleNamespace(
                    chats=[types.SimpleNamespace(id=888, username=None)]
                )

            async def delete_dialog(self, peer):
                self.left.append(peer)

        client = _Client()
        status, peer = asyncio.run(fwd_mgr.join_via_bound_invite(
            client, "somehash", "-10099901"
        ))
        self.assertEqual(status, "mismatch")
        self.assertEqual(client.left, [peer], "wrong chat left immediately")

    def test_audit_log_redacts_invite_links(self):
        db.record_audit(
            "destination_link_updated", None,
            detail="id=1 link=https://t.me/+SuperSecretHash123",
            db_path=self.db_path,
        )
        logs = db.get_audit_logs(db_path=self.db_path)
        self.assertNotIn("SuperSecretHash123", logs[0]["detail"])
        self.assertIn("<redacted>", logs[0]["detail"])


class TestMainChannelPrecheck(_Base):
    def _publisher(self, entity):
        class _Publisher:
            def is_connected(self):
                return True

            async def get_entity(self, target):
                return entity

            async def get_permissions(self, ent, user):
                return types.SimpleNamespace(
                    is_creator=False, is_admin=False, post_messages=False
                )

        return _Publisher()

    def test_main_cannot_be_destination_and_must_be_postable(self):
        import admin_bot

        db.add_destination("@destgroup", "Dest", db_path=self.db_path)
        entity = types.SimpleNamespace(
            id=555, username="destgroup", title="Dest", broadcast=True,
            creator=False, admin_rights=None, default_banned_rights=None,
            left=False,
        )
        admin_bot.set_user_client(self._publisher(entity))
        try:
            ok, error, _w, _e = asyncio.run(
                admin_bot._precheck_main_channel("@destgroup")
            )
            self.assertFalse(ok)
            self.assertIn("already a destination", error)

            entity.username = "otherchan"
            ok, error, _w, _e = asyncio.run(
                admin_bot._precheck_main_channel("@otherchan")
            )
            self.assertFalse(ok)
            self.assertIn("cannot post", error)
        finally:
            admin_bot.set_user_client(None)

    def test_old_posts_warning(self):
        import admin_bot

        self._published_listing()
        entity = types.SimpleNamespace(
            id=777, username="newmain", title="New", broadcast=True,
            creator=True, admin_rights=None, default_banned_rights=None,
            left=False,
        )
        admin_bot.set_user_client(self._publisher(entity))
        old_dest = admin_bot.DEST_CHANNEL
        admin_bot.DEST_CHANNEL = "@oldmain"
        try:
            ok, _error, warnings, _e = asyncio.run(
                admin_bot._precheck_main_channel("@newmain")
            )
            self.assertTrue(ok)
            self.assertTrue(any("1 old post" in w for w in warnings))
        finally:
            admin_bot.DEST_CHANNEL = old_dest
            admin_bot.set_user_client(None)


if __name__ == "__main__":
    unittest.main()
