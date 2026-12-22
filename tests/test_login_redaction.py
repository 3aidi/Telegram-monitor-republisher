"""Tests: TestLoginSecretRedaction (split from test_system.py, asserts unchanged)."""

from tests._common import *  # noqa: F401,F403
from tests._common import _P5FakeBot, _P5FakeEvent, _P5FakeFwdFrom, _P5FakeMsg, _P5FakeUserClient, _utf16_to_char  # noqa: F401


class TestLoginSecretRedaction(unittest.TestCase):
    """The add-forwarder wizard deletes the admin's own message when it carries a
    login code or a 2FA password, so the secret does not stay in the chat history."""

    ADMIN = 777003

    def setUp(self):
        import admin_bot

        self.admin_mod = admin_bot
        self._old_admin = admin_bot.ADMIN_USER_ID
        self._old_wizard = dict(admin_bot._wizard_state)
        admin_bot.ADMIN_USER_ID = self.ADMIN
        admin_bot._wizard_state.clear()

    def tearDown(self):
        import admin_bot

        admin_bot.ADMIN_USER_ID = self._old_admin
        admin_bot._wizard_state.clear()
        admin_bot._wizard_state.update(self._old_wizard)

    def _wizard_handler(self):
        class FakeBot:
            def __init__(self):
                self.handlers = []

            def on(self, filt):
                def deco(fn):
                    self.handlers.append((filt, fn))
                    return fn

                return deco

            def add_event_handler(self, fn, event_type=None):
                self.handlers.append((event_type, fn))

            def is_connected(self):
                return True

        bot = FakeBot()
        self.admin_mod.setup_admin_handlers(bot)
        return next(fn for _, fn in bot.handlers
                    if getattr(fn, "__name__", "") == "handle_wizard_input")

    def _event(self, text, deleted):
        admin_id = self.ADMIN

        class _Msg:
            async def edit(self, *a, **k):
                return self

            async def delete(self):
                return None

        class _Event:
            def __init__(self):
                self.text = text
                self.raw_text = text
                self.sender_id = admin_id
                self.chat_id = admin_id
                self.message = _types.SimpleNamespace(fwd_from=None)

            async def delete(self):
                deleted.append(text)

            async def reply(self, *a, **k):
                return _Msg()

            async def respond(self, *a, **k):
                return _Msg()

            async def edit(self, *a, **k):
                return _Msg()

        return _Event()

    def test_login_code_message_is_deleted(self):
        import services.forwarders_manager as fwd_mgr

        async def fake_code(admin_id, code):
            return (False, "Invalid code", None)

        old = fwd_mgr.submit_login_code
        fwd_mgr.submit_login_code = fake_code
        try:
            deleted = []
            self.admin_mod._wizard_state[self.ADMIN] = {"step": "add_fwd_code"}
            handler = self._wizard_handler()
            asyncio.run(handler(self._event("1 2 3 4 5", deleted)))
            self.assertEqual(deleted, ["1 2 3 4 5"])
        finally:
            fwd_mgr.submit_login_code = old

    def test_2fa_password_message_is_deleted(self):
        import services.forwarders_manager as fwd_mgr

        async def fake_2fa(admin_id, password):
            return (False, "Invalid password", None)

        old = fwd_mgr.submit_login_2fa
        fwd_mgr.submit_login_2fa = fake_2fa
        try:
            deleted = []
            self.admin_mod._wizard_state[self.ADMIN] = {"step": "add_fwd_password"}
            handler = self._wizard_handler()
            asyncio.run(handler(self._event("hunter2", deleted)))
            self.assertEqual(deleted, ["hunter2"])
        finally:
            fwd_mgr.submit_login_2fa = old
