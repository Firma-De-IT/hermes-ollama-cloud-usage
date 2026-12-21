"""Ollama Cloud Usage dashboard plugin — FastAPI backend routes.

Mounted by the Hermes web server at ``/api/plugins/ollama-cloud-usage/`` once
enabled. All Ollama API calls happen server-side; ``OLLAMA_API_KEY`` is resolved
through Hermes's credential routes (catalog rule 11) and never reaches the
renderer.

Routes:
    GET /summary?force=false&account=            Balances of every pooled key + the active one
    GET /overview?range=30d&force=false&account= Usage of one key (id) or of all keys (account=all)
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query

_log = logging.getLogger(__name__)
router = APIRouter()

_CLIENT_MODULE = "hermes_dashboard_plugin_ollama_cloud_usage_client"
_LOAD_LOCK = threading.Lock()


def _client():
    mod = sys.modules.get(_CLIENT_MODULE)
    if mod is not None:
        return mod
    with _LOAD_LOCK:
        mod = sys.modules.get(_CLIENT_MODULE)
        if mod is not None:
            return mod
        path = Path(__file__).with_name("ollama_client.py")
        spec = importlib.util.spec_from_file_location(_CLIENT_MODULE, path)
        if spec is None or spec.loader is None:  # pragma: no cover
            raise ImportError(f"cannot load ollama_client from {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[_CLIENT_MODULE] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(_CLIENT_MODULE, None)
            raise
        return mod


@router.get("/summary")
async def get_summary(
    force: bool = Query(default=False),
    account: str | None = Query(default=None, max_length=64, pattern="^[A-Za-z0-9_-]+$"),
):
    client = _client()

    def _run():
        try:
            return client.fetch_summary(force=force, account=account)
        except client.OllamaCloudError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message, "retry_after": exc.retry_after},
                headers=headers,
            ) from exc
        except Exception as exc:
            _log.exception("ollama-cloud-usage summary failed")
            raise HTTPException(status_code=500, detail="Failed to fetch Ollama Cloud summary") from exc

    return await asyncio.to_thread(_run)


@router.get("/overview")
async def get_overview(
    range: str = Query(default="30d", pattern="^(24h|7d|30d)$"),
    force: bool = Query(default=False),
    account: str | None = Query(default=None, max_length=64, pattern="^[A-Za-z0-9_-]+$"),
):
    client = _client()

    def _run():
        try:
            return client.fetch_overview(range_name=range, force=force, account=account)
        except client.OllamaCloudError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": exc.message, "retry_after": exc.retry_after},
                headers=headers,
            ) from exc
        except Exception as exc:
            _log.exception("ollama-cloud-usage overview failed")
            raise HTTPException(status_code=500, detail="Failed to fetch Ollama Cloud usage") from exc

    return await asyncio.to_thread(_run)
