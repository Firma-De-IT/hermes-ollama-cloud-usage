"""Accounts in rotation: every key in Hermes's ollama-cloud credential pool."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("test_pool_client", ROOT / "dashboard/ollama_client.py")
client_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client_mod)


class FakeEntry:
    def __init__(self, id, label, priority, key, last_status=None, last_error_reset_at=None):
        self.id, self.label, self.priority = id, label, priority
        self.runtime_api_key = key
        self.last_status, self.last_error_reset_at = last_status, last_error_reset_at


class FakePool:
    def __init__(self, entries, current):
        self._entries, self._current = entries, current

    def entries(self):
        return list(self._entries)

    def peek(self):
        return next(e for e in self._entries if e.id == self._current)


def _legacy(session, weekly):
    return {"included": {"session": {"remaining_percent": session, "resets_at": "2026-12-19T00:00:00Z"},
                         "weekly": {"remaining_percent": weekly, "resets_at": "2026-12-22T00:00:00Z"}}}


BALANCES = {"k1": _legacy(5, 60), "k2": _legacy(90, 80), "k3": _legacy(100, 100)}


def _usage(n):
    return {"range": "24h", "granularity": "hour",
            "totals": {"request_count": n, "groups": [{"model": "gpt-oss:120b", "request_count": n}]},
            "buckets": [{"from": "2026-12-18T10:00:00Z", "request_count": n}]}


def fake_http(method, path, api_key):
    if api_key == "k4":
        raise client_mod.OllamaCloudError("unauthorized", "401", status_code=401)
    if path == "/api/balance":
        return BALANCES[api_key]
    if path == "/api/me":
        return {"Plan": "pro"}
    if path.startswith("/api/usage"):
        return _usage({"k1": 3, "k2": 5, "k3": 7}[api_key])
    raise AssertionError(path)


@pytest.fixture
def pool(monkeypatch):
    client_mod.clear_memory_cache()
    entries = [
        FakeEntry("aaa", "OLLAMA_API_KEY", 0, "k1"),
        FakeEntry("bbb", "cheie-2", 1, "k2"),
        FakeEntry("ccc", "cheie-3", 2, "k3", last_status="exhausted", last_error_reset_at=time.time() + 600),
        FakeEntry("ddd", "cheie-4", 3, "k4"),
    ]
    cp = types.ModuleType("agent.credential_pool")
    cp.load_pool = lambda provider: FakePool(entries, "bbb") if provider == "ollama-cloud" else FakePool([], None)
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.credential_pool", cp)
    return entries


def test_summary_lists_every_pooled_account_and_follows_the_active_one(pool, tmp_path):
    out = client_mod.fetch_summary(hermes_home=tmp_path, http_json=fake_http)
    assert out["configured"] is True
    assert out["account_id"] == "bbb"  # the key Hermes uses now, not OLLAMA_API_KEY
    assert out["balance"]["included"]["remaining_pct"] == 80.0
    accs = {a["id"]: a for a in out["accounts"]}
    assert [a["label"] for a in out["accounts"]] == ["OLLAMA_API_KEY", "cheie-2", "cheie-3", "cheie-4"]
    assert accs["bbb"]["active"] and not accs["aaa"]["active"]
    assert accs["aaa"]["balance"]["included"]["limit_name"] == "session"
    assert accs["ccc"]["pool_status"] == "exhausted" and accs["ccc"]["pool_status_until"]
    assert accs["ddd"]["error"]["code"] == "unauthorized"
    assert out["accounts_usable"] == 2
    for secret in ("k1", "k2", "k3", "k4"):
        assert f"'{secret}'" not in repr(out)
    assert all("_key" not in a for a in out["accounts"])


def test_summary_for_a_chosen_account(pool, tmp_path):
    out = client_mod.fetch_summary(account="aaa", hermes_home=tmp_path, http_json=fake_http)
    assert out["account_id"] == "aaa"
    assert out["balance"]["included"]["remaining_pct"] == 5.0


def _state_db(home):
    conn = sqlite3.connect(home / "state.db")
    conn.execute("""CREATE TABLE session_model_usage (model TEXT, billing_provider TEXT, billing_base_url TEXT,
        api_call_count INT, input_tokens INT, output_tokens INT, cache_read_tokens INT, cache_write_tokens INT,
        last_seen REAL)""")
    now = time.time()
    conn.executemany("INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?)", [
        ("gpt-oss:120b", "ollama-cloud", "https://ollama.com/v1", 4, 1_000_000, 500_000, 3_000_000, 0, now),
        ("mystery", "ollama-cloud", "https://ollama.com/v1", 1, 10, 5, 0, 0, now),
        ("gpt-oss:120b", "openrouter", "https://openrouter.ai", 9, 9_000_000, 9, 0, 0, now),
        ("gpt-oss:120b", "ollama-cloud", "https://ollama.com/v1", 9, 9_000_000, 9, 0, 0, now - 40 * 86400),
    ])
    conn.commit()
    conn.close()
    (home / "models_dev_cache.json").write_text(json.dumps({"ollama-cloud": {"models": {
        "gpt-oss:120b": {"cost": {"input": 0.15, "output": 0.6, "cache_read": 0.014}}}}}))


def test_legacy_plan_gets_spend_and_tokens_from_hermes(pool, tmp_path):
    _state_db(tmp_path)
    usage = client_mod.fetch_overview(range_name="24h", account="all", hermes_home=tmp_path, http_json=fake_http)["usage"]
    totals = usage["totals"]
    assert totals["request_count"] == 15  # still Ollama's
    assert (totals["input_tokens"], totals["cached_input_tokens"], totals["output_tokens"]) == (4_000_010, 3_000_000, 500_005)
    assert totals["usage_usd"] == pytest.approx(0.15 + 3 * 0.014 + 0.5 * 0.6)
    top = usage["models"][0]
    assert top["model"] == "gpt-oss:120b" and top["cache_hit_pct"] == 75.0
    assert usage["buckets"][-1]["usage_usd"] == pytest.approx(totals["usage_usd"])
    assert usage["metering"] == {"source": "hermes", "hermes_requests": 5, "unpriced": ["mystery"]}


def test_unknown_metering_is_none_not_zero(pool, tmp_path):
    _state_db(tmp_path)
    one = client_mod.fetch_overview(range_name="24h", account="aaa", hermes_home=tmp_path, http_json=fake_http)["usage"]
    assert one["metering"]["source"] == "none"
    assert one["totals"]["usage_usd"] is None and one["totals"]["request_count"] == 3


def test_overview_all_accounts_adds_usage(pool, tmp_path):
    out = client_mod.fetch_overview(range_name="24h", account="all", hermes_home=tmp_path, http_json=fake_http)
    assert out["usage_account"] == "all"
    assert out["usage"]["totals"]["request_count"] == 3 + 5 + 7
    assert out["usage"]["models"][0]["request_count"] == 15
    assert out["usage"]["buckets"][0]["request_count"] == 15


def test_overview_single_account_usage(pool, tmp_path):
    out = client_mod.fetch_overview(range_name="24h", hermes_home=tmp_path, http_json=fake_http)
    assert out["usage_account"] == "bbb"
    assert out["usage"]["totals"]["request_count"] == 5


def test_expired_pause_counts_as_ready(pool, tmp_path):
    pool[2].last_error_reset_at = time.time() - 5
    out = client_mod.fetch_summary(hermes_home=tmp_path, http_json=fake_http)
    assert {a["id"]: a for a in out["accounts"]}["ccc"]["pool_status"] == "ok"
