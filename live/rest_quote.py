"""Binance REST fallback when websocket streams are silent (dashboard UX only)."""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

log = logging.getLogger(__name__)


def fetch_5m_kline(
    candle_open_ms: int,
    symbol: str = "BTCUSDT",
    timeout_s: float = 4.0,
    *,
    retries: int = 1,
    retry_delay_s: float = 0.6,
) -> dict[str, float] | None:
    """OHLC for one closed 5m bucket — authoritative source for candle outcomes."""
    import time

    url = (
        f"https://api.binance.com/api/v3/klines"
        f"?symbol={symbol}&interval=5m&startTime={int(candle_open_ms)}&limit=1"
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "btc-predictor/1"},
        method="GET",
    )
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                rows = json.loads(resp.read().decode())
            if not rows:
                return None
            k = rows[0]
            # Binance returns kline open time in ms; must match requested bucket.
            if int(k[0]) != int(candle_open_ms):
                log.warning(
                    "REST 5m kline time mismatch: wanted %s got %s",
                    candle_open_ms,
                    k[0],
                )
                return None
            return {
                "open": float(k[1]),
                "high": float(k[2]),
                "low": float(k[3]),
                "close": float(k[4]),
                "open_ms": int(k[0]),
                "close_ms": int(k[6]),
            }
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, KeyError,
                TypeError, ValueError, json.JSONDecodeError, IndexError) as e:
            log.debug(
                "REST 5m kline failed candle=%s (attempt %d/%d): %s",
                candle_open_ms,
                attempt + 1,
                attempts,
                e,
            )
        if attempt + 1 < attempts:
            time.sleep(retry_delay_s)
    return None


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


def fetch_1s_klines(
    candle_open_ms: int,
    symbol: str = "BTCUSDT",
    *,
    end_ms: int | None = None,
    timeout_s: float = 5.0,
    limit: int = 1000,
) -> list[dict]:
    """Closed 1s bars for one 5m bucket (startup backfill when WS restarts mid-candle)."""
    end = int(end_ms or (candle_open_ms + 300_000 - 1000))
    url = (
        f"https://api.binance.com/api/v3/klines"
        f"?symbol={symbol}&interval=1s"
        f"&startTime={int(candle_open_ms)}&endTime={end}&limit={limit}"
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "btc-predictor/1"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            rows = json.loads(resp.read().decode())
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError) as e:
        log.warning("REST 1s klines failed candle=%s: %s", candle_open_ms, e)
        return []
    out: list[dict] = []
    for k in rows or []:
        try:
            if int(k[0]) < int(candle_open_ms):
                continue
            out.append(
                {
                    "sec_open_ms": int(k[0]),
                    "open": float(k[1]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                    "volume": float(k[5]),
                    "quote_volume": float(k[7]),
                    "count": int(k[8]),
                    "taker_buy_volume": float(k[9]),
                    "taker_buy_quote_volume": float(k[10]),
                }
            )
        except (IndexError, TypeError, ValueError):
            continue
    return out
