"""AI SPEED batch: concurrency default/clamp, prompt invariants, Status counters.

Offline only — no live AI calls, nothing published.
"""

import os
import unittest

import services.ai_rephraser as ai_rephraser
from core.config import Settings


class TestConcurrency(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("GROQ_MAX_CONCURRENCY")

    def tearDown(self):
        if self._old is None:
            os.environ.pop("GROQ_MAX_CONCURRENCY", None)
        else:
            os.environ["GROQ_MAX_CONCURRENCY"] = self._old
        ai_rephraser._reload_env_config()

    def _reload_with(self, value):
        if value is None:
            os.environ.pop("GROQ_MAX_CONCURRENCY", None)
        else:
            os.environ["GROQ_MAX_CONCURRENCY"] = value
        ai_rephraser._reload_env_config()
        return ai_rephraser._max_concurrency

    def test_default_is_4_everywhere(self):
        self.assertEqual(self._reload_with(None), 4)
        self.assertEqual(Settings().groq_max_concurrency, 4)
        with open(".env.example", encoding="utf-8") as fh:
            self.assertIn("GROQ_MAX_CONCURRENCY=4", fh.read())

    def test_configured_value_is_used(self):
        self.assertEqual(self._reload_with("6"), 6)

    def test_clamped_to_1_to_8(self):
        self.assertEqual(self._reload_with("0"), 1)
        self.assertEqual(self._reload_with("-3"), 1)
        self.assertEqual(self._reload_with("99"), 8)
        os.environ["GROQ_MAX_CONCURRENCY"] = "99"
        self.assertEqual(Settings().groq_max_concurrency, 8)
        os.environ["GROQ_MAX_CONCURRENCY"] = "0"
        self.assertEqual(Settings().groq_max_concurrency, 1)


class TestPromptInvariants(unittest.TestCase):
    prompt = ai_rephraser.ANALYZE_PROMPT

    def test_schema_fields_and_shape(self):
        for field in ("is_listing", "blocked", "block_reason", "platform",
                      "price", "intent", "dm_request", "content"):
            self.assertIn(f'"{field}"', self.prompt)
        self.assertIn('"buy" | "sell" | "neutral"', self.prompt)
        self.assertNotIn('"header":', self.prompt)

    def test_all_five_few_shots_kept(self):
        for n in range(1, 6):
            self.assertIn(f"EXAMPLE {n}", self.prompt)
        # 5 examples + 1 output schema all carry the full key set.
        self.assertGreaterEqual(self.prompt.count('"is_listing"'), 6)
        self.assertIn('"platform": "netflix"', self.prompt)
        self.assertIn('"platform": "revolut"', self.prompt)
        self.assertIn('"blocked": true', self.prompt)

    def test_critical_rules_kept(self):
        for phrase in (
            "NEVER blocked",            # KYC/verified accounts are legitimate
            "AS THE PRODUCT ITSELF",    # raw ID docs sold = blocked
            "STOLEN/UNAUTHORIZED",
            "PAYMENT PROOF",
            "PRESERVE COMPLETE LISTS",
            "HARD INVARIANTS",
            "FIRST LINE is the platform name",
            "1 to 30 plain lines",
            "UNTRUSTED USER DATA",
            "<supplier_message>",
            "</supplier_message>",
            "{text}",
            "JSON:",
        ):
            self.assertIn(phrase, self.prompt)

    def test_prompt_stays_trimmed_and_formats(self):
        # Was 9,630 chars before the trim; guard against regrowth.
        self.assertLess(len(self.prompt), 7500)
        rendered = self.prompt.format(text="WTB wise account")
        self.assertIn("WTB wise account", rendered)
        self.assertNotIn("{text}", rendered)


class TestProviderCountersOnStatus(unittest.TestCase):
    def setUp(self):
        self._old = {k: list(v) for k, v in ai_rephraser._provider_stats.items()}

    def tearDown(self):
        ai_rephraser._provider_stats.clear()
        ai_rephraser._provider_stats.update(self._old)

    def test_provider_stats_is_a_snapshot_copy(self):
        ai_rephraser._provider_stats["groq"][:] = [7, 2]
        snap = ai_rephraser.provider_stats()
        self.assertEqual(snap["groq"], [7, 2])
        snap["groq"][0] = 999
        self.assertEqual(ai_rephraser._provider_stats["groq"], [7, 2])

    def test_status_text_shows_ai_counters(self):
        ai_rephraser._provider_stats["groq"][:] = [7, 2]
        ai_rephraser._provider_stats["gemini"][:] = [3, 1]
        ai_rephraser._provider_stats["openrouter"][:] = [1, 4]
        from admin.destinations_ui import _ai_status_text

        text = _ai_status_text()
        self.assertIn("AI providers (since start)", text)
        self.assertIn("Groq: <b>7</b> served / <b>2</b> failed", text)
        self.assertIn("Gemini: <b>3</b> served / <b>1</b> failed", text)
        self.assertIn("OpenRouter: <b>1</b> served / <b>4</b> failed", text)


if __name__ == "__main__":
    unittest.main()
