"""Ecosystem quick wins: structured AI output, Settings, healthcheck ping."""

import asyncio
import os
import types
import unittest
from unittest import mock

import httpx

import services.ai_rephraser as ai_rephraser
from core import config
from services import healthcheck


class TestEcosystemQuickWins(unittest.TestCase):
    def test_structured_response_format_is_strict_schema(self):
        fmt = ai_rephraser._structured_response_format()
        self.assertEqual(fmt["type"], "json_schema")
        self.assertTrue(fmt["json_schema"]["strict"])
        schema = fmt["json_schema"]["schema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(
            set(schema["required"]), set(schema["properties"].keys())
        )
        self.assertIn("is_listing", schema["properties"])

    def test_groq_completion_sends_json_schema(self):
        captured = {}

        class _FakeCompletions:
            async def create(self, **kwargs):
                captured.update(kwargs)
                return types.SimpleNamespace(
                    choices=[
                        types.SimpleNamespace(
                            message=types.SimpleNamespace(content="{}")
                        )
                    ]
                )

        fake_client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=_FakeCompletions())
        )
        with mock.patch.object(ai_rephraser, "_client", fake_client), mock.patch.object(
            ai_rephraser, "_model_resolution_failed", False
        ):
            asyncio.run(ai_rephraser._create_completion("hi", json_mode=True))
        self.assertEqual(captured["response_format"]["type"], "json_schema")
        self.assertTrue(captured["response_format"]["json_schema"]["strict"])

    def test_settings_typed_secrets_and_bad_value_reported(self):
        env = {
            "API_ID": "123",
            "API_HASH": "x" * 20,
            "ADMIN_USER_ID": "42",
            "BOT_TOKEN": "secret-token-value",
            "GROQ_TIMEOUT": "not-a-number",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            settings = config.load_settings(reload=True)
            self.assertEqual(settings.api_id, 123)
            self.assertNotIn("secret-token-value", repr(settings))
            errors = config.validate_startup_config()
        self.assertTrue(any("GROQ_TIMEOUT" in e for e in errors), errors)
        config.load_settings(reload=True)

    def test_healthcheck_ping_disabled_and_fake_transport(self):
        self.assertFalse(asyncio.run(healthcheck.ping_once(url="")))
        seen = []

        def handler(request):
            seen.append(str(request.url))
            return httpx.Response(200, text="OK")

        ok = asyncio.run(
            healthcheck.ping_once(
                url="https://hc.example/ping/abc",
                transport=httpx.MockTransport(handler),
            )
        )
        self.assertTrue(ok)
        self.assertEqual(seen, ["https://hc.example/ping/abc"])

        def failing(request):
            raise httpx.ConnectError("down", request=request)

        self.assertFalse(
            asyncio.run(
                healthcheck.ping_once(
                    url="https://hc.example/ping/abc",
                    transport=httpx.MockTransport(failing),
                )
            )
        )
