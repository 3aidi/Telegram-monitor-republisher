"""Tests: TestCustomEmojiHeaders (split from test_system.py, asserts unchanged)."""

from tests._common import *  # noqa: F401,F403


class TestCustomEmojiHeaders(unittest.TestCase):
    """The admin-managed custom-emoji header pool: persistence, the per-listing
    random-but-sticky pick, the add-header capture flow, and /headers rendering."""

    ADMIN = 777001

    def setUp(self):
        import admin_bot

        self.admin_mod = admin_bot
        self._seq = next(_P5_SEQ)
        self._listing_n = 0
        self._db_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), f"test_hdr_{self._seq}.db"
        )
        db.init_db(self._db_path)
        self._old_default = db.DEFAULT_DB_PATH
        self._old_admin_id = admin_bot.ADMIN_USER_ID
        self._old_wizard = dict(admin_bot._wizard_state)
        db.DEFAULT_DB_PATH = self._db_path
        admin_bot.ADMIN_USER_ID = self.ADMIN
        admin_bot._wizard_state.clear()

    def tearDown(self):
        import admin_bot
        db.DEFAULT_DB_PATH = self._old_default
        admin_bot.ADMIN_USER_ID = self._old_admin_id
        admin_bot._wizard_state.clear()
        admin_bot._wizard_state.update(self._old_wizard)
        for suffix in ("", "-wal", "-shm"):
            p = self._db_path + suffix
            if os.path.exists(p):
                os.remove(p)

    def _new_listing(self):
        # The fingerprint must be unique per listing: it is what db dedupes on,
        # so reusing it would silently collapse every extra listing into the
        # first one and make a "random pick per listing" test meaningless.
        tag = f"h{self._seq}-{self._listing_n}"
        self._listing_n += 1
        return db.insert_listing(
            self._new_supplier_id(tag),
            9000 + self._seq * 1000 + self._listing_n,
            game_name="Bybit",
            rank_tier=None,
            status="pending_approval",
            raw_text="WTS Bybit full $100",
            clean_text="Bybit full",
            fingerprint=db.make_listing_fingerprint(tag, price=100.0),
        )

    def _new_supplier_id(self, name):
        return db.add_supplier(f"@hdr_{name}_{self._seq}", channel_id=-1009900000 + self._seq)

    # ---- storage ---------------------------------------------------------
    def test_add_list_get_delete_header_roundtrip(self):
        emoji = [{"alt": "W", "doc_id": 11}, {"alt": "T", "doc_id": 12},
                 {"alt": "B", "doc_id": 13}]
        hid = db.add_header(emoji)
        self.assertIsInstance(hid, int)
        self.assertEqual(len(db.list_headers()), 1)

        got = db.get_header(hid)
        self.assertEqual([p["doc_id"] for p in got["emoji"]], [11, 12, 13])
        self.assertEqual([p["alt"] for p in got["emoji"]], ["W", "T", "B"])

        db.delete_header(hid)
        self.assertIsNone(db.get_header(hid))
        self.assertEqual(db.list_headers(), [])

    def test_headers_listed_in_sequential_id_order(self):
        ids = [db.add_header([{"alt": a, "doc_id": d} for a, d in _wtb_header(base=2000 + n * 10)])
               for n in range(3)]
        listed = [h["id"] for h in db.list_headers()]
        self.assertEqual(listed, sorted(ids))

    def test_resolve_returns_none_when_pool_empty(self):
        lid = self._new_listing()
        self.assertIsNone(db.resolve_header_for_listing(lid))

    # ---- the sticky pick -------------------------------------------------
    def test_resolve_is_sticky_for_the_same_listing(self):
        for d in (31, 32, 33):
            db.add_header([{"alt": a, "doc_id": d * 10 + i} for i, a in
                           enumerate("WTB")])
        lid = self._new_listing()
        first = db.resolve_header_for_listing(lid)
        self.assertIsNotNone(first)
        for _ in range(25):
            self.assertEqual(db.resolve_header_for_listing(lid), first,
                             "a listing must keep the header it was given")
        self.assertEqual(db.get_listing_by_id(lid)["header_id"], first)

    def test_resolve_covers_the_whole_pool_over_many_listings(self):
        ids = {db.add_header([{"alt": a, "doc_id": 400 + n * 10 + i} for i, a in
                              enumerate("WTB")]) for n in range(4)}
        picked = {db.resolve_header_for_listing(self._new_listing())
                  for _ in range(60)}
        self.assertEqual(picked, ids, "every header in the pool should be reachable")

    def test_resolve_repicks_when_the_pinned_header_was_deleted(self):
        keep = db.add_header([{"alt": a, "doc_id": 501 + i} for i, a in enumerate("WTB")])
        doomed = db.add_header([{"alt": a, "doc_id": 601 + i} for i, a in enumerate("XYZ")])
        lid = self._new_listing()
        with db.db_session() as conn:
            conn.execute("UPDATE listings SET header_id = ? WHERE id = ?", (doomed, lid))
        db.delete_header(doomed)
        self.assertEqual(db.resolve_header_for_listing(lid), keep)

    # ---- admin capture ---------------------------------------------------
    def test_custom_emoji_spans_read_alt_and_doc_id_in_order(self):
        import admin_bot
        msg = _emoji_message("WTB", [("W", 11), ("T", 12), ("B", 13)])
        spans = admin_bot._custom_emoji_spans(msg)
        self.assertEqual(
            [{"alt": s["alt"], "doc_id": s["doc_id"]} for s in spans],
            [{"alt": "W", "doc_id": 11}, {"alt": "T", "doc_id": 12},
             {"alt": "B", "doc_id": 13}],
        )

    def test_custom_emoji_spans_ignore_plain_text_and_entities(self):
        import admin_bot
        from telethon.tl.types import MessageEntityBold
        msg = _types.SimpleNamespace(
            text="W bold T B",
            entities=[MessageEntityBold(offset=2, length=4)],
        )
        self.assertEqual(admin_bot._custom_emoji_spans(msg), [])

    def test_non_emoji_residue_flags_stray_text(self):
        import admin_bot
        msg = _emoji_message("WTB $99 dm me", [("W", 1), ("T", 2), ("B", 3)])
        spans = admin_bot._custom_emoji_spans(msg)
        self.assertEqual(admin_bot._non_emoji_residue(msg, spans), "$99 dm me")

    def test_non_emoji_residue_allows_spaces_and_newlines(self):
        import admin_bot
        for text in ("WTB", "W T B", "W\nT\nB", "  W T B  "):
            msg = _emoji_message(text, [("W", 1), ("T", 2), ("B", 3)])
            spans = admin_bot._custom_emoji_spans(msg)
            self.assertEqual(admin_bot._non_emoji_residue(msg, spans), "", text)

    def test_non_emoji_residue_handles_multibyte_alt(self):
        import admin_bot
        flag = "\U0001F1EB\U0001F1E7"
        msg = _emoji_message(flag + "TB", [(flag, 1), ("T", 2), ("B", 3)])
        spans = admin_bot._custom_emoji_spans(msg)
        self.assertEqual(len(spans), 3)
        self.assertEqual(spans[0]["alt"], flag)
        self.assertEqual(admin_bot._non_emoji_residue(msg, spans), "")

    def test_headers_command_is_the_only_way_in(self):
        """There is no /addheader and no home button: /headers plus its ➕ row is
        the whole surface. The 🅰 Headers text route survives only so an old
        keyboard cached on a client still lands somewhere useful."""
        import admin_bot
        self.assertEqual(admin_bot.HEADERS_BTN[0], "\U0001F170")
        self.assertTrue(_re.search(admin_bot.HEADERS_ROUTE_RE, "/headers"))
        self.assertTrue(_re.search(admin_bot.HEADERS_ROUTE_RE, admin_bot.HEADERS_BTN))
        self.assertNotIn("/addheader", admin_bot._help_text())

    # ---- rendering -------------------------------------------------------
    def test_headers_menu_text_lists_saved_headers(self):
        import admin_bot
        db.add_header([{"alt": a, "doc_id": 700 + i} for i, a in enumerate("WTB")])
        text, entities = admin_bot._headers_menu_payload(db.list_headers())
        self.assertIn("1 header saved", text)
        self.assertEqual(len(entities), 3)
        buttons = admin_bot._headers_buttons(db.list_headers())
        datas = [b.data.decode() for row in buttons for b in row]
        # Fixed set like Forwarders: no per-header #n buttons on the list,
        # deletion goes through the headerremove picker.
        self.assertEqual(datas, ["headertoggle", "headeradd", "headerremove", "menu:settings", "menu:home"])
        _, _, picker = admin_bot._headers_delete_picker_payload(db.list_headers())
        picker_datas = [b.data.decode() for row in picker for b in row]
        self.assertIn("delheader:1", picker_datas)
        self.assertIn("menu:headers", picker_datas)

    def test_headers_menu_text_handles_empty_pool(self):
        import admin_bot
        text, entities = admin_bot._headers_menu_payload([])
        self.assertEqual(entities, [])
        self.assertIn("No headers saved", text)
        self.assertIn("no header line", text)
        # With nothing saved there is still a way in (the add button) and a way
        # back, so the submenu is never a dead end.
        datas = [b.data.decode() for row in admin_bot._headers_buttons([]) for b in row]
        self.assertIn("headeradd", datas)

    def test_header_buttons_are_not_on_the_home_screens(self):
        """Headers live under Settings: Home carries Settings, not Headers
        directly, and the reply keyboard column is Pending / Published / Home."""
        import admin_bot
        reply_labels = [b.button.text for row in admin_bot._home_keyboard() for b in row]
        inline_datas = [b.data.decode() for row in admin_bot._home_inline_keyboard()
                        for b in row]
        self.assertNotIn(admin_bot.HEADERS_BTN, reply_labels)
        self.assertNotIn("home:headers", inline_datas)
        self.assertTrue(reply_labels[0].startswith("🟡 Pending"))
        self.assertEqual(reply_labels[1], "🟢 Published")
        self.assertEqual(reply_labels[2], "🏠 Home")
        for data in ("home:pending", "home:published", "menu:sources",
                      "menu:destinations", "home:skipped", "menu:status",
                      "home:toggle", "home:sleep", "forwarders:view",
                      "menu:settings"):
            self.assertIn(data, inline_datas)
        # The command itself still works and is still registered in the bot menu.
        self.assertTrue(_re.search(admin_bot.HEADERS_ROUTE_RE, "/headers"))

    def test_headeradd_row_still_offered_inside_the_list(self):
        """Removing the Home entry must not cost the admin the ability to add a
        header or delete one from the /headers screen."""
        import admin_bot
        hid = db.add_header([{"alt": a, "doc_id": 900 + i} for i, a in enumerate("WTB")])
        datas = [b.data.decode() for row in admin_bot._headers_buttons(db.list_headers())
                 for b in row]
        self.assertIn("headeradd", datas)
        self.assertIn("headerremove", datas)
        _, _, picker = admin_bot._headers_delete_picker_payload(db.list_headers())
        self.assertIn(f"delheader:{hid}",
                      [b.data.decode() for row in picker for b in row])
        self.assertIn("menu:home", datas, "a way back to Home must remain")

    def test_help_text_names_the_one_command(self):
        """With no button to tap, /help has to be the thing that names /headers —
        and must not advertise a command that no longer exists."""
        import admin_bot
        text = admin_bot._help_text()
        self.assertIn("Settings", text)
        self.assertNotIn("/addheader", text)
        self.assertIn("➕", text, "help must say the Add row is how you add one")

    def test_resolved_header_flows_into_a_rendered_post(self):
        """End to end: a saved header is pinned, then rendered into the post
        that actually goes out — same emoji the admin chose."""
        db.add_header([{"alt": a, "doc_id": 800 + i} for i, a in enumerate("WTB")])
        lid = self._new_listing()
        row = db.get_listing_by_id(lid)

        async def _run():
            return await db.header_emoji_for_listing(lid)

        emoji = asyncio.run(_run())
        self.assertEqual([d for _, d in emoji], [800, 801, 802])
        out, entities = parser.build_ai_message(
            content_lines=["Bybit full"], platform=row["platform_name"] or "Bybit",
            contact_username="@buyer", header_emoji=emoji, post_number=1,
        )
        # The body already names the platform, so no platform line is added.
        self.assertTrue(out.startswith("#1\nWTB\n\nBybit full\n"), out)
        self.assertEqual([e.document_id for e in entities][:3], [800, 801, 802])

    # ---- custom-emoji toggle ---------------------------------------------
    def test_custom_emoji_toggle_defaults_on_and_persists(self):
        """Unset = ON (pre-toggle behaviour); flipping writes app_settings."""
        self.assertTrue(db.headers_custom_emoji_enabled())
        self.assertIsNone(db.get_setting("headers_custom_emoji"))
        db.set_headers_custom_emoji_enabled(False)
        self.assertFalse(db.headers_custom_emoji_enabled())
        self.assertEqual(db.get_setting("headers_custom_emoji"), "0")
        # Read back through an explicit path: it is persisted, not in-memory.
        self.assertFalse(db.headers_custom_emoji_enabled(db_path=self._db_path))
        db.set_headers_custom_emoji_enabled(True)
        self.assertTrue(db.headers_custom_emoji_enabled())
        self.assertEqual(db.get_setting("headers_custom_emoji"), "1")

    def test_toggle_on_publishes_custom_emoji_entities(self):
        db.add_header([{"alt": a, "doc_id": 800 + i} for i, a in enumerate("WTB")])
        db.set_headers_custom_emoji_enabled(True)
        lid = self._new_listing()
        emoji = asyncio.run(db.header_emoji_for_listing(lid))
        self.assertEqual([d for _, d in emoji], [800, 801, 802])
        out, entities = parser.build_ai_message(
            content_lines=["Bybit full"], platform="Bybit",
            contact_username="@buyer", header_emoji=emoji, post_number=1,
        )
        self.assertTrue(out.startswith("#1\nWTB\n\nBybit full\n"), out)
        self.assertEqual([e.document_id for e in entities][:3], [800, 801, 802])

    def test_toggle_off_publishes_plain_wtb_no_header_entities(self):
        """OFF: plain "WTB" header line, none of the saved header's entities,
        and nothing pinned — turning back ON reuses the same sticky header."""
        hid = db.add_header(
            [{"alt": a, "doc_id": 800 + i} for i, a in enumerate("WTB")]
        )
        lid = self._new_listing()
        # Pin while ON first, so OFF-then-ON must return the same header.
        self.assertEqual(db.resolve_header_for_listing(lid), hid)
        db.set_headers_custom_emoji_enabled(False)
        header_id, emoji = db.resolve_header_emoji_for_listing(lid)
        self.assertIsNone(header_id)
        self.assertEqual(emoji, [("WTB", 0)])
        self.assertEqual(db.get_listing_by_id(lid)["header_id"], hid)
        out, entities = parser.build_ai_message(
            content_lines=["Bybit full"], platform="Bybit",
            contact_username="@buyer", header_emoji=emoji, post_number=1,
        )
        self.assertTrue(out.startswith("#1\nWTB\n\nBybit full\n"), out)
        doc_ids = [e.document_id for e in entities]
        for saved in (800, 801, 802):
            self.assertNotIn(saved, doc_ids)
        # No entity covers the header line itself ("#1\n" is 3 UTF-16 units).
        self.assertFalse(any(e.offset < 3 + len("WTB") for e in entities))
        db.set_headers_custom_emoji_enabled(True)
        emoji = asyncio.run(db.header_emoji_for_listing(lid))
        self.assertEqual([d for _, d in emoji], [800, 801, 802])

    def test_toggle_off_plain_wtb_even_with_empty_pool(self):
        lid = self._new_listing()
        # ON + empty pool keeps the old behaviour: no header line at all.
        self.assertEqual(asyncio.run(db.header_emoji_for_listing(lid)), [])
        db.set_headers_custom_emoji_enabled(False)
        emoji = asyncio.run(db.header_emoji_for_listing(lid))
        self.assertEqual(emoji, [("WTB", 0)])
        out, entities = parser.build_ai_message(
            content_lines=["Bybit full"], platform="Bybit",
            contact_username="@buyer", header_emoji=emoji, post_number=1,
        )
        self.assertTrue(out.startswith("#1\nWTB\n\nBybit full\n"), out)
        self.assertFalse(any(e.offset < 3 + len("WTB") for e in entities))

    def test_toggle_button_and_screen_reflect_state(self):
        import admin_bot
        db.add_header([{"alt": a, "doc_id": 700 + i} for i, a in enumerate("WTB")])
        # Default ON, read from the persisted setting.
        buttons = admin_bot._headers_buttons(db.list_headers())
        self.assertEqual(buttons[0][0].text, "Custom Emoji: 🟢 ON")
        self.assertEqual(buttons[0][0].data.decode(), "headertoggle")
        self.assertTrue(buttons[0][0].style.bg_success)
        text, entities = admin_bot._headers_menu_payload(db.list_headers())
        self.assertIn("Custom Emoji: 🟢 ON", text)
        self.assertEqual(len(entities), 3)
        # Persisted OFF flips both the button and the screen status line.
        db.set_headers_custom_emoji_enabled(False)
        buttons = admin_bot._headers_buttons(db.list_headers())
        self.assertEqual(buttons[0][0].text, "Custom Emoji: 🔴 OFF")
        self.assertTrue(buttons[0][0].style.bg_danger)
        text, entities = admin_bot._headers_menu_payload(db.list_headers())
        self.assertIn("Custom Emoji: 🔴 OFF", text)
        self.assertIn("plain WTB", text)
        # The pool itself is untouched: still listed with its entities, and
        # the fixed Add/Delete/Back/Home set is preserved.
        self.assertEqual(len(entities), 3)
        datas = [b.data.decode() for row in buttons for b in row]
        self.assertEqual(
            datas,
            ["headertoggle", "headeradd", "headerremove",
             "menu:settings", "menu:home"],
        )

    def test_headertoggle_callback_flips_and_redraws(self):
        import admin_bot
        from tests._common import _P5FakeBot, _dispatch_callback

        db.add_header([{"alt": a, "doc_id": 700 + i} for i, a in enumerate("WTB")])
        bot = _P5FakeBot()
        admin_bot.setup_admin_handlers(bot)

        async def _run():
            self.assertTrue(db.headers_custom_emoji_enabled())
            await _dispatch_callback(bot, "headertoggle", self.ADMIN)
            self.assertFalse(db.headers_custom_emoji_enabled())
            card = bot.edited[-1]
            self.assertIn("Custom Emoji: 🔴 OFF", card["text"])
            labels = [b.text for row in card["buttons"] for b in row]
            self.assertIn("Custom Emoji: 🔴 OFF", labels)
            await _dispatch_callback(bot, "headertoggle", self.ADMIN)
            self.assertTrue(db.headers_custom_emoji_enabled())
            card = bot.edited[-1]
            self.assertIn("Custom Emoji: 🟢 ON", card["text"])
            labels = [b.text for row in card["buttons"] for b in row]
            self.assertIn("Custom Emoji: 🟢 ON", labels)

        asyncio.run(_run())
