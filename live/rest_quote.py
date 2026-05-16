"""Binance REST fallback when websocket streams are silent (dashboard UX only)."""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

log = logging.getLogger(__name__)


def fetch_spot_price(symbol: str = "BTCUSDT", timeout_s: float = 2.0) -> float | None:
    """Last traded price from public Binance Spot API."""
    url = f"https://api.binance.com/api/v3/ticker/price?symbol={symbol}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "btc-predictor/1"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode())
            return float(body["price"])
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, KeyError,
            TypeError, ValueError, json.JSONDecodeError) as e:
        log.debug("REST spot price failed: %s", e)
        return None
