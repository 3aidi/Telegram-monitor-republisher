"""Gemini fallback chain: Groq -> Gemini -> OpenRouter (fake transports)."""

import asyncio
import json
import types
import unittest
from unittest import mock

import httpx

import services.ai_rephraser as ai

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


class _GroqFail:
    async def create(self, **kwargs):
        raise RuntimeError("groq down")


class _GroqBadSchema:
    async def create(self, **kwargs):
        return _resp(content='{"nope": 1}', model=ai._model_name)


def _client(completions):
    return types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=completions))


class TestGeminiFallback(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: getattr(ai, k) for k in (
                "_client", "_model_resolution_failed", "_gemini_api_key",
                "_openrouter_api_key", "_gemini_next_attempt_ts",
                "_openrouter_next_attempt_ts", "_semaphore",
                "_ai_cache_ttl_hours")
        }
        ai._model_resolution_failed = False
        ai._gemini_next_attempt_ts = 0.0
        ai._openrouter_next_attempt_ts = 0.0
        ai._semaphore = None
        ai._ai_cache_ttl_hours = 0  # no cache DB in tests

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(ai, k, v)

    def _http(self, handler):
        real = httpx.AsyncClient

        def factory(*a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real(*a, **kw)

        return mock.patch.object(ai.httpx, "AsyncClient", factory)

    def test_groq_fail_gemini_success(self):
        seen = []

        def handler(request):
            seen.append((str(request.url), request.headers.get("user-agent")))
            body = json.loads(request.content)
            assert body["response_format"]["json_schema"]["strict"]
            return httpx.Response(200, json={
                "choices": [{"message": {"content": VALID}}]})

        ai._client = _client(_GroqFail())
        ai._gemini_api_key = "test-key"
        ai._openrouter_api_key = "or-key"
        with self._http(handler):
            result = asyncio.run(ai.analyze_message("selling wise account"))
        self.assertTrue(result["is_listing"])
        self.assertEqual(len(seen), 1)
        self.assertIn("generativelanguage.googleapis.com", seen[0][0])
        self.assertEqual(seen[0][1], ai.AI_USER_AGENT)

    def test_both_fail_openrouter_last(self):
        hosts = []

        def handler(request):
            hosts.append(request.url.host)
            if "googleapis" in request.url.host:
                return httpx.Response(503, text="high demand")
            return httpx.Response(200, json={
                "choices": [{"message": {"content": VALID}}]})

        ai._client = _client(_GroqFail())
        ai._gemini_api_key = "test-key"
        ai._openrouter_api_key = "or-key"
        with self._http(handler):
            result = asyncio.run(ai.analyze_message("selling wise account"))
        self.assertTrue(result["is_listing"])
        self.assertEqual(hosts, ["generativelanguage.googleapis.com",
                                 "openrouter.ai"])

    def test_gemini_unset_skipped(self):
        hosts = []

        def handler(request):
            hosts.append(request.url.host)
            return httpx.Response(200, json={
                "choices": [{"message": {"content": VALID}}]})

        ai._client = _client(_GroqFail())
        ai._gemini_api_key = None
        ai._openrouter_api_key = "or-key"
        with self._http(handler):
            result = asyncio.run(ai.analyze_message("selling wise account"))
        self.assertTrue(result["is_listing"])
        self.assertEqual(hosts, ["openrouter.ai"])

    def test_schema_invalid_groq_falls_back(self):
        def handler(request):
            return httpx.Response(200, json={
                "choices": [{"message": {"content": VALID}}]})

        ai._client = _client(_GroqBadSchema())
        ai._gemini_api_key = "test-key"
        ai._openrouter_api_key = None
        with self._http(handler):
            result = asyncio.run(ai.analyze_message("selling wise account"))
        self.assertTrue(result["is_listing"])
        self.assertEqual(result["platform"], "wise")
