"""Unit tests for the ollama-cloud-usage backend client and FastAPI routes."""

from __future__ import annotations

import importlib.util
import io
import sys
import types
import urllib.request
from email.message import Message
from urllib.response import addinfourl
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


client_mod = _load_module("test_ollama_client", "dashboard/ollama_client.py")
api_mod = _load_module("test_ollama_plugin_api", "dashboard/plugin_api.py")

SAMPLE_BALANCE = {
    "included": {
        "balance_usd": 27.92875,
        "allowance_usd": 60,
        "period": {
            "from": "2026-11-03T05:23:46Z",
            "until": "2026-12-03T05:23:46Z",
        },
    },
    "purchased": {"balance_usd": 10.5},
}

SAMPLE_ME = {"Name": "Example User", "Plan": "pro", "Email": "user@example.com"}

SAMPLE_USAGE = {
    "range": "24h",
    "granularity": "hour",
    "from": "2026-11-22T08:00:00Z",
    "until": "2026-11-23T08:00:00Z",
    "totals": {
        "request_count": 726,
        "usage_usd": 1.0,
        "input_tokens": 1000,
        "cached_input_tokens": 800,
        "output_tokens": 200,
        "groups": [
            {
                "model": "glm-5.3-flash",
                "request_count": 34,
                "usage_usd": 0.25,
                "input_tokens": 200,
                "cached_input_tokens": 100,
                "output_tokens": 50,
            },
            {
                "model": "deepseek-v4.1-flash:1017",
                "request_count": 692,
                "usage_usd": 0.75,
                "input_tokens": 800,
                "cached_input_tokens": 700,
                "output_tokens": 150,
            },
        ],
    },
    "buckets": [
        {
            "from": "2026-11-23T07:00:00Z",
            "until": "2026-11-23T08:00:00Z",
            "request_count": 100,
            "usage_usd": 0.4,
            "input_tokens": 400,
            "cached_input_tokens": 300,
            "output_tokens": 80,
        }
    ],
}


def setup_function():
    client_mod.clear_memory_cache()


def test_normalize_balance():
    out = client_mod.normalize_balance(SAMPLE_BALANCE, SAMPLE_ME)
    assert out["plan"] == "pro"
    assert out["account"] == "Example User"
    assert out["included"]["allowance_usd"] == 60.0
    assert out["included"]["remaining_usd"] == 27.92875
    assert out["included"]["used_usd"] == 32.07125
    assert out["included"]["used_pct"] == 53.45
    assert out["purchased"]["balance_usd"] == 10.5
    assert out["total_available_usd"] == 38.42875


def test_normalize_usage_sorts_models_and_computes_cache_hit():
    out = client_mod.normalize_usage(SAMPLE_USAGE, "24h")
    assert out["totals"]["cache_hit_pct"] == 80.0
    assert out["totals"]["total_tokens"] == 1200
    assert [m["model"] for m in out["models"]] == ["deepseek-v4.1-flash:1017", "glm-5.3-flash"]
    assert out["models"][0]["share_pct"] == 75.0
    assert len(out["buckets"]) == 1
    assert out["buckets"][0]["timestamp"] == "2026-11-23T07:00:00Z"


def _block_hermes_secret_routes(monkeypatch):
    """Prevent tests from reading real Hermes credentials."""
    for name in ("agent", "agent.secret_scope", "hermes_cli", "hermes_cli.config"):
        monkeypatch.setitem(sys.modules, name, None)


def test_fetch_overview_uses_cache_and_never_leaks_key(tmp_path, monkeypatch):
    _block_hermes_secret_routes(monkeypatch)
    scope = types.ModuleType("agent.secret_scope")
    scope.get_secret = lambda name: "test-only-fake-key" if name == "OLLAMA_API_KEY" else None
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.secret_scope", scope)
    calls = []

    def fake_http(method: str, path: str, api_key: str):
        assert api_key == "test-only-fake-key"
        calls.append((method, path))
        if path == "/api/balance":
            return SAMPLE_BALANCE
        if path == "/api/me":
            return SAMPLE_ME
        if path.startswith("/api/usage"):
            return SAMPLE_USAGE
        raise AssertionError(path)

    first = client_mod.fetch_overview(range_name="24h", hermes_home=tmp_path, http_json=fake_http)
    assert first["configured"] is True
    assert first["cached"] is False
    assert first["usage_cached"] is False
    assert "test-only-fake-key" not in str(first)
    assert len(calls) == 3

    second = client_mod.fetch_overview(range_name="24h", hermes_home=tmp_path, http_json=fake_http)
    assert second["cached"] is True
    assert second["usage_cached"] is True
    assert len(calls) == 3  # served from cache


def test_fetch_overview_pins_one_credential_snapshot(tmp_path, monkeypatch):
    _block_hermes_secret_routes(monkeypatch)
    scope = types.ModuleType("agent.secret_scope")
    resolved_keys = iter(("profile-a-key", "profile-b-key"))
    resolutions = []

    def changing_secret(name):
        resolutions.append(name)
        return next(resolved_keys) if name == "OLLAMA_API_KEY" else None

    scope.get_secret = changing_secret
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.secret_scope", scope)
    calls = []

    def fake_http(method: str, path: str, api_key: str):
        calls.append((method, path, api_key))
        assert api_key == "profile-a-key"
        if path == "/api/balance":
            return SAMPLE_BALANCE
        if path == "/api/me":
            return SAMPLE_ME
        if path.startswith("/api/usage"):
            return SAMPLE_USAGE
        raise AssertionError(path)

    out = client_mod.fetch_overview(range_name="24h", hermes_home=tmp_path, http_json=fake_http)

    assert out["configured"] is True
    assert resolutions == ["OLLAMA_API_KEY"]
    assert [api_key for _, _, api_key in calls] == ["profile-a-key"] * 3


def test_unconfigured_key_returns_clean_payload(tmp_path, monkeypatch):
    _block_hermes_secret_routes(monkeypatch)
    monkeypatch.setenv("OLLAMA_API_KEY", "ambient-test-key")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    def unexpected_http(*args):
        pytest.fail("Missing scoped credentials should not trigger an HTTP request")

    out = client_mod.fetch_summary(hermes_home=tmp_path, http_json=unexpected_http)
    assert out["configured"] is False
    assert out["error"]["code"] == "not_configured"


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/api/balance", 301),
        ("GET", "/api/balance", 302),
        ("GET", "/api/usage?range=24h&group_by=model", 307),
        ("POST", "/api/me", 303),
        ("POST", "/api/me", 308),
    ],
)
def test_authenticated_requests_do_not_follow_redirects(monkeypatch, method, path, status):
    requests = []

    def mock_https_open(self, request):
        requests.append(request)
        assert len(requests) == 1, "The client followed a redirect"
        headers = Message()
        headers["Location"] = "https://redirect.invalid/"
        response = addinfourl(io.BytesIO(b""), headers, request.full_url, status)
        response.msg = "Redirect"
        return response

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", mock_https_open)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    with pytest.raises(client_mod.OllamaCloudError) as error:
        client_mod.default_http_json(method, path, "test-only-fake-key")
    assert error.value.code == "upstream_error"
    assert error.value.status_code == 502
    assert str(error.value) == f"Ollama Cloud returned an unexpected redirect ({status})."
    assert len(requests) == 1
    assert requests[0].full_url == f"https://ollama.com{path}"
    assert requests[0].get_method() == method


def test_authenticated_request_reads_success_response(monkeypatch):
    def mock_https_open(self, request):
        assert request.full_url == "https://ollama.com/api/balance"
        assert request.get_header("Authorization") == "Bearer test-only-fake-key"
        response = addinfourl(io.BytesIO(b'{"ok": true}'), Message(), request.full_url, 200)
        response.msg = "OK"
        return response

    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", mock_https_open)
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    assert client_mod.default_http_json("GET", "/api/balance", "test-only-fake-key") == {"ok": True}


def test_fastapi_routes():
    app = FastAPI()
    app.include_router(api_mod.router, prefix="/api/plugins/ollama-cloud-usage")
    tc = TestClient(app)

    fake_overview = {
        "configured": True,
        "key_source": "hermes secret scope",
        "cached": False,
        "fetched_at": "2026-11-23T08:00:00+00:00",
        "balance": client_mod.normalize_balance(SAMPLE_BALANCE, SAMPLE_ME),
        "usage": client_mod.normalize_usage(SAMPLE_USAGE, "24h"),
    }
    with patch.object(api_mod, "_client") as mock_get_client:
        mock_client = mock_get_client.return_value
        mock_client.OllamaCloudError = client_mod.OllamaCloudError
        mock_client.fetch_summary.return_value = {k: v for k, v in fake_overview.items() if k != "usage"}
        mock_client.fetch_overview.return_value = fake_overview

        r1 = tc.get("/api/plugins/ollama-cloud-usage/summary")
        assert r1.status_code == 200
        assert r1.json()["balance"]["plan"] == "pro"

        r2 = tc.get("/api/plugins/ollama-cloud-usage/overview?range=24h")
        assert r2.status_code == 200
        assert r2.json()["usage"]["totals"]["request_count"] == 726

        r3 = tc.get("/api/plugins/ollama-cloud-usage/overview?range=999d")
        assert r3.status_code == 422
