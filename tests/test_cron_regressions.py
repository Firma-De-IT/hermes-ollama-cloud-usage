"""Regression tests for issues found by the weekly health cron job."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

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


class MeCachePrivacyTests(unittest.TestCase):
    """The optional /api/me response carries account PII; only the plan may persist."""

    BALANCE = {
        "included": {
            "balance_usd": 30,
            "allowance_usd": 60,
            "period": {"from": "2026-12-03T00:00:00Z", "until": "2027-01-03T00:00:00Z"},
        },
        "purchased": {"balance_usd": 0},
    }
    ME = {"Name": "Example User", "Email": "user@example.com", "Plan": "pro"}

    def setUp(self):
        _load_client().clear_memory_cache()

    def tearDown(self):
        _load_client().clear_memory_cache()

    def _fake_http(self, calls, allow_me=True):
        def fake_http(method: str, path: str, api_key: str):
            calls.append((method, path))
            assert api_key == "test-only-fake-key"
            if path == "/api/balance":
                return self.BALANCE
            if path == "/api/me":
                if not allow_me:
                    raise AssertionError("/api/me should have been served from cache")
                return self.ME
            raise AssertionError(path)

        return fake_http

    def _fake_secret_scope(self):
        agent = types.ModuleType("agent")
        scope = types.ModuleType("agent.secret_scope")
        scope.get_secret = lambda name, default=None: (
            "test-only-fake-key" if name == "OLLAMA_API_KEY" else default
        )
        return patch.dict(
            sys.modules,
            {
                "agent": agent,
                "agent.secret_scope": scope,
                "hermes_cli": None,
                "hermes_cli.config": None,
            },
        )

    def test_me_response_is_sanitized_to_plan_before_caching(self):
        client = _load_client()
        calls = []
        with tempfile.TemporaryDirectory() as tmp, self._fake_secret_scope():
            out = client.fetch_summary(
                hermes_home=Path(tmp), http_json=self._fake_http(calls)
            )
            dumped = json.dumps(out)
            self.assertEqual(out["balance"]["plan"], "pro")
            self.assertNotIn("Example User", dumped)
            self.assertNotIn("user@example.com", dumped)

            cache_files = list((Path(tmp) / "cache" / "ollama-cloud-usage").glob("me_*.json"))
            self.assertEqual(len(cache_files), 1)
            text = cache_files[0].read_text(encoding="utf-8")
            self.assertNotIn("Example User", text)
            self.assertNotIn("user@example.com", text)
            self.assertEqual(json.loads(text)["data"], {"Plan": "pro"})

    def test_existing_me_cache_with_pii_is_scrubbed_on_read(self):
        client = _load_client()
        calls = []
        with tempfile.TemporaryDirectory() as tmp, self._fake_secret_scope():
            cache_dir = Path(tmp) / "cache" / "ollama-cloud-usage"
            cache_dir.mkdir(parents=True)
            fingerprint = client._key_fingerprint("test-only-fake-key")
            cache_file = cache_dir / f"me_{fingerprint}.json"
            cache_file.write_text(
                json.dumps(
                    {
                        "fetched_at": time.time(),
                        "data": self.ME,
                    }
                ),
                encoding="utf-8",
            )

            out = client.fetch_summary(
                hermes_home=Path(tmp), http_json=self._fake_http(calls, allow_me=False)
            )
            self.assertNotIn("user@example.com", json.dumps(out))
            text = cache_file.read_text(encoding="utf-8")
            self.assertNotIn("Example User", text)
            self.assertNotIn("user@example.com", text)
            self.assertEqual(json.loads(text)["data"], {"Plan": "pro"})


class DesktopHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / "desktop" / "plugin.js").read_text(encoding="utf-8")

    def test_sub_cent_spend_is_not_rendered_as_zero(self):
        # Test-only: evaluates the local, trusted plugin source; no external input.
        script = r"""
const fs = require('node:fs');
const source = fs.readFileSync('desktop/plugin.js', 'utf8');
const match = source.match(/function fmtUsd\(value\) \{[\s\S]*?\n\}/);
if (!match) throw new Error('fmtUsd not found');
const fmtUsd = new Function(`${match[0]}; return fmtUsd;`)();
process.stdout.write(JSON.stringify([
  fmtUsd(0),
  fmtUsd(0.00003),
  fmtUsd(0.005),
  fmtUsd(1.234)
]));
"""
        result = subprocess.run(
            ["node", "-e", script], cwd=ROOT, text=True, capture_output=True, check=True
        )
        self.assertEqual(
            json.loads(result.stdout),
            ["$0.00", "< $0.0001", "$0.0050", "$1.23"],
        )

    def test_css_uses_the_defined_border_token(self):
        self.assertEqual(self.source.count("var(--ui-border)"), 0)
        self.assertGreaterEqual(self.source.count("var(--ui-stroke-secondary)"), 4)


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


class ManifestConsistencyTests(unittest.TestCase):
    def test_manifest_version_matches_plugin_yaml(self):
        plugin_text = (ROOT / "plugin.yaml").read_text(encoding="utf-8")
        match = re.search(r"^version:\s*['\"]?([^'\"\s]+)", plugin_text, re.MULTILINE)
        self.assertIsNotNone(match, "plugin.yaml has no version")
        manifest = json.loads(
            (ROOT / "dashboard" / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest.get("version"), match.group(1))


if __name__ == "__main__":
    unittest.main()
