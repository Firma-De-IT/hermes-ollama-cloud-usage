"""Ollama Cloud API client + TTL cache for the ollama-cloud-usage plugin.

Resolves ``OLLAMA_API_KEY`` through Hermes's credential routes only (catalog
rule 11 — never reads ``.env`` / ``auth.json`` itself), then calls Ollama's
official Cloud API endpoints:

- ``GET https://ollama.com/api/balance``
- ``GET https://ollama.com/api/usage?range={24h|7d|30d}&group_by=model``
- ``POST https://ollama.com/api/me`` (for plan tier & account display name)

Never returns or logs the API key. Caches responses in memory and on disk under
``<HERMES_HOME>/cache/ollama-cloud-usage/`` to stay comfortably under Ollama's
10 req/min rate limit. The cache filename uses a SHA-256 prefix of the key as a
namespace only; no credential is written to disk.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

_log = logging.getLogger(__name__)

API_BASE = "https://ollama.com"
VALID_RANGES = ("24h", "7d", "30d")
BALANCE_TTL_SECONDS = 60.0
USAGE_TTL_SECONDS = 60.0
ME_TTL_SECONDS = 900.0
MIN_FORCE_INTERVAL_SECONDS = 8.0
HTTP_TIMEOUT_SECONDS = 15.0
USER_AGENT = "hermes-ollama-cloud-usage/1.0"

_LOCK = threading.Lock()
_MEM_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_LAST_FORCE_AT: dict[str, float] = {}
_RATE_LIMIT_UNTIL: dict[str, float] = {}


class OllamaCloudError(Exception):
    """Structured upstream / config error safe to surface to the UI."""

    def __init__(self, code: str, message: str, status_code: int = 502, retry_after: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after


def resolve_api_key() -> tuple[Optional[str], str]:
    """Resolve ``OLLAMA_API_KEY`` through Hermes's credential routes only.

    Catalog rule 11: a plugin never reads ``.env``, ``auth.json`` or another
    credential store directly. Order:

    1. ``agent.secret_scope.get_secret`` — profile-scoped; what the plugin host
       binds for the profile it is serving (public plugin API).
    2. ``hermes_cli.config.get_env_value`` — Hermes's own env layer, for
       standalone dev/test runs outside the plugin host (public plugin API).

    Returns ``(value, source_label)``; the key is never logged or returned to
    the renderer.
    """
    try:
        from agent.secret_scope import get_secret
    except Exception:  # not running inside Hermes (standalone dev script)
        get_secret = None
    if get_secret is not None:
        try:
            val = get_secret("OLLAMA_API_KEY")
        except Exception:
            val = None  # UnscopedSecretError etc. must never borrow the ambient env
        if val and str(val).strip():
            return str(val).strip(), "hermes secret scope"

    try:
        from hermes_cli.config import get_env_value
    except Exception:
        get_env_value = None
    if get_env_value is not None:
        try:
            val = get_env_value("OLLAMA_API_KEY")
        except Exception:
            val = None
        if val and str(val).strip():
            return str(val).strip(), "hermes config env"

    return None, "missing"


def _hermes_home() -> Path:
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        env_home = os.environ.get("HERMES_HOME")
        return Path(env_home) if env_home else Path.home() / ".hermes"


def _key_fingerprint(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]


def _cache_dir(hermes_home: Optional[Path] = None) -> Path:
    home = hermes_home or _hermes_home()
    return home / "cache" / "ollama-cloud-usage"


def _read_disk_cache(cache_file: Path, ttl: float, now: float) -> Optional[dict[str, Any]]:
    try:
        if not cache_file.is_file():
            return None
        payload = json.loads(cache_file.read_text(encoding="utf-8"))
        fetched_at = float(payload.get("fetched_at", 0))
        if now - fetched_at <= ttl and isinstance(payload.get("data"), dict):
            return payload
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_disk_cache(cache_file: Path, payload: dict[str, Any]) -> None:
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(cache_file)
    except OSError:
        _log.debug("ollama-cloud-usage: could not write disk cache %s", cache_file)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Do not forward authenticated requests to a redirect destination."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def default_http_json(method: str, path: str, api_key: str) -> dict[str, Any]:
    url = f"{API_BASE}{path}"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    req = urllib.request.Request(url, method=method, headers=headers)
    try:
        opener = urllib.request.build_opener(_NoRedirects())
        with opener.open(req, timeout=HTTP_TIMEOUT_SECONDS) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            exc.close()
            raise OllamaCloudError(
                "upstream_error",
                f"Ollama Cloud returned an unexpected redirect ({exc.code}).",
                status_code=502,
            ) from exc
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            pass
        retry_after = None
        if exc.headers:
            ra = exc.headers.get("Retry-After")
            if ra and ra.isdigit():
                retry_after = int(ra)
        if exc.code == 401:
            raise OllamaCloudError(
                "unauthorized",
                "Ollama Cloud rejected OLLAMA_API_KEY (401 Unauthorized). Set a valid key with `hermes plugins config ollama-cloud-usage`.",
                status_code=401,
            ) from exc
        if exc.code == 403:
            raise OllamaCloudError(
                "forbidden",
                "Ollama Cloud returned 403 Forbidden for this API key.",
                status_code=403,
            ) from exc
        if exc.code == 429:
            raise OllamaCloudError(
                "rate_limited",
                f"Ollama Cloud rate limit reached (10 req/min). Retry in {retry_after or 30}s.",
                status_code=429,
                retry_after=retry_after or 30,
            ) from exc
        detail = body.strip() or exc.reason
        raise OllamaCloudError(
            "upstream_error",
            f"Ollama Cloud API error ({exc.code}): {detail}",
            status_code=502,
        ) from exc
    except urllib.error.URLError as exc:
        raise OllamaCloudError(
            "network_error",
            f"Could not reach ollama.com: {exc.reason}",
            status_code=503,
        ) from exc
    except (TimeoutError, OSError, ValueError) as exc:
        raise OllamaCloudError(
            "upstream_error",
            f"Failed reading response from ollama.com: {exc}",
            status_code=502,
        ) from exc


def _cached_fetch(
    *,
    cache_key: str,
    cache_file: Path,
    ttl: float,
    force: bool,
    fetcher: Callable[[], dict[str, Any]],
    transform: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None,
) -> tuple[dict[str, Any], float, bool]:
    """Return ``(data, fetched_at, from_cache)``.

    ``transform`` is applied to every value before it enters the shared or disk
    cache, and to values read back from an older cache file. It exists so the
    optional ``/api/me`` response can be reduced to its plan tier instead of
    persisting the account name and email it carries.
    """

    def shape(data: dict[str, Any]) -> dict[str, Any]:
        if transform is None:
            return data
        try:
            shaped = transform(data)
        except Exception:
            return data
        return shaped if isinstance(shaped, dict) else data

    now = time.time()
    with _LOCK:
        rl_until = _RATE_LIMIT_UNTIL.get(cache_key, 0.0)
        entry = _MEM_CACHE.get(cache_key)
        if not force and entry is not None and now - entry[0] <= ttl:
            return shape(entry[1]), entry[0], True
        if force and entry is not None and now - _LAST_FORCE_AT.get(cache_key, 0.0) < MIN_FORCE_INTERVAL_SECONDS:
            return shape(entry[1]), entry[0], True
        if now < rl_until:
            if entry is not None:
                return shape(entry[1]), entry[0], True
            wait_s = max(1, int(rl_until - now))
            raise OllamaCloudError(
                "rate_limited",
                f"Waiting {wait_s}s after Ollama Cloud rate limit.",
                status_code=429,
                retry_after=wait_s,
            )

    if not force:
        disk = _read_disk_cache(cache_file, ttl, now)
        if disk is not None:
            fetched_at = float(disk["fetched_at"])
            data = disk["data"]
            shaped = shape(data)
            if shaped != data:
                _write_disk_cache(cache_file, {"fetched_at": fetched_at, "data": shaped})
            with _LOCK:
                _MEM_CACHE[cache_key] = (fetched_at, shaped)
            return shaped, fetched_at, True

    try:
        data = shape(fetcher())
    except OllamaCloudError as exc:
        if exc.code == "rate_limited":
            with _LOCK:
                _RATE_LIMIT_UNTIL[cache_key] = time.time() + float(exc.retry_after or 30)
                stale = _MEM_CACHE.get(cache_key)
            if stale is not None:
                return shape(stale[1]), stale[0], True
        raise

    fetched_at = time.time()
    with _LOCK:
        _MEM_CACHE[cache_key] = (fetched_at, data)
        if force:
            _LAST_FORCE_AT[cache_key] = fetched_at
    _write_disk_cache(cache_file, {"fetched_at": fetched_at, "data": data})
    return data, fetched_at, False


def normalize_balance(raw: dict[str, Any], me: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Normalize current credit balances and legacy session/weekly limits."""
    included = raw.get("included") if isinstance(raw.get("included"), dict) else {}
    purchased = raw.get("purchased") if isinstance(raw.get("purchased"), dict) else {}
    purchased_usd = float(purchased.get("balance_usd") or 0.0)

    plan = None
    account_name = None
    if isinstance(me, dict):
        plan = me.get("Plan") or me.get("plan")
        account_name = me.get("Name") or me.get("name") or me.get("Email") or me.get("email")

    def legacy_limit(value: Any) -> Optional[dict[str, Any]]:
        if not isinstance(value, dict):
            return None
        remaining = max(0.0, min(100.0, float(value.get("remaining_percent") or 0.0)))
        return {"remaining_percent": round(remaining, 2), "resets_at": value.get("resets_at")}

    session = legacy_limit(included.get("session"))
    weekly = legacy_limit(included.get("weekly"))
    if session is not None or weekly is not None:
        primary = weekly or session
        assert primary is not None
        remaining_pct = float(primary["remaining_percent"])
        return {
            "plan": plan,
            "account": account_name,
            "included": {
                "kind": "legacy",
                "allowance_usd": None,
                "remaining_usd": None,
                "used_usd": None,
                "used_pct": round(100.0 - remaining_pct, 2),
                "remaining_pct": remaining_pct,
                "period_from": None,
                "period_until": primary["resets_at"],
                "legacy": {"session": session, "weekly": weekly},
            },
            "purchased": {"balance_usd": round(purchased_usd, 6)},
            "total_available_usd": round(purchased_usd, 6),
        }

    period = included.get("period") if isinstance(included.get("period"), dict) else {}
    allowance_usd = float(included.get("allowance_usd") or 0.0)
    remaining_usd = float(included.get("balance_usd") or 0.0)
    used_usd = max(0.0, allowance_usd - remaining_usd) if allowance_usd > 0 else 0.0
    used_pct = (used_usd / allowance_usd * 100.0) if allowance_usd > 0 else 0.0
    remaining_pct = max(0.0, min(100.0, 100.0 - used_pct)) if allowance_usd > 0 else 0.0

    return {
        "plan": plan,
        "account": account_name,
        "included": {
            "kind": "credits",
            "allowance_usd": round(allowance_usd, 6),
            "remaining_usd": round(remaining_usd, 6),
            "used_usd": round(used_usd, 6),
            "used_pct": round(used_pct, 2),
            "remaining_pct": round(remaining_pct, 2),
            "period_from": period.get("from"),
            "period_until": period.get("until"),
            "legacy": None,
        },
        "purchased": {"balance_usd": round(purchased_usd, 6)},
        "total_available_usd": round(remaining_usd + purchased_usd, 6),
    }


def normalize_usage(raw: dict[str, Any], range_name: str) -> dict[str, Any]:
    """Normalize ``/api/usage`` into totals, per-model rows, and timeseries buckets."""
    totals_raw = raw.get("totals") if isinstance(raw.get("totals"), dict) else {}
    input_tokens = int(totals_raw.get("input_tokens") or 0)
    cached_tokens = int(totals_raw.get("cached_input_tokens") or 0)
    output_tokens = int(totals_raw.get("output_tokens") or 0)
    request_count = int(totals_raw.get("request_count") or 0)
    usage_usd = float(totals_raw.get("usage_usd") or 0.0)
    cache_hit_pct = round((cached_tokens / input_tokens * 100.0), 1) if input_tokens > 0 else 0.0

    groups_raw = totals_raw.get("groups") if isinstance(totals_raw.get("groups"), list) else []
    models: list[dict[str, Any]] = []
    for g in groups_raw:
        if not isinstance(g, dict):
            continue
        g_in = int(g.get("input_tokens") or 0)
        g_cached = int(g.get("cached_input_tokens") or 0)
        g_out = int(g.get("output_tokens") or 0)
        g_usd = float(g.get("usage_usd") or 0.0)
        models.append(
            {
                "model": str(g.get("model") or "unknown"),
                "request_count": int(g.get("request_count") or 0),
                "usage_usd": round(g_usd, 6),
                "share_pct": round((g_usd / usage_usd * 100.0), 1) if usage_usd > 0 else 0.0,
                "input_tokens": g_in,
                "cached_input_tokens": g_cached,
                "output_tokens": g_out,
                "cache_hit_pct": round((g_cached / g_in * 100.0), 1) if g_in > 0 else 0.0,
            }
        )
    models.sort(key=lambda m: (m["usage_usd"], m["request_count"]), reverse=True)

    remainder_raw = totals_raw.get("remainder") if isinstance(totals_raw.get("remainder"), dict) else None
    remainder = None
    if remainder_raw and int(remainder_raw.get("request_count") or 0) > 0:
        r_in = int(remainder_raw.get("input_tokens") or 0)
        r_cached = int(remainder_raw.get("cached_input_tokens") or 0)
        r_usd = float(remainder_raw.get("usage_usd") or 0.0)
        remainder = {
            "model": "Other models",
            "request_count": int(remainder_raw.get("request_count") or 0),
            "usage_usd": round(r_usd, 6),
            "share_pct": round((r_usd / usage_usd * 100.0), 1) if usage_usd > 0 else 0.0,
            "input_tokens": r_in,
            "cached_input_tokens": r_cached,
            "output_tokens": int(remainder_raw.get("output_tokens") or 0),
            "cache_hit_pct": round((r_cached / r_in * 100.0), 1) if r_in > 0 else 0.0,
        }

    buckets_raw = raw.get("buckets") if isinstance(raw.get("buckets"), list) else []
    buckets: list[dict[str, Any]] = []
    for b in buckets_raw:
        if not isinstance(b, dict):
            continue
        buckets.append(
            {
                "timestamp": b.get("from") or b.get("until") or b.get("timestamp") or b.get("time") or b.get("start"),
                "request_count": int(b.get("request_count") or 0),
                "usage_usd": round(float(b.get("usage_usd") or 0.0), 6),
                "input_tokens": int(b.get("input_tokens") or 0),
                "cached_input_tokens": int(b.get("cached_input_tokens") or 0),
                "output_tokens": int(b.get("output_tokens") or 0),
            }
        )

    return {
        "range": raw.get("range") or range_name,
        "granularity": raw.get("granularity") or ("hour" if range_name == "24h" else "day"),
        "from": raw.get("from"),
        "until": raw.get("until"),
        "totals": {
            "request_count": request_count,
            "usage_usd": round(usage_usd, 6),
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "cache_hit_pct": cache_hit_pct,
        },
        "models": models,
        "remainder": remainder,
        "buckets": buckets,
    }


def _plan_only(raw: dict[str, Any]) -> dict[str, Any]:
    """Reduce ``/api/me`` to the plan tier; the response also carries PII."""
    if not isinstance(raw, dict):
        return {}
    plan = raw.get("Plan") or raw.get("plan")
    return {"Plan": plan} if plan else {}


def _not_configured_summary(key_source: str) -> dict[str, Any]:
    return {
        "configured": False,
        "key_source": key_source,
        "error": {
            "code": "not_configured",
            "message": "OLLAMA_API_KEY is not set for this profile. Set it with `hermes plugins config ollama-cloud-usage`.",
        },
    }


def _fetch_summary_for_credential(
    *,
    api_key: str,
    key_source: str,
    fingerprint: str,
    force: bool = False,
    hermes_home: Optional[Path] = None,
    http_json: Callable[[str, str, str], dict[str, Any]] = default_http_json,
) -> dict[str, Any]:
    cdir = _cache_dir(hermes_home)

    bal_raw, bal_ts, bal_cached = _cached_fetch(
        cache_key=f"balance:{fingerprint}",
        cache_file=cdir / f"balance_{fingerprint}.json",
        ttl=BALANCE_TTL_SECONDS,
        force=force,
        fetcher=lambda: http_json("GET", "/api/balance", api_key),
    )

    me_raw: Optional[dict[str, Any]] = None
    try:
        me_raw, _, _ = _cached_fetch(
            cache_key=f"me:{fingerprint}",
            cache_file=cdir / f"me_{fingerprint}.json",
            ttl=ME_TTL_SECONDS,
            force=False,
            fetcher=lambda: http_json("POST", "/api/me", api_key),
            transform=_plan_only,
        )
    except OllamaCloudError as exc:
        _log.debug("ollama-cloud-usage: /api/me optional lookup skipped (%s)", exc.code)

    return {
        "configured": True,
        "key_source": key_source,
        "cached": bal_cached,
        "fetched_at": datetime.fromtimestamp(bal_ts, tz=timezone.utc).isoformat(),
        "balance": normalize_balance(bal_raw, me_raw),
    }


def fetch_summary(
    *,
    force: bool = False,
    hermes_home: Optional[Path] = None,
    http_json: Callable[[str, str, str], dict[str, Any]] = default_http_json,
) -> dict[str, Any]:
    """Fetch balance + plan metadata for the status bar chip and page header."""
    api_key, key_source = resolve_api_key()
    if not api_key:
        return _not_configured_summary(key_source)

    fingerprint = _key_fingerprint(api_key)
    return _fetch_summary_for_credential(
        api_key=api_key,
        key_source=key_source,
        fingerprint=fingerprint,
        force=force,
        hermes_home=hermes_home,
        http_json=http_json,
    )


def fetch_overview(
    *,
    range_name: str = "30d",
    force: bool = False,
    hermes_home: Optional[Path] = None,
    http_json: Callable[[str, str, str], dict[str, Any]] = default_http_json,
) -> dict[str, Any]:
    """Fetch full dashboard payload: balance + usage timeseries & model breakdown."""
    api_key, key_source = resolve_api_key()
    if not api_key:
        return _not_configured_summary(key_source)

    fingerprint = _key_fingerprint(api_key)
    if range_name not in VALID_RANGES:
        range_name = "30d"

    summary = _fetch_summary_for_credential(
        api_key=api_key,
        key_source=key_source,
        fingerprint=fingerprint,
        force=force,
        hermes_home=hermes_home,
        http_json=http_json,
    )
    cdir = _cache_dir(hermes_home)
    qs = urllib.parse.urlencode({"range": range_name, "group_by": "model"})

    usage_raw, usage_ts, usage_cached = _cached_fetch(
        cache_key=f"usage:{range_name}:{fingerprint}",
        cache_file=cdir / f"usage_{range_name}_{fingerprint}.json",
        ttl=USAGE_TTL_SECONDS,
        force=force,
        fetcher=lambda: http_json("GET", f"/api/usage?{qs}", api_key),
    )

    summary["usage"] = normalize_usage(usage_raw, range_name)
    summary["usage_cached"] = usage_cached
    summary["usage_fetched_at"] = datetime.fromtimestamp(usage_ts, tz=timezone.utc).isoformat()
    return summary


def clear_memory_cache() -> None:
    """Clear in-process caches (used by tests and plugin reloads)."""
    with _LOCK:
        _MEM_CACHE.clear()
        _LAST_FORCE_AT.clear()
        _RATE_LIMIT_UNTIL.clear()
