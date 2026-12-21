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
import sqlite3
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
        # The limit with less left is the one that blocks requests first, so it drives the numbers.
        candidates = [(name, lim) for name, lim in (("weekly", weekly), ("session", session)) if lim is not None]
        limit_name, primary = min(candidates, key=lambda c: c[1]["remaining_percent"])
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
                "limit_name": limit_name,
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
            "limit_name": "credits",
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


POOL_PROVIDER = "ollama-cloud"
ALL_ACCOUNTS = "all"


def _parse_epoch(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e12 else float(value)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _iso(epoch: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat() if epoch is not None else None


def list_pool_accounts() -> Optional[list[dict[str, Any]]]:
    """Ollama Cloud keys in this profile's Hermes credential pool, in rotation order.

    Read through Hermes's own pool API (``agent.credential_pool.load_pool``, the
    same route ``hermes auth list`` uses); the plugin never opens ``auth.json``.
    ``active`` is the row Hermes would serve next (``pool.peek()``, the arrow in
    ``hermes auth list``). Returns ``None`` when the pool API is unavailable or
    the pool is empty, so the caller falls back to the single ``OLLAMA_API_KEY``.
    Each row carries the key under ``_key``; it is stripped before anything
    leaves this module.
    """
    try:
        from agent.credential_pool import load_pool
    except Exception:
        return None
    try:
        pool = load_pool(POOL_PROVIDER)
        entries = list(pool.entries())
    except Exception:
        _log.debug("ollama-cloud-usage: credential pool unavailable", exc_info=True)
        return None
    if not entries:
        return None
    try:
        current = pool.peek()
        current_id = getattr(current, "id", None)
    except Exception:
        current_id = None
    try:
        from agent.credential_pool import _exhausted_until as pool_exhausted_until
    except Exception:
        pool_exhausted_until = None

    now = time.time()
    accounts: list[dict[str, Any]] = []
    ordered = sorted(entries, key=lambda e: int(getattr(e, "priority", 0) or 0))
    for idx, entry in enumerate(ordered, start=1):
        try:
            key = str(entry.runtime_api_key or "").strip()
        except Exception:
            key = str(getattr(entry, "access_token", "") or "").strip()
        status = str(getattr(entry, "last_status", None) or "ok")
        until: Optional[float] = None
        if status == "exhausted":
            try:
                until = pool_exhausted_until(entry) if pool_exhausted_until else None
            except Exception:
                until = None
            if until is None:
                until = _parse_epoch(getattr(entry, "last_error_reset_at", None))
            if until is not None and until <= now:
                status, until = "ok", None
        accounts.append(
            {
                "id": str(getattr(entry, "id", idx)),
                "label": str(getattr(entry, "label", "") or f"#{idx}"),
                "index": idx,
                "active": current_id is not None and getattr(entry, "id", None) == current_id,
                "pool_status": status,
                "pool_status_until": _iso(until),
                "_key": key,
            }
        )
    return accounts


def _resolve_accounts() -> tuple[list[dict[str, Any]], str]:
    pooled = list_pool_accounts()
    if pooled:
        return pooled, "hermes credential pool"
    api_key, key_source = resolve_api_key()
    if not api_key:
        return [], key_source
    return [
        {
            "id": "env",
            "label": "OLLAMA_API_KEY",
            "index": 1,
            "active": True,
            "pool_status": "ok",
            "pool_status_until": None,
            "_key": api_key,
        }
    ], key_source


def _public_account(acc: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in acc.items() if not k.startswith("_")}


def _plan_only(raw: dict[str, Any]) -> dict[str, Any]:
    """Reduce ``/api/me`` to the plan tier; the response also carries PII."""
    if not isinstance(raw, dict):
        return {}
    plan = raw.get("Plan") or raw.get("plan")
    return {"Plan": plan} if plan else {}


def _fetch_account_balance(
    acc: dict[str, Any], *, force: bool, cdir: Path, http_json: Callable[[str, str, str], dict[str, Any]]
) -> None:
    """Fill ``balance``/``error``/``fetched_at``/``cached`` on one account row in place."""
    api_key = acc["_key"]
    acc.update({"balance": None, "error": None, "fetched_at": None, "cached": None})
    if not api_key:
        acc["error"] = {"code": "not_configured", "message": "This pool entry has no API key."}
        return
    fp = _key_fingerprint(api_key)
    try:
        bal_raw, bal_ts, bal_cached = _cached_fetch(
            cache_key=f"balance:{fp}",
            cache_file=cdir / f"balance_{fp}.json",
            ttl=BALANCE_TTL_SECONDS,
            force=force,
            fetcher=lambda: http_json("GET", "/api/balance", api_key),
        )
    except OllamaCloudError as exc:
        acc["error"] = {"code": exc.code, "message": exc.message, "status_code": exc.status_code,
                        "retry_after": exc.retry_after}
        return

    me_raw: Optional[dict[str, Any]] = None
    try:
        me_raw, _, _ = _cached_fetch(
            cache_key=f"me:{fp}",
            cache_file=cdir / f"me_{fp}.json",
            ttl=ME_TTL_SECONDS,
            force=False,
            fetcher=lambda: http_json("POST", "/api/me", api_key),
            transform=_plan_only,
        )
    except OllamaCloudError as exc:
        _log.debug("ollama-cloud-usage: /api/me optional lookup skipped (%s)", exc.code)

    acc["balance"] = normalize_balance(bal_raw, me_raw)
    acc["fetched_at"] = datetime.fromtimestamp(bal_ts, tz=timezone.utc).isoformat()
    acc["cached"] = bal_cached


def _pick_account(accounts: list[dict[str, Any]], wanted: Optional[str]) -> dict[str, Any]:
    if wanted and wanted != ALL_ACCOUNTS:
        for acc in accounts:
            if acc["id"] == wanted:
                return acc
    for acc in accounts:
        if acc["active"] and acc.get("balance") is not None:
            return acc
    for acc in accounts:
        if acc.get("balance") is not None:
            return acc
    return next((a for a in accounts if a["active"]), accounts[0])


def _summary(
    *, force: bool, account: Optional[str], hermes_home: Optional[Path],
    http_json: Callable[[str, str, str], dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    accounts, key_source = _resolve_accounts()
    if not accounts:
        return {
            "configured": False,
            "key_source": key_source,
            "error": {
                "code": "not_configured",
                "message": "OLLAMA_API_KEY is not set for this profile. Set it with `hermes plugins config ollama-cloud-usage` or add keys with `hermes auth add ollama-cloud`.",
            },
        }, []

    cdir = _cache_dir(hermes_home)
    for acc in accounts:
        _fetch_account_balance(acc, force=force, cdir=cdir, http_json=http_json)

    selected = _pick_account(accounts, account)
    if selected.get("balance") is None:
        err = selected["error"] or {}
        if len(accounts) == 1 or all(a.get("balance") is None for a in accounts):
            raise OllamaCloudError(
                err.get("code", "upstream_error"),
                err.get("message", "Ollama Cloud balance unavailable."),
                status_code=int(err.get("status_code") or 502),
                retry_after=err.get("retry_after"),
            )

    usable = [a for a in accounts if a.get("balance") is not None and a["pool_status"] == "ok"]
    payload = {
        "configured": True,
        "key_source": key_source,
        "cached": selected.get("cached"),
        "fetched_at": selected.get("fetched_at"),
        "balance": selected.get("balance"),
        "account_id": selected["id"],
        "accounts": [_public_account(a) for a in accounts],
        "accounts_usable": len(usable),
    }
    return payload, accounts


def fetch_summary(
    *,
    force: bool = False,
    account: Optional[str] = None,
    hermes_home: Optional[Path] = None,
    http_json: Callable[[str, str, str], dict[str, Any]] = default_http_json,
) -> dict[str, Any]:
    """Balance of every Ollama Cloud key Hermes rotates through.

    ``balance`` (kept for the status bar) is the requested ``account``, else the
    key Hermes is using now; ``accounts`` lists every key with its own balance
    and pool status, never the key itself.
    """
    payload, _ = _summary(force=force, account=account, hermes_home=hermes_home, http_json=http_json)
    return payload


def _sum_usage_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"request_count": 0, "usage_usd": 0.0, "input_tokens": 0,
                           "cached_input_tokens": 0, "output_tokens": 0}
    for r in rows:
        for k in out:
            out[k] += float(r.get(k) or 0) if k == "usage_usd" else int(r.get(k) or 0)
    return out


def merge_usage_raw(raws: list[dict[str, Any]], range_name: str) -> dict[str, Any]:
    """Add several accounts' ``/api/usage`` payloads into one, per model and per time bucket."""
    totals_list = [r.get("totals") if isinstance(r.get("totals"), dict) else {} for r in raws]
    by_model: dict[str, list[dict[str, Any]]] = {}
    remainders: list[dict[str, Any]] = []
    for t in totals_list:
        for g in t.get("groups") or []:
            if isinstance(g, dict):
                by_model.setdefault(str(g.get("model") or "unknown"), []).append(g)
        if isinstance(t.get("remainder"), dict):
            remainders.append(t["remainder"])
    by_bucket: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for r in raws:
        for b in r.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            ts = str(b.get("from") or b.get("until") or b.get("timestamp") or b.get("time") or b.get("start"))
            if ts not in by_bucket:
                order.append(ts)
            by_bucket.setdefault(ts, []).append(b)
    totals = _sum_usage_rows(totals_list)
    totals["groups"] = [dict(_sum_usage_rows(rows), model=m) for m, rows in by_model.items()]
    if remainders:
        totals["remainder"] = _sum_usage_rows(remainders)
    first = raws[0] if raws else {}
    return {
        "range": first.get("range") or range_name,
        "granularity": first.get("granularity"),
        "from": first.get("from"),
        "until": first.get("until"),
        "totals": totals,
        "buckets": [dict(_sum_usage_rows(by_bucket[ts]), **{"from": ts}) for ts in sorted(order)],
    }


# USD per million tokens (input, cached input, output), used only when Hermes's own
# models.dev catalog has no price. Ollama's list prices as of 2026-12-21 (off-peak where split).
FALLBACK_PRICES: dict[str, tuple[float, float, float]] = {
    "deepseek-v4.1-flash": (0.15, 0.003, 0.60),
    "ergo": (1.10, 0.033, 3.30),
    "gemma4:31b": (0.14, 0.05, 0.40),
    "glm-5.3-flash": (0.15, 0.03, 0.50),
    "kimi-k3": (3.00, 0.30, 15.00),
    "kimi-k3.1-pro": (2.00, 0.20, 10.00),
}


def _load_prices(home: Path) -> dict[str, tuple[float, float, float]]:
    prices = dict(FALLBACK_PRICES)
    try:
        catalog = json.loads((home / "models_dev_cache.json").read_text(encoding="utf-8"))
        catalog = catalog.get("data", catalog)
        for name, model in catalog["ollama-cloud"]["models"].items():
            cost = model.get("cost") or {}
            if cost.get("input") is None or cost.get("output") is None:
                continue
            fresh = float(cost["input"])
            cached = cost.get("cache_read")
            prices[name] = (fresh, fresh if cached is None else float(cached), float(cost["output"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        _log.debug("ollama-cloud-usage: models.dev prices unavailable, using the bundled list")
    return prices


def _model_name(name: Any) -> str:
    """The name Ollama reports: no ``ollama-cloud/`` prefix, no ``cloud`` tag."""
    out = str(name or "unknown").strip()
    out = out.removeprefix("ollama-cloud/")
    return out.removesuffix(":cloud").removesuffix("-cloud")


def _price_for(model: str, prices: dict[str, tuple[float, float, float]]) -> Optional[tuple[float, float, float]]:
    return prices.get(model) or prices.get(model.split(":", 1)[0])


def read_hermes_usage(home: Path, since: float) -> Optional[list[dict[str, Any]]]:
    """Ollama Cloud token counts Hermes recorded since *since*, one row per session and model.

    Reads this profile's ``state.db`` read-only. ``None`` when it cannot be read.
    Hermes stores fresh and cached input apart; they are added here, as Ollama does.
    """
    db = home / "state.db"
    if not db.is_file():
        return None
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                """SELECT model, api_call_count, input_tokens, cache_read_tokens, cache_write_tokens,
                          output_tokens, last_seen
                     FROM session_model_usage
                    WHERE last_seen >= ?
                      AND (billing_provider = 'ollama-cloud' OR billing_base_url LIKE 'https://ollama.com%')""",
                (since,),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        _log.debug("ollama-cloud-usage: Hermes usage unavailable", exc_info=True)
        return None
    prices = _load_prices(home)
    out = []
    for model, calls, fresh, cached, written, output, last_seen in rows:
        name = _model_name(model)
        fresh_in = int(fresh or 0) + int(written or 0)
        cached_in, out_tok = int(cached or 0), int(output or 0)
        price = _price_for(name, prices)
        usd = None
        if price is not None:
            usd = (fresh_in * price[0] + cached_in * price[1] + out_tok * price[2]) / 1_000_000
        out.append({"model": name, "calls": int(calls or 0), "input_tokens": fresh_in + cached_in,
                    "cached_input_tokens": cached_in, "output_tokens": out_tok, "usage_usd": usd,
                    "last_seen": float(last_seen)})
    return out


_METERED = ("usage_usd", "input_tokens", "cached_input_tokens", "output_tokens")


def _pct(part: float, whole: float) -> float:
    return round(part / whole * 100.0, 1) if whole else 0.0


def apply_hermes_metering(usage: dict[str, Any], rows: Optional[list[dict[str, Any]]]) -> None:
    """Fill the spend and tokens Ollama withholds for legacy plans from Hermes's own records.

    Request counts stay Ollama's. With ``rows=None`` the metered fields become ``None``
    (unknown), so the UI never shows an unknown amount as zero.
    """
    totals, models, buckets = usage["totals"], usage["models"], usage["buckets"]
    remainder = [usage["remainder"]] if usage["remainder"] else []
    if rows is None:
        for row in [totals, *models, *remainder, *buckets]:
            row.update(dict.fromkeys(_METERED))
        for row in [*models, *remainder]:
            row.update(share_pct=None, cache_hit_pct=None)
        totals.update(total_tokens=None, cache_hit_pct=None)
        usage["metering"] = {"source": "none"}
        return

    def add(target: dict[str, Any], row: dict[str, Any]) -> None:
        for key in _METERED:
            if row[key] is not None:
                target[key] = (target[key] or 0) + row[key]

    for target in [totals, *buckets]:
        target.update(dict.fromkeys(_METERED, 0))
    for target in [*models, *remainder]:
        target.update(dict.fromkeys(_METERED))
    by_model = {_model_name(m["model"]): m for m in models}
    starts = [_parse_epoch(b["timestamp"]) for b in buckets]
    unpriced: set[str] = set()
    for row in rows:
        add(totals, row)
        target = by_model.get(row["model"])
        if target is None:  # outside Ollama's top 10: requests are already in "Other models"
            target = {"model": row["model"], "request_count": None, **dict.fromkeys(_METERED)}
            by_model[row["model"]] = target
            models.append(target)
        add(target, row)
        if row["usage_usd"] is None:
            unpriced.add(row["model"])
        hit = [i for i, start in enumerate(starts) if start is not None and start <= row["last_seen"]]
        if hit:
            add(buckets[hit[-1]], row)
    for m in [*models, *remainder]:
        known = m["input_tokens"] is not None
        m["share_pct"] = _pct(m["usage_usd"], totals["usage_usd"]) if m["usage_usd"] is not None else None
        m["cache_hit_pct"] = _pct(m["cached_input_tokens"], m["input_tokens"]) if known else None
    models.sort(key=lambda m: (m["usage_usd"] or 0, m["request_count"] or 0), reverse=True)
    totals["total_tokens"] = totals["input_tokens"] + totals["output_tokens"]
    totals["cache_hit_pct"] = _pct(totals["cached_input_tokens"], totals["input_tokens"])
    usage["metering"] = {"source": "hermes", "hermes_requests": sum(r["calls"] for r in rows),
                         "unpriced": sorted(unpriced)}


def fetch_overview(
    *,
    range_name: str = "30d",
    force: bool = False,
    account: Optional[str] = None,
    hermes_home: Optional[Path] = None,
    http_json: Callable[[str, str, str], dict[str, Any]] = default_http_json,
) -> dict[str, Any]:
    """Full dashboard payload: balances + usage of one account, or of all (``account="all"``)."""
    if range_name not in VALID_RANGES:
        range_name = "30d"

    summary, accounts = _summary(force=force, account=account, hermes_home=hermes_home, http_json=http_json)
    if not summary.get("configured"):
        return summary

    cdir = _cache_dir(hermes_home)
    qs = urllib.parse.urlencode({"range": range_name, "group_by": "model"})
    if account == ALL_ACCOUNTS and len(accounts) > 1:
        targets = [a for a in accounts if a["_key"] and a.get("error") is None]
    else:
        targets = [a for a in accounts if a["id"] == summary["account_id"]]

    raws: list[dict[str, Any]] = []
    newest_ts = 0.0
    all_cached = True
    skipped: list[str] = []
    for acc in targets:
        api_key = acc["_key"]
        fp = _key_fingerprint(api_key)
        try:
            usage_raw, usage_ts, usage_cached = _cached_fetch(
                cache_key=f"usage:{range_name}:{fp}",
                cache_file=cdir / f"usage_{range_name}_{fp}.json",
                ttl=USAGE_TTL_SECONDS,
                force=force,
                fetcher=lambda api_key=api_key: http_json("GET", f"/api/usage?{qs}", api_key),
            )
        except OllamaCloudError:
            if len(targets) == 1:
                raise
            skipped.append(acc["label"])
            continue
        raws.append(usage_raw)
        newest_ts = max(newest_ts, usage_ts)
        all_cached = all_cached and usage_cached

    if not raws:
        raise OllamaCloudError("upstream_error", "Ollama Cloud usage unavailable for every account.")
    raw = raws[0] if len(raws) == 1 and account != ALL_ACCOUNTS else merge_usage_raw(raws, range_name)

    usage = normalize_usage(raw, range_name)
    usage["metering"] = {"source": "ollama"}
    # Ollama reports only request counts for session/weekly plans, never tokens or USD.
    legacy = any(a["balance"]["included"]["kind"] == "legacy" for a in targets if a.get("balance"))
    if legacy and not (usage["totals"]["total_tokens"] and len(targets) == 1):
        # Hermes does not record which pooled key served a call: its numbers fit all accounts only.
        rows = None
        if len(accounts) == 1 or account == ALL_ACCOUNTS:
            days = {"24h": 1, "7d": 7, "30d": 30}[range_name]
            since = _parse_epoch(usage["from"]) or time.time() - days * 86400
            rows = read_hermes_usage(hermes_home or _hermes_home(), since)
        apply_hermes_metering(usage, rows)
    summary["usage"] = usage
    summary["usage_account"] = ALL_ACCOUNTS if account == ALL_ACCOUNTS and len(accounts) > 1 else summary["account_id"]
    summary["usage_skipped"] = skipped
    summary["usage_cached"] = all_cached
    summary["usage_fetched_at"] = datetime.fromtimestamp(newest_ts, tz=timezone.utc).isoformat()
    return summary

def clear_memory_cache() -> None:
    """Clear in-process caches (used by tests and plugin reloads)."""
    with _LOCK:
        _MEM_CACHE.clear()
        _LAST_FORCE_AT.clear()
        _RATE_LIMIT_UNTIL.clear()
