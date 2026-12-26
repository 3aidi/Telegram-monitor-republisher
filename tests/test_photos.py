"""PHOTO-1 tests: photo listings wait for a human, show the image in
Pending, and publish WITH the photo on approve. Albums are one listing."""

import types
from unittest import mock

from tests._common import *  # noqa: F401,F403
from tests._common import _P5FakeBot, _P5FakeMsg, _P5FakeUserClient, _dispatch_callback

import pipeline.photos as photos


def _photo(pid):
    return types.SimpleNamespace(
        id=pid, access_hash=pid * 10, file_reference=b"ref-%d" % pid
    )


class _PhotoMsg(_P5FakeMsg):
    def __init__(self, mid, text="", photo_id=None, grouped_id=None, chat=None):
        media = (
            types.SimpleNamespace(photo=_photo(photo_id))
            if photo_id is not None
            else None
        )
        super().__init__(mid, text=text, media=media, chat=chat)
        self.photo = _photo(photo_id) if photo_id is not None else None
        self.document = None
        self.grouped_id = grouped_id


class _PhotoUserClient(_P5FakeUserClient):
    """User client that can send/download photos and re-fetch source msgs."""

    def __init__(self):
        super().__init__()
        self.files = []
        self.source_msgs = {}
        self.download_ok = True
        self.fail_first_send_file = None

    async def send_file(self, peer, file, caption=None, formatting_entities=None,
                        buttons=None, parse_mode=None, **kw):
        if self.fail_first_send_file is not None:
            exc, self.fail_first_send_file = self.fail_first_send_file, None
            raise exc
        self.files.append({
            "peer": peer, "file": file, "caption": caption,
            "entities": formatting_entities, "buttons": buttons,
        })
        if isinstance(file, (list, tuple)):
            out = []
            for _ in file:
                self._send_ids += 1
                out.append(_P5FakeMsg(self._send_ids, text=caption))
            return out
        self._send_ids += 1
        return _P5FakeMsg(self._send_ids, text=caption)

    async def get_messages(self, peer, limit=None, ids=None):
        if ids is not None:
            return self.source_msgs.get(ids)
        return list(self.scan.get(peer, []))[:limit]

    async def download_media(self, msg, file=None, **kw):
        if not self.download_ok:
            return None
        pid = getattr(getattr(msg, "photo", None), "id", None)
        if pid is None:
            pid = getattr(msg, "id", 0)
        return b"JPEG-%s" % str(pid).encode()


class _PhotoBot(_P5FakeBot):
    def __init__(self):
        super().__init__()
        self.files = []

    async def send_file(self, peer, file, caption=None, buttons=None,
                        parse_mode=None, **kw):
        self._n += 1
        self.files.append({
            "peer": peer, "file": file, "caption": caption,
            "buttons": buttons or [], "parse_mode": parse_mode,
        })
        return _P5FakeMsg(self._n, text=caption)


_ANALYSIS = {
    "is_listing": True, "blocked": False, "block_reason": "",
    "platform": "bybit", "intent": "sell",
    "content": ["Bybit verified account", "Fresh stock available"],
}


class TestPhotoReview(unittest.TestCase):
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
        self._db_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), f"test_photo_{self._seq}.db"
        )
        db.init_db(self._db_path)
        self._saved = {
            "admin_id": admin_bot.ADMIN_USER_ID,
            "main_admin_id": main.ADMIN_USER_ID,
            "main_dest": main.DEST_CHANNEL,
            "admin_dest": admin_bot.DEST_CHANNEL,
            "contact": main.CONTACT_USERNAME,
            "db_default": db.DEFAULT_DB_PATH,
            "interval": publish_guard.PUBLISH_INTERVAL,
            "lock": publish_guard._publish_lock,
            "user_ref": admin_bot.user_client_ref,
        }
        db.DEFAULT_DB_PATH = self._db_path
        publish_guard.set_publish_interval(0.0)
        publish_guard._publish_lock = asyncio.Lock()
        admin_bot.ADMIN_USER_ID = self.ADMIN
        main.ADMIN_USER_ID = self.ADMIN
        main.DEST_CHANNEL = "-1007770001"
        admin_bot.DEST_CHANNEL = "-1007770001"
        main.CONTACT_USERNAME = "testcontact"
        admin_bot._wizard_state.clear()
        admin_bot._drafts.clear()
        self.user_client = _PhotoUserClient()
        admin_bot.set_user_client(self.user_client)
        self.bot = _PhotoBot()
        admin_bot.setup_admin_handlers(self.bot)
        chan = next(_P5_SUPPLIER_CHANNELS)
        db.add_supplier(f"@photo_src_{self._seq}", channel_id=-1008830000 + chan)
        self.supplier = db.get_supplier_by_chat(username=f"photo_src_{self._seq}")
        self.chat = types.SimpleNamespace(id=self.supplier["channel_id"])

    def tearDown(self):
        import admin_bot
        import main

        admin_bot.set_user_client(self._saved["user_ref"])
        admin_bot._wizard_state.clear()
        admin_bot._drafts.clear()
        admin_bot.ADMIN_USER_ID = self._saved["admin_id"]
        main.ADMIN_USER_ID = self._saved["main_admin_id"]
        main.DEST_CHANNEL = self._saved["main_dest"]
        admin_bot.DEST_CHANNEL = self._saved["admin_dest"]
        main.CONTACT_USERNAME = self._saved["contact"]
        db.DEFAULT_DB_PATH = self._saved["db_default"]
        publish_guard.set_publish_interval(self._saved["interval"])
        publish_guard._publish_lock = self._saved["lock"]
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(self._db_path + suffix)
            except OSError:
                pass

    async def _ingest_and_drain(self, *msgs, analysis=None):
        for msg in msgs:
            self.user_client.source_msgs[msg.id] = msg
            await self.ingest_mod._process_supplier_message(
                self.user_client, self.bot, self.supplier, msg
            )
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        with db.db_session() as conn:
            conn.execute(
                "UPDATE listings SET hold_until = ? WHERE status = 'held'", (past,)
            )
        with mock.patch(
            "services.ai_rephraser.analyze_message",
            new=mock.AsyncMock(return_value=dict(analysis or _ANALYSIS)),
        ):
            await self.workers_mod.drain_held_listings(
                self.user_client, self.bot, 50
            )

    def _forward_msg_ids(self, listing_id):
        with db.db_session() as conn:
            rows = conn.execute(
                "SELECT published_message_id FROM forwardings WHERE listing_id = ?",
                (listing_id,),
            ).fetchall()
        return sorted(r["published_message_id"] for r in rows)

    # ---- gate: photo never auto-publishes -------------------------------
    def test_photo_listing_goes_pending_not_auto_published(self):
        async def _run():
            msg = _PhotoMsg(
                710000 + self._seq,
                text="WTS Bybit verified account $100",
                photo_id=501,
                chat=self.chat,
            )
            await self._ingest_and_drain(msg)
            listing = db.get_listing_by_source(self.supplier["id"], msg.id)
            self.assertEqual(listing["status"], "pending_approval")
            self.assertEqual(self.user_client.sent, [], "never auto-published")
            self.assertEqual(self.user_client.files, [], "never auto-published")
            refs = photos.listing_photo_refs(listing)
            self.assertEqual([r["id"] for r in refs], [501])
            with db.db_session() as conn:
                audit = conn.execute(
                    "SELECT COUNT(*) AS c FROM audit_log WHERE listing_id = ? "
                    "AND action = 'photo_review'",
                    (listing["id"],),
                ).fetchone()
            self.assertEqual(audit["c"], 1)
            # The routing card already carries the photo for the admin.
            self.assertEqual(len(self.bot.files), 1)
            self.assertIn("photo(s) attached", self.bot.files[0]["caption"])

        asyncio.run(_run())

    def test_photo_gates_block_both_auto_paths(self):
        from pipeline.evaluate import auto_publish_ok, deterministic_fallback_publish_ok

        self.assertTrue(auto_publish_ok("sell", False, True, None))
        self.assertFalse(auto_publish_ok("sell", False, True, None, has_photo=True))
        with mock.patch.object(self.main_mod, "FALLBACK_AUTOPUBLISH", True), \
                mock.patch.object(self.main_mod, "DETERMINISTIC_FALLBACK", True):
            kwargs = dict(
                paused=False, risky_keyword=None, has_payment_proof=None,
                has_clear_signal=True, body_ok=True,
                raw_text="WTB wise account", rendered_body="WTB wise account",
                platform="wise",
            )
            self.assertFalse(
                deterministic_fallback_publish_ok(**kwargs, has_photo=True)
            )

    # ---- Pending card shows the photo ------------------------------------
    def test_pending_card_sends_photo_with_approve_button(self):
        async def _run():
            msg = _PhotoMsg(
                720000 + self._seq, text="WTS Bybit verified account $100",
                photo_id=502, chat=self.chat,
            )
            await self._ingest_and_drain(msg)
            listing = db.get_pending_listings(limit=1)[0]
            self.bot.files.clear()
            await self.admin_mod.send_approval_prompt(
                self.bot, self.ADMIN, listing, queue_pos="1/1"
            )
            self.assertEqual(len(self.bot.files), 1, "photo must show in Pending")
            card = self.bot.files[0]
            self.assertEqual(card["file"].getvalue(), b"JPEG-502")
            self.assertEqual(card["file"].name, "photo.jpg")
            self.assertIn("photo(s) attached", card["caption"])
            self.assertIn(
                f"approve:{listing['id']}",
                _button_datas({"buttons": card["buttons"]}),
            )

        asyncio.run(_run())

    def test_pending_card_warns_when_photo_cannot_load(self):
        async def _run():
            msg = _PhotoMsg(
                730000 + self._seq, text="WTS Bybit verified account $100",
                photo_id=503, chat=self.chat,
            )
            await self._ingest_and_drain(msg)
            listing = db.get_pending_listings(limit=1)[0]
            self.bot.files.clear()
            self.bot.sent.clear()
            self.user_client.download_ok = False
            await self.admin_mod.send_approval_prompt(
                self.bot, self.ADMIN, listing, queue_pos="1/1"
            )
            self.assertEqual(self.bot.files, [])
            self.assertTrue(
                any("could not be loaded" in m["text"] for m in self.bot.sent)
            )
            self.assertIn(
                f"approve:{listing['id']}", _all_button_datas(self.bot)
            )

        asyncio.run(_run())

    # ---- approve publishes WITH photo ------------------------------------
    def test_approve_publishes_with_photo(self):
        async def _run():
            db.add_destination("-1007770099", "DestPhoto")
            msg = _PhotoMsg(
                740000 + self._seq, text="WTS Bybit verified account $100",
                photo_id=504, chat=self.chat,
            )
            await self._ingest_and_drain(msg)
            listing = db.get_pending_listings(limit=1)[0]
            await _dispatch_callback(self.bot, f"approve:{listing['id']}", self.ADMIN)
            row = db.get_listing_by_id(listing["id"])
            self.assertEqual(row["status"], "published")
            self.assertEqual(len(self.user_client.files), 1)
            sent = self.user_client.files[0]
            self.assertEqual(sent["file"].id, 504, "published by photo reference")
            self.assertIn("Bybit verified account", sent["caption"])
            self.assertEqual(
                self._forward_msg_ids(listing["id"]), [row["published_message_id"]]
            )

        asyncio.run(_run())

    def test_approve_long_post_publishes_photo_and_full_text(self):
        async def _run():
            db.add_destination("-1007770098", "DestPhotoLong")
            msg = _PhotoMsg(
                750000 + self._seq, text="WTS Bybit verified account $100",
                photo_id=505, chat=self.chat,
            )
            await self._ingest_and_drain(msg)
            listing = db.get_pending_listings(limit=1)[0]
            long_body = "\n".join(
                f"Detail line {i} " + "x" * 60 for i in range(30)
            )
            db.update_listing_content(listing["id"], clean_text=long_body)
            await _dispatch_callback(self.bot, f"approve:{listing['id']}", self.ADMIN)
            row = db.get_listing_by_id(listing["id"])
            self.assertEqual(row["status"], "published")
            # Photo sent separately (caption overflow), full text intact.
            self.assertEqual(len(self.user_client.files), 1)
            self.assertFalse(self.user_client.files[0]["caption"])
            self.assertEqual(len(self.user_client.sent), 1)
            self.assertIn("Detail line 29", self.user_client.sent[0]["text"])
            extras = db.get_published_photo_message_ids(row)
            self.assertEqual(len(extras), 1)
            self.assertEqual(
                self._forward_msg_ids(listing["id"]),
                sorted([row["published_message_id"]] + extras),
                "destinations must receive the photo copy too",
            )

        asyncio.run(_run())

    def test_approved_worker_publishes_with_photo(self):
        """Approve while the user client is down queues the listing; the
        approved worker must still publish it WITH the photo."""
        async def _run():
            msg = _PhotoMsg(
                745000 + self._seq, text="WTS Bybit verified account $100",
                photo_id=506, chat=self.chat,
            )
            await self._ingest_and_drain(msg)
            listing = db.get_pending_listings(limit=1)[0]
            db.update_listing_status(listing["id"], "approved")
            stop = asyncio.Event()
            task = asyncio.create_task(
                self.workers_mod.approved_listings_worker(
                    self.user_client, stop, self.bot
                )
            )
            try:
                for _ in range(200):
                    if self.user_client.files:
                        break
                    await asyncio.sleep(0.02)
            finally:
                stop.set()
                await asyncio.wait_for(task, timeout=10)
            row = db.get_listing_by_id(listing["id"])
            self.assertEqual(row["status"], "published")
            self.assertEqual(self.user_client.files[0]["file"].id, 506)
            self.assertIn(
                "Bybit verified account", self.user_client.files[0]["caption"]
            )

        asyncio.run(_run())

    # ---- albums ------------------------------------------------------------
    def test_album_is_one_listing_and_publishes_all_photos(self):
        async def _run():
            db.add_destination("-1007770097", "DestAlbum")
            base = 760000 + self._seq * 10
            msgs = [
                _PhotoMsg(base, text="WTS Bybit verified account $100",
                          photo_id=601, grouped_id=424242, chat=self.chat),
                _PhotoMsg(base + 1, text="", photo_id=602,
                          grouped_id=424242, chat=self.chat),
                _PhotoMsg(base + 2, text="", photo_id=603,
                          grouped_id=424242, chat=self.chat),
            ]
            await self._ingest_and_drain(*msgs)
            with db.db_session() as conn:
                count = conn.execute(
                    "SELECT COUNT(*) AS c FROM listings WHERE supplier_id = ?",
                    (self.supplier["id"],),
                ).fetchone()["c"]
            self.assertEqual(count, 1, "album siblings must not spawn listings")
            listing = db.get_pending_listings(limit=1)[0]
            self.assertEqual(
                [r["id"] for r in photos.listing_photo_refs(listing)],
                [601, 602, 603],
            )
            # Pending card: album first, then the card with buttons.
            self.bot.files.clear()
            self.bot.sent.clear()
            await self.admin_mod.send_approval_prompt(
                self.bot, self.ADMIN, listing, queue_pos="1/1"
            )
            self.assertEqual(len(self.bot.files), 1)
            self.assertEqual(len(self.bot.files[0]["file"]), 3)
            self.assertIn("3 photo(s)", self.bot.files[0]["caption"])
            self.assertIn(f"approve:{listing['id']}", _all_button_datas(self.bot))

            await _dispatch_callback(self.bot, f"approve:{listing['id']}", self.ADMIN)
            row = db.get_listing_by_id(listing["id"])
            self.assertEqual(row["status"], "published")
            sent = self.user_client.files[-1]
            self.assertEqual([f.id for f in sent["file"]], [601, 602, 603])
            self.assertIn("Bybit verified account", sent["caption"][0])
            extras = db.get_published_photo_message_ids(row)
            self.assertEqual(len(extras), 2)
            self.assertEqual(
                self._forward_msg_ids(listing["id"]),
                sorted([row["published_message_id"]] + extras),
            )

        asyncio.run(_run())

    def test_album_caption_on_later_item_is_adopted(self):
        async def _run():
            base = 770000 + self._seq * 10
            msgs = [
                _PhotoMsg(base, text="", photo_id=701,
                          grouped_id=515151, chat=self.chat),
                _PhotoMsg(base + 1, text="WTS Bybit verified account $100",
                          photo_id=702, grouped_id=515151, chat=self.chat),
            ]
            await self._ingest_and_drain(*msgs)
            listing = db.get_pending_listings(limit=1)[0]
            self.assertEqual(listing["raw_text"], "WTS Bybit verified account $100")
            self.assertEqual(
                [r["id"] for r in photos.listing_photo_refs(listing)], [701, 702]
            )
            self.assertEqual(self.user_client.files, [], "still never auto")

        asyncio.run(_run())

    # ---- captionless dedup (PR #36) must not regress -----------------------
    def test_captionless_photos_are_not_duplicates_of_each_other(self):
        async def _run():
            base = 780000 + self._seq * 10
            msgs = [
                _PhotoMsg(base, text="", photo_id=801, chat=self.chat),
                _PhotoMsg(base + 1, text="", photo_id=802, chat=self.chat),
            ]
            await self._ingest_and_drain(*msgs)
            rows = [
                db.get_listing_by_source(self.supplier["id"], m.id) for m in msgs
            ]
            self.assertEqual([r["status"] for r in rows],
                             ["skipped_photo_no_caption"] * 2)
            self.assertNotEqual(rows[0]["fingerprint"], rows[1]["fingerprint"])
            # Re-delivery of the same captionless photo stays one row.
            await self.ingest_mod._process_supplier_message(
                self.user_client, self.bot, self.supplier, msgs[0]
            )
            with db.db_session() as conn:
                count = conn.execute(
                    "SELECT COUNT(*) AS c FROM listings WHERE supplier_id = ?",
                    (self.supplier["id"],),
                ).fetchone()["c"]
            self.assertEqual(count, 2)

        asyncio.run(_run())


    # ---- photo caption rule (Mahmoud) --------------------------------------
    def test_captionless_photo_auto_skipped(self):
        async def _run():
            msg = _PhotoMsg(810000 + self._seq, text="", photo_id=1001,
                            chat=self.chat)
            await self._ingest_and_drain(msg)
            listing = db.get_listing_by_source(self.supplier["id"], msg.id)
            self.assertEqual(listing["status"], "skipped_photo_no_caption")
            self.assertEqual(db.get_pending_listings(limit=5), [])
            self.assertEqual(self.user_client.files, [])
            skips = db.get_skipped_listings(limit=5)
            self.assertTrue(any(k["reason"] == "photo_no_caption" for k in skips))
        asyncio.run(_run())

    def test_captionless_album_auto_skipped_one_listing(self):
        async def _run():
            base = 820000 + self._seq * 10
            msgs = [
                _PhotoMsg(base, text="", photo_id=1101, grouped_id=616161,
                          chat=self.chat),
                _PhotoMsg(base + 1, text="", photo_id=1102, grouped_id=616161,
                          chat=self.chat),
            ]
            await self._ingest_and_drain(*msgs)
            with db.db_session() as conn:
                rows = conn.execute(
                    "SELECT status FROM listings WHERE supplier_id = ?",
                    (self.supplier["id"],),
                ).fetchall()
            self.assertEqual([r["status"] for r in rows],
                             ["skipped_photo_no_caption"])
            self.assertEqual(db.get_pending_listings(limit=5), [])
        asyncio.run(_run())

    def test_captioned_photo_non_listing_caption_skipped(self):
        async def _run():
            msg = _PhotoMsg(
                830000 + self._seq,
                text="paid off my payment, thanks bro",
                photo_id=1201, chat=self.chat,
            )
            await self._ingest_and_drain(
                msg,
                analysis={"is_listing": False, "blocked": False,
                          "block_reason": "", "platform": None,
                          "intent": "neutral", "content": []},
            )
            listing = db.get_listing_by_source(self.supplier["id"], msg.id)
            self.assertTrue(listing["status"].startswith("skipped"),
                            listing["status"])
            self.assertEqual(db.get_pending_listings(limit=5), [])
            self.assertEqual(self.user_client.files, [])
        asyncio.run(_run())

    def test_captioned_photo_listing_goes_pending(self):
        async def _run():
            msg = _PhotoMsg(
                840000 + self._seq,
                text="WTS Bybit verified account $100",
                photo_id=1301, chat=self.chat,
            )
            await self._ingest_and_drain(msg)
            listing = db.get_listing_by_source(self.supplier["id"], msg.id)
            self.assertEqual(listing["status"], "pending_approval")
            self.assertEqual(self.user_client.files, [], "never auto-published")
        asyncio.run(_run())

    # ---- expired file_reference refresh ------------------------------------
    def test_expired_photo_reference_refreshes_from_source(self):
        async def _run():
            from telethon.errors import FileReferenceExpiredError

            msg = _PhotoMsg(
                790000 + self._seq, text="WTS Bybit verified account $100",
                photo_id=901, chat=self.chat,
            )
            await self._ingest_and_drain(msg)
            listing = db.get_pending_listings(limit=1)[0]
            # Source message now carries a fresh reference for the same photo.
            fresh = _PhotoMsg(msg.id, text=msg.text, photo_id=901, chat=self.chat)
            fresh.photo.file_reference = b"fresh-ref"
            self.user_client.source_msgs[msg.id] = fresh
            self.user_client.fail_first_send_file = FileReferenceExpiredError(None)
            main_id, extras = await photos.send_post_with_photos(
                self.user_client, -1007770001, "post text", [], listing
            )
            self.assertTrue(main_id)
            self.assertEqual(extras, [])
            sent = self.user_client.files[-1]
            self.assertEqual(sent["file"].file_reference, b"fresh-ref")

        asyncio.run(_run())

    # ---- extraction + migration ---------------------------------------------
    def test_extract_photo_ref_kinds(self):
        self.assertIsNotNone(photos.extract_photo_ref(
            _PhotoMsg(1, photo_id=111)))
        image_doc = types.SimpleNamespace(
            id=2, text="", photo=None, grouped_id=None,
            document=types.SimpleNamespace(
                id=222, access_hash=3, file_reference=b"r",
                mime_type="image/png", attributes=[]),
            media=None,
        )
        ref = photos.extract_photo_ref(image_doc)
        self.assertEqual(ref["kind"], "document")
        video_doc = types.SimpleNamespace(
            id=3, text="", photo=None, grouped_id=None,
            document=types.SimpleNamespace(
                id=333, access_hash=3, file_reference=b"r",
                mime_type="video/mp4", attributes=[]),
            media=None,
        )
        self.assertIsNone(photos.extract_photo_ref(video_doc))
        self.assertIsNone(photos.extract_photo_ref(
            _P5FakeMsg(4, text="hi", media=object())))

    def test_migration_v17_adds_photo_columns_to_old_db(self):
        path = os.path.join(tempfile.gettempdir(), f"test_photo_mig_{self._seq}.db")
        if os.path.exists(path):
            os.remove(path)
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE listings (id INTEGER PRIMARY KEY, supplier_id INTEGER, "
            "source_message_id INTEGER NOT NULL, status TEXT NOT NULL, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO listings VALUES (1, NULL, 10, 'pending_review', 'x', 'x')"
        )
        conn.execute("PRAGMA user_version = 16")
        conn.commit()
        conn.close()
        db.init_db(path)
        conn = sqlite3.connect(path)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        rows = conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
        conn.close()
        self.assertTrue(
            {"photo_refs", "grouped_id", "published_photo_message_ids"} <= cols
        )
        self.assertEqual(version, 19)  # v17 photos + v18 retry + v19 identity + forward-account health + sold/edit tracking
        self.assertEqual(rows, 1, "additive migration keeps existing rows")
        self.assertEqual(db.verify_schema(path), [])
        os.remove(path)
