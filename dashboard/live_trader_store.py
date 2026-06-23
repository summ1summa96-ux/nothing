"""In-memory + disk cache for live Fly trader → dashboard (round-trips like paper)."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config

_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_STORE_PATH = Path(
    os.environ.get(
        "LIVE_TRADER_DASHBOARD_FILE",
        str(config.STORAGE / "live_trader_dashboard.json"),
    )
)


def _iso(ts: float | None = None) -> str:
    t = ts if ts is not None else time.time()
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def ingest_live_trader(payload: dict) -> None:
    payload = dict(payload)
    payload["received_at"] = _iso()
    if payload.get("mode") != "live":
        payload["mode"] = "live"
    _CACHE["data"] = payload
    _CACHE["ts"] = time.time()
    try:
        _STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _STORE_PATH.write_text(json.dumps(payload, indent=2, default=str))
    except OSError:
        pass


def get_live_trader_dashboard() -> dict:
    if _CACHE.get("data"):
        out = dict(_CACHE["data"])
        out["stale_sec"] = round(time.time() - float(_CACHE.get("ts") or 0), 1)
        return out
    if _STORE_PATH.exists():
        try:
            data = json.loads(_STORE_PATH.read_text())
            if isinstance(data, dict):
                data["stale_sec"] = None
                data["from_disk"] = True
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {
        "enabled": False,
        "message": "Live bot has not reported yet. Deploy btc-ai-trader-dharan with --live.",
    }
