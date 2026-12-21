"""Regression tests for issues found by the weekly health cron job."""

from __future__ import annotations

import importlib.util
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_client():
    spec = importlib.util.spec_from_file_location(
        "ollama_cloud_usage_regression_client", ROOT / "dashboard" / "ollama_client.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UsageBucketTests(unittest.TestCase):
    def test_current_api_from_field_becomes_bucket_timestamp(self):
        client = _load_client()
        result = client.normalize_usage(
            {
                "totals": {},
                "buckets": [
                    {
                        "from": "2026-12-02T07:00:00Z",
                        "until": "2026-12-02T08:00:00Z",
                        "request_count": 1,
                        "usage_usd": 0.01,
                    }
                ],
            },
            "24h",
        )
        self.assertEqual(result["buckets"][0]["timestamp"], "2026-12-02T07:00:00Z")


class LegacyBalanceTests(unittest.TestCase):
    def test_legacy_session_and_weekly_limits_are_normalized(self):
        client = _load_client()
        result = client.normalize_balance(
            {
                "included": {
                    "session": {"remaining_percent": 75, "resets_at": "2026-12-03T07:00:00Z"},
                    "weekly": {"remaining_percent": 40, "resets_at": "2026-12-08T00:00:00Z"},
                },
                "purchased": {"balance_usd": 25},
            }
        )
        included = result["included"]
        self.assertEqual(included["kind"], "legacy")
        self.assertIsNone(included["allowance_usd"])
        self.assertIsNone(included["remaining_usd"])
        self.assertEqual(included["remaining_pct"], 40.0)
        self.assertEqual(included["used_pct"], 60.0)
        self.assertEqual(included["period_until"], "2026-12-08T00:00:00Z")
        self.assertEqual(included["legacy"]["session"]["remaining_percent"], 75.0)
        self.assertEqual(included["legacy"]["weekly"]["remaining_percent"], 40.0)
        self.assertEqual(result["total_available_usd"], 25.0)
        self.assertEqual(included["limit_name"], "weekly")

    def test_legacy_session_drives_numbers_when_it_has_less_left(self):
        client = _load_client()
        result = client.normalize_balance(
            {
                "included": {
                    "session": {"remaining_percent": 12, "resets_at": "2026-12-03T07:00:00Z"},
                    "weekly": {"remaining_percent": 70, "resets_at": "2026-12-08T00:00:00Z"},
                }
            }
        )
        included = result["included"]
        self.assertEqual(included["limit_name"], "session")
        self.assertEqual(included["remaining_pct"], 12.0)
        self.assertEqual(included["used_pct"], 88.0)
        self.assertEqual(included["period_until"], "2026-12-03T07:00:00Z")


class DesktopSdkContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")

    def test_status_dot_uses_only_supported_tones(self):
        match = re.search(
            r"function toneForUsedPct\(pct\) \{(?P<body>.*?)\n\}", self.source, re.DOTALL
        )
        self.assertIsNotNone(match)
        returned = re.findall(r"return '([^']+)'", match.group("body"))
        returned.extend(re.findall(r"\btone = '([^']+)'", self.source))
        self.assertTrue(set(returned) <= {"good", "muted", "warn", "bad"}, returned)

    def test_badges_use_supported_variant(self):
        variants = re.findall(r"jsx\(Badge, \{ variant: '([^']+)'", self.source)
        self.assertTrue(variants, "Expected at least one Badge")
        self.assertTrue(
            set(variants) <= {"default", "muted", "success", "warn", "destructive", "outline", "solid"},
            variants,
        )

    def test_error_state_has_description_and_retry_child(self):
        match = re.search(r"\? jsx\(ErrorState, \{(?P<body>.*?)\n\s*\}\)", self.source, re.DOTALL)
        self.assertIsNotNone(match)
        body = match.group("body")
        self.assertIn("description: errorMessage(query.error)", body)
        self.assertIn("children: jsx(Button", body)
        self.assertNotIn("message: errorMessage(query.error)", body)
        self.assertNotIn("onRetry:", body)

    def test_legacy_balance_ui_uses_percentages_not_zero_dollars(self):
        self.assertIn("inc?.kind === 'legacy'", self.source)
        self.assertIn("Math.round(Number(inc.remaining_pct || 0))}% left", self.source)
        self.assertIn("${inc?.limit_name || 'weekly'} remaining", self.source)
        self.assertIn("legacyLimitsText(inc)} remaining", self.source)


if __name__ == "__main__":
    unittest.main()
