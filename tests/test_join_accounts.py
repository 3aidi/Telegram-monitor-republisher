"""Join/accounts package: classified join engine, verified membership,
per-account lock/cap/jitter, account identity/health, real removal,
QR race guard, picker/manual/invite join-on-add, sync-never-main."""

import asyncio
import os
import types
from unittest import mock

from tests._common import *  # noqa: F401,F403

import services.forwarders_manager as fwd_mgr
import services.forwarding_health as forwarding_health
from telethon.errors import (
    ChannelsTooMuchError,
    FloodWaitError,
    InviteHashExpiredError,
    InviteRequestSentError,
    PeerFloodError,
)
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import (
    CheckChatInviteRequest,
    ImportChatInviteRequest,
)


def _chat(cid, username=None, title="Group"):
    return types.SimpleNamespace(
        id=cid, username=username, title=title, megagroup=True, broadcast=False
    )


def _updates(*chats):
    return types.SimpleNamespace(chats=list(chats))


class FakeClient:
    def __init__(self, session="fwd1", user_id=1001, handler=None, dialogs=None):
        self.session_name = session
        self.user_id = user_id
        self.handler = handler
        self.calls = []
        self.left = []
        self._dialogs = dialogs or []
        self.connected = True
        self.authorized = True
        self.logged_out = False

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return self.authorized

    async def get_me(self):
        return types.SimpleNamespace(
            id=self.user_id, username=f"user{self.user_id}",
            phone="+1000", first_name="Fwd", last_name="",
        )

    async def get_dialogs(self, limit=None):
        return list(self._dialogs)

    async def get_entity(self, peer):
        raise ValueError("cannot resolve")

    async def delete_dialog(self, entity):
        self.left.append(entity)
        return True

    async def disconnect(self):
        self.connected = False

    async def log_out(self):
        self.logged_out = True
        self.connected = False
        return True

    async def __call__(self, request):
        self.calls.append(request)
        if self.handler is not None:
            return await self.handler(request)
        return True


class JoinAccountsBase(unittest.TestCase):
    def setUp(self):
        self._db = fresh_db(f"test_join_accts_{os.getpid()}_{id(self)}.db")
        self._old_db = db.DEFAULT_DB_PATH
        db.DEFAULT_DB_PATH = self._db
        forwarding_health.health.reset()

    def tearDown(self):
        db.DEFAULT_DB_PATH = self._old_db
        forwarding_health.health.reset()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self._db + suffix)
            except OSError:
                pass


class TestClassifiedJoinEngine(JoinAccountsBase):
    def test_floodwait_stops_persists_cooldown_and_blocks_next_run(self):
        db.add_forward_account("fwd1", user_id=1001, db_path=self._db)
        db.add_destination("@alpha", "Alpha", db_path=self._db)
        db.add_destination("@beta", "Beta", db_path=self._db)

        async def handler(req):
            raise FloodWaitError(req, capture=300)

        cl = FakeClient(handler=handler)
        res = asyncio.run(
            fwd_mgr.auto_join_destinations_for_client(cl, delay_seconds=0)
        )
        self.assertEqual((res["failed"], res["skipped"]), (1, 1))
        self.assertEqual(res["stopped_reason"], "floodwait")
        self.assertEqual(len(cl.calls), 1, "must not try the next destination")
        row = db.get_forward_account_by_session("fwd1", db_path=self._db)
        self.assertEqual(row["status"], "restricted")
        self.assertTrue(row["cooldown_until"])
        self.assertGreater(forwarding_health.health.cooldown_remaining(cl), 0)

        # Next run: cooling down, zero join attempts.
        res2 = asyncio.run(
            fwd_mgr.auto_join_destinations_for_client(cl, delay_seconds=0)
        )
        self.assertEqual(res2["stopped_reason"], "cooldown")
        self.assertEqual(len(cl.calls), 1)

    def test_peer_flood_and_channels_too_much_stop(self):
        for exc, kind in (
            (PeerFloodError(None), "peer_flood"),
            (ChannelsTooMuchError(None), "channels_too_much"),
        ):
            forwarding_health.health.reset()
            db.add_destination(f"@g_{kind}", kind, db_path=self._db)

            async def handler(req, exc=exc):
                raise exc

            cl = FakeClient(session=f"s_{kind}", handler=handler)
            res = asyncio.run(
                fwd_mgr.auto_join_destinations_for_client(
                    cl, delay_seconds=0,
                    destinations=[{"chat_id": f"@g_{kind}", "title": kind}],
                )
            )
            self.assertEqual(res["stopped_reason"], kind)
            self.assertEqual(res["failed"], 1)
            self.assertGreater(res["cooldown_seconds"], 0)

    def test_dead_invite_cleared_then_username_join_verified(self):
        did = db.add_destination(
            "@grp", "Grp", invite_link="https://t.me/+DeadHash",
            db_path=self._db,
        )

        async def handler(req):
            if isinstance(req, ImportChatInviteRequest):
                raise InviteHashExpiredError(req)
            return _updates(_chat(555, username="grp", title="Grp"))

        cl = FakeClient(handler=handler)
        res = asyncio.run(
            fwd_mgr.auto_join_destinations_for_client(cl, delay_seconds=0)
        )
        self.assertEqual(res["joined"], 1)
        row = db.get_destination_by_id(did, db_path=self._db)
        self.assertFalse(row.get("invite_link"), "dead invite must be cleared")

    def test_pending_approval_is_not_joined(self):
        async def handler(req):
            raise InviteRequestSentError(req)

        cl = FakeClient(handler=handler)
        res = asyncio.run(
            fwd_mgr.auto_join_destinations_for_client(
                cl, delay_seconds=0,
                destinations=[{"chat_id": "@locked", "title": "Locked"}],
            )
        )
        self.assertEqual((res["joined"], res["pending"], res["failed"]), (0, 1, 0))

        async def empty_handler(req):
            return _updates()  # Updates with no chat = no membership

        cl2 = FakeClient(session="fwd2", handler=empty_handler)
        res2 = asyncio.run(
            fwd_mgr.auto_join_destinations_for_client(
                cl2, delay_seconds=0,
                destinations=[{"chat_id": "@locked2", "title": "Locked2"}],
            )
        )
        self.assertEqual((res2["joined"], res2["pending"]), (0, 1))

    def test_wrong_chat_rejected_and_left(self):
        db.add_destination(
            "-100111", "Wanted", invite_link="https://t.me/+WrongHash",
            db_path=self._db,
        )
        wrong = _chat(222, title="Stranger")

        async def handler(req):
            return _updates(wrong)

        cl = FakeClient(handler=handler)
        res = asyncio.run(
            fwd_mgr.auto_join_destinations_for_client(cl, delay_seconds=0)
        )
        self.assertEqual((res["joined"], res["failed"]), (0, 1))
        self.assertIn("wrong_chat", res["details"][0][1])
        self.assertEqual(cl.left, [wrong])

    def test_username_failure_counted(self):
        async def handler(req):
            if isinstance(req, JoinChannelRequest) and req.channel == "@bad":
                raise RuntimeError("boom")
            return _updates(_chat(777, username="good"))

        cl = FakeClient(handler=handler)
        res = asyncio.run(
            fwd_mgr.auto_join_destinations_for_client(
                cl, delay_seconds=0,
                destinations=[
                    {"chat_id": "@bad", "title": "Bad"},
                    {"chat_id": "@good", "title": "Good"},
                ],
            )
        )
        self.assertEqual((res["joined"], res["failed"]), (1, 1))
        self.assertEqual(len(res["details"]), 2)

    def test_dialogs_paginated_past_250(self):
        dialogs = [
            types.SimpleNamespace(entity=_chat(1000 + i, username=f"g{i}"))
            for i in range(300)
        ]
        dialogs.append(types.SimpleNamespace(entity=_chat(9999, username="target")))
        seen_limits = []

        class PagedClient(FakeClient):
            async def iter_dialogs(self, limit=None):
                seen_limits.append(limit)
                for d in dialogs:
                    yield d

        cl = PagedClient()
        res = asyncio.run(
            fwd_mgr.auto_join_destinations_for_client(
                cl, delay_seconds=0,
                destinations=[{"chat_id": "@target", "title": "Target"}],
            )
        )
        self.assertEqual(res["already_member"], 1)
        self.assertEqual(cl.calls, [])
        self.assertEqual(seen_limits, [None])

    def test_per_account_join_lock_serializes(self):
        active = 0
        peak = 0

        async def handler(req):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.03)
            active -= 1
            return _updates(_chat(4242, username="lockgrp"))

        cl = FakeClient(handler=handler)
        dest = [{"chat_id": "@lockgrp", "title": "Lock"}]

        async def run():
            await asyncio.gather(
                fwd_mgr.auto_join_destinations_for_client(
                    cl, delay_seconds=0, destinations=dest
                ),
                fwd_mgr.auto_join_destinations_for_client(
                    cl, delay_seconds=0, destinations=dest
                ),
            )

        asyncio.run(run())
        self.assertEqual(peak, 1)

    def test_daily_cap_for_new_account(self):
        db.add_forward_account("fwd1", user_id=1001, db_path=self._db)
        db.record_forward_join("fwd1", db_path=self._db)
        db.record_forward_join("fwd1", db_path=self._db)
        cl = FakeClient()
        with mock.patch.object(fwd_mgr, "JOIN_DAILY_CAP_NEW", 2):
            res = asyncio.run(
                fwd_mgr.auto_join_destinations_for_client(
                    cl, delay_seconds=0,
                    destinations=[{"chat_id": "@capped", "title": "Capped"}],
                )
            )
        self.assertEqual(res["stopped_reason"], "daily_cap")
        self.assertEqual(cl.calls, [])

    def test_jittered_pacing(self):
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)

        async def handler(req):
            return _updates(_chat(3131, username="j1"))

        cl = FakeClient(handler=handler)
        with mock.patch.object(fwd_mgr.random, "uniform", return_value=1.5), \
                mock.patch.object(fwd_mgr.asyncio, "sleep", fake_sleep):
            asyncio.run(
                fwd_mgr.auto_join_destinations_for_client(
                    cl, delay_seconds=10,
                    destinations=[
                        {"chat_id": "@j1", "title": "J1"},
                        {"chat_id": "@j1", "title": "J1 again"},
                    ],
                )
            )
        self.assertEqual(sleeps, [15.0])


class TestAccountIdentityHealth(JoinAccountsBase):
    def test_dedupe_by_user_id_and_status_columns(self):
        first = db.add_forward_account(
            "s1", user_id=42, display_name="A", db_path=self._db
        )
        second = db.add_forward_account(
            "s2", user_id=42, display_name="A2", db_path=self._db
        )
        self.assertEqual(first, second)
        rows = db.list_forward_accounts(db_path=self._db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_name"], "s2")
        self.assertEqual(rows[0]["user_id"], 42)
        self.assertIn("status", rows[0])
        self.assertIn("cooldown_until", rows[0])

    def test_probe_and_record_alerts_once(self):
        db.add_forward_account("fwd1", user_id=1001, db_path=self._db)
        cl = FakeClient()
        cl.authorized = False
        sent = []

        class Bot:
            async def send_message(self, peer, text, **kw):
                sent.append(text)

        async def run():
            p1 = await fwd_mgr.check_and_record_account_health(
                cl, "fwd1", bot_client=Bot(), admin_user_id=9
            )
            p2 = await fwd_mgr.check_and_record_account_health(
                cl, "fwd1", bot_client=Bot(), admin_user_id=9
            )
            return p1, p2

        p1, _p2 = asyncio.run(run())
        self.assertEqual(p1["status"], "unauthorized")
        self.assertEqual(len(sent), 1, "alert throttled after successful send")
        row = db.get_forward_account_by_session("fwd1", db_path=self._db)
        self.assertEqual(row["status"], "unauthorized")
        self.assertFalse(forwarding_health.health.is_available(cl))

    def test_probe_rejects_main_and_duplicate(self):
        cl = FakeClient(user_id=777)
        probe = asyncio.run(
            fwd_mgr.probe_forward_account(cl, main_user_id=777)
        )
        self.assertEqual(probe["status"], "rejected_main")
        probe2 = asyncio.run(
            fwd_mgr.probe_forward_account(cl, seen_user_ids={777})
        )
        self.assertEqual(probe2["status"], "duplicate")

    def test_health_availability_and_alert_marking(self):
        now = [1000.0]
        health = forwarding_health.ForwardingHealth(clock=lambda: now[0])
        cl = FakeClient()
        self.assertTrue(health.is_available(cl))
        cl.connected = False
        self.assertFalse(health.is_available(cl))
        cl.connected = True
        health.note_authorized(cl, False)
        self.assertFalse(health.is_available(cl))

        self.assertTrue(health.alert_due("k"))
        health.note_alert_attempt("k", retry_seconds=60)
        self.assertFalse(health.alert_due("k"), "failed send backs off briefly")
        now[0] += 61
        self.assertTrue(health.alert_due("k"), "failed send is retried")
        health.mark_alert_sent("k", 1800)
        now[0] += 61
        self.assertFalse(health.alert_due("k"), "sent alert throttles fully")

    def test_alert_marked_sent_only_after_success(self):
        import pipeline.publish as publish

        sent = []
        fail = [True]

        class Bot:
            async def send_message(self, peer, text, **kw):
                if fail[0]:
                    raise RuntimeError("dm failed")
                sent.append(text)

        old_admin = publish.m.ADMIN_USER_ID
        publish.m.ADMIN_USER_ID = 123
        try:
            asyncio.run(publish._alert_forwarding(Bot(), "k1", "hello"))
            self.assertEqual(sent, [])
            # Attempt backoff elapsed -> due again (not marked sent).
            forwarding_health.health._alert_attempt_next.clear()
            self.assertTrue(forwarding_health.health.alert_due("k1"))
            fail[0] = False
            asyncio.run(publish._alert_forwarding(Bot(), "k1", "hello"))
            self.assertEqual(len(sent), 1)
            self.assertFalse(forwarding_health.health.alert_due("k1"))
        finally:
            publish.m.ADMIN_USER_ID = old_admin


class TestLoginAndRemoval(JoinAccountsBase):
    def _entry(self, client, session="new_sess", generation=1):
        fwd_mgr._in_flight_logins[555] = {
            "client": client, "session_name": session,
            "session_path": session, "login_type": "qr",
            "generation": generation,
        }

    def tearDown(self):
        fwd_mgr._in_flight_logins.pop(555, None)
        super().tearDown()

    def test_save_refuses_unauthorized_and_main(self):
        cl = FakeClient(session="new_sess")
        cl.authorized = False
        self._entry(cl)
        acct = asyncio.run(fwd_mgr.save_and_activate_account(555))
        self.assertEqual(acct["error"], "not_authorized")
        self.assertEqual(db.list_forward_accounts(db_path=self._db), [])

        cl2 = FakeClient(session="new_sess2", user_id=777)
        self._entry(cl2, session="new_sess2")
        acct2 = asyncio.run(
            fwd_mgr.save_and_activate_account(555, main_user_id=777)
        )
        self.assertEqual(acct2["error"], "main_account")
        self.assertTrue(cl2.logged_out)
        self.assertEqual(db.list_forward_accounts(db_path=self._db), [])

    def test_save_dedupes_and_reports_previous_session(self):
        db.add_forward_account("old_sess", user_id=1001, db_path=self._db)
        cl = FakeClient(session="new_sess", user_id=1001)
        self._entry(cl)
        acct = asyncio.run(fwd_mgr.save_and_activate_account(555))
        self.assertEqual(acct["previous_session_name"], "old_sess")
        rows = db.list_forward_accounts(db_path=self._db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "ok")
        self.assertEqual(rows[0]["user_id"], 1001)

    def test_qr_stale_watcher_touches_nothing(self):
        release = asyncio.Event()

        class FakeQR:
            async def wait(self, timeout=120.0):
                await release.wait()

        old_client = FakeClient(session="old_qr")
        self._entry(old_client, session="old_qr", generation=1)
        fwd_mgr._in_flight_logins[555]["qr_login"] = FakeQR()

        async def run():
            task = asyncio.create_task(
                fwd_mgr.wait_for_qr_login(555, generation=1)
            )
            await asyncio.sleep(0)
            # A newer login supersedes it.
            new_client = FakeClient(session="new_qr")
            self._entry(new_client, session="new_qr", generation=2)
            release.set()
            ok, status, _cl = await task
            self.assertFalse(ok)
            self.assertEqual(status, "STALE")
            self.assertIs(
                fwd_mgr._in_flight_logins[555]["client"], new_client,
                "stale watcher must not clear the new login",
            )
            self.assertTrue(new_client.connected)

        asyncio.run(run())

    def test_real_remove_logs_out_deletes_session_warns_env(self):
        import tempfile

        tmp = tempfile.mkdtemp()
        for name in ("fwd1.session", "fwd1.session-journal", "other.session"):
            with open(os.path.join(tmp, name), "w") as fh:
                fh.write("x")
        cl = FakeClient(session="fwd1")
        cl.session = types.SimpleNamespace(
            filename=os.path.join(tmp, "fwd1.session")
        )
        with mock.patch.dict(
            os.environ, {"FORWARD_SESSION_NAMES": "fwd1,other"}
        ):
            report = asyncio.run(
                fwd_mgr.remove_forward_account_session(cl, "fwd1", base_dir=tmp)
            )
        self.assertTrue(report["logged_out"])
        self.assertTrue(cl.logged_out)
        self.assertFalse(os.path.exists(os.path.join(tmp, "fwd1.session")))
        self.assertFalse(
            os.path.exists(os.path.join(tmp, "fwd1.session-journal"))
        )
        self.assertTrue(os.path.exists(os.path.join(tmp, "other.session")))
        self.assertIn("FORWARD_SESSION_NAMES", report["env_warning"])


class TestAddFlowsJoin(JoinAccountsBase):
    def setUp(self):
        super().setUp()
        import admin_bot as ab

        self.ab = ab
        self._old_fwd = list(ab.forward_clients_ref)
        self._old_user = ab.user_client_ref
        import main as main_mod

        self._main_mod = main_mod
        self._old_pool = list(main_mod.forward_clients_pool)

    def tearDown(self):
        self.ab.set_forward_clients(self._old_fwd)
        self.ab.user_client_ref = self._old_user
        self._main_mod.forward_clients_pool = self._old_pool
        super().tearDown()

    def test_picker_add_joins_forwarders_honest_message(self):
        import admin.chat_picker_ui as ui

        async def handler(req):
            return _updates(_chat(123, username="shop", title="Shop"))

        cl = FakeClient(handler=handler)
        self.ab.set_forward_clients([cl])
        self.ab.user_client_ref = None
        replies = []

        class Event:
            async def reply(self, text, **kw):
                replies.append(text)

        shared = {
            "purpose": "destination", "raw_id": 123, "title": "Shop",
            "username": "shop", "is_channel": True,
        }
        asyncio.run(ui._handle_shared_peer(Event(), shared))
        self.assertTrue(any(isinstance(c, JoinChannelRequest) for c in cl.calls))
        self.assertIn("Joined (verified)", replies[0])
        self.assertNotIn("bot is admin there now", replies[0])

    def test_manual_add_joins_forwarders(self):
        import admin.destinations_ui as dui

        class ManualClient(FakeClient):
            async def get_entity(self, peer):
                return _chat(555, username="newgrp", title="New Group")

        async def handler(req):
            return _updates(_chat(555, username="newgrp", title="New Group"))

        cl = ManualClient(handler=handler)
        self.ab.set_forward_clients([cl])
        self.ab.user_client_ref = None
        replies = []

        class Event:
            async def reply(self, text, **kw):
                replies.append(text)

        asyncio.run(dui._run_add_destination_flow(Event(), "@newgrp"))
        self.assertIn("Joined (verified)", replies[0])
        dests = db.list_destinations(db_path=self._db)
        self.assertEqual([d["chat_id"] for d in dests], ["@newgrp"])

    def test_invite_add_never_joins_main(self):
        import admin.destinations_ui as dui

        main_calls = []

        class MainClient(FakeClient):
            async def __call__(self, request):
                main_calls.append(request)
                assert not isinstance(request, ImportChatInviteRequest), \
                    "main must never import a destination invite"
                return types.SimpleNamespace(title="Secret Group")

        async def handler(req):
            if isinstance(req, CheckChatInviteRequest):
                return types.SimpleNamespace(title="Secret Group")
            return _updates(_chat(888, title="Secret Group"))

        cl = FakeClient(handler=handler)
        self.ab.set_forward_clients([cl])
        self.ab.user_client_ref = MainClient(session="monitor_session")
        replies = []

        class Event:
            async def reply(self, text, **kw):
                replies.append(text)

        asyncio.run(
            dui._run_add_destination_flow(Event(), "https://t.me/+SecretHash1")
        )
        dests = db.list_destinations(db_path=self._db)
        self.assertEqual(len(dests), 1)
        self.assertEqual(dests[0]["chat_id"], "-1000000000888")
        self.assertIn("Destination Added", replies[0])

    def test_sync_never_uses_main(self):
        import pipeline.ingest as ingest

        main_cl = FakeClient(session="monitor_session")
        main_cl._dialogs = [
            types.SimpleNamespace(entity=_chat(111, title="Main Group"))
        ]
        self.ab.user_client_ref = main_cl
        added = asyncio.run(
            ingest.sync_destinations_from_forward_client(main_cl)
        )
        self.assertEqual(added, 0)
        self.assertEqual(db.list_destinations(db_path=self._db), [])
        joined = asyncio.run(
            ingest.handle_joined_destination_group(
                main_cl, _chat(111, title="Main Group")
            )
        )
        self.assertFalse(joined)

    def test_forwarder_status_labels_honest(self):
        import admin.destinations_ui as dui

        offline = {"session_name": "a", "active": 1, "status": "ok"}
        self.assertEqual(dui._forwarder_status(offline, 1, set()), "🔴 Offline")
        unauth = {"session_name": "a", "active": 1, "status": "unauthorized"}
        self.assertIn("Unauthorized", dui._forwarder_status(unauth, 1, {"a"}))
        ready = {"session_name": "a", "active": 1, "status": "ok"}
        self.assertEqual(dui._forwarder_status(ready, 2, {"a"}), "🟢 Ready")

    def test_pause_and_resume_callbacks(self):
        import admin.callbacks.forwarders as fwd_cb

        aid = db.add_forward_account(
            "fwd1", user_id=1001, display_name="Fwd One", db_path=self._db
        )
        cl = FakeClient()
        self.ab.set_forward_clients([cl])

        class Event:
            def __init__(self):
                self.client = self
                self.answers = []

            async def answer(self, text=None, alert=False):
                self.answers.append(text)

            async def edit(self, text, buttons=None, parse_mode=None):
                pass

            async def delete(self):
                pass

            async def send_message(self, *a, **kw):
                pass

        asyncio.run(fwd_cb.handle(None, Event(), f"fwdpause:{aid}"))
        row = db.list_forward_accounts(db_path=self._db)[0]
        self.assertEqual((row["active"], row["status"]), (0, "paused"))
        self.assertNotIn(cl, self.ab.forward_clients_ref)

        asyncio.run(fwd_cb.handle(None, Event(), f"fwdresume:{aid}"))
        row = db.list_forward_accounts(db_path=self._db)[0]
        self.assertEqual(row["active"], 1)
        self.assertIn(cl, self.ab.forward_clients_ref)


if __name__ == "__main__":
    unittest.main()
