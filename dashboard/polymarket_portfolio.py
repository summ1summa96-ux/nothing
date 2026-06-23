"""Read-only Polymarket portfolio for the dashboard (Data API + optional trader snapshot)."""
from __future__ import annotations

import logging
import os
import time
from typing import Any

import requests

log = logging.getLogger(__name__)

DATA_API = "https://data-api.polymarket.com"
POLYGON_RPC = os.environ.get(
    "POLYGON_RPC_URL", "https://polygon-bor-rpc.publicnode.com"
)
USDC_POLYGON = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
CACHE_TTL_S = float(os.environ.get("POLY_PORTFOLIO_CACHE_S", "8"))

_cache: dict[str, Any] = {"ts": 0.0, "payload": None}
_trader_push: dict[str, Any] = {"ts": 0.0, "data": None}


def ingest_trader_snapshot(data: dict) -> None:
    """Updated by btc-ai-trader via POST (live CLOB cash + round-trips)."""
    _trader_push["data"] = data
    _trader_push["ts"] = time.time()
    _cache["ts"] = 0.0  # refresh portfolio on next request
    if data.get("recent_trips") is not None or data.get("mode") == "live":
        from .live_trader_store import ingest_live_trader

        ingest_live_trader(data)


def wallet_address() -> str | None:
    w = os.environ.get("POLY_WALLET_ADDRESS", "").strip()
    return w if w.startswith("0x") and len(w) >= 42 else None


def _get(path: str, params: dict) -> Any:
    r = requests.get(f"{DATA_API}/{path}", params=params, timeout=6)
    if r.status_code != 200:
        log.warning("Polymarket data-api %s failed: %s", path, r.status_code)
        return None
    return r.json()


def fetch_positions(wallet: str) -> list[dict]:
    raw = _get(
        "positions",
        {"user": wallet, "sizeThreshold": 0, "limit": 500},
    )
    if not isinstance(raw, list):
        return []
    out = []
    for p in raw:
        size = float(p.get("size") or 0)
        if size <= 0:
            continue
        out.append(
            {
                "title": p.get("title") or p.get("slug") or "—",
                "slug": p.get("slug", ""),
                "outcome": p.get("outcome", ""),
                "size": round(size, 4),
                "avg_price": _f(p.get("avgPrice")),
                "cur_price": _f(p.get("curPrice")),
                "current_value": _f(p.get("currentValue")),
                "initial_value": _f(p.get("initialValue")),
                "cash_pnl": _f(p.get("cashPnl")),
                "percent_pnl": _f(p.get("percentPnl")),
                "redeemable": bool(p.get("redeemable")),
                "condition_id": p.get("conditionId", ""),
            }
        )
    out.sort(key=lambda x: abs(x.get("cash_pnl") or 0), reverse=True)
    return out


def fetch_portfolio_value(wallet: str) -> float | None:
    raw = _get("value", {"user": wallet})
    if isinstance(raw, list) and raw:
        return _f(raw[0].get("value"))
    if isinstance(raw, dict):
        return _f(raw.get("value"))
    return None


def fetch_activity(wallet: str, limit: int = 80) -> list[dict]:
    raw = _get("activity", {"user": wallet, "limit": limit})
    if not isinstance(raw, list):
        return []
    rows = []
    for a in raw:
        ts = int(a.get("timestamp") or 0)
        typ = str(a.get("type", "")).upper()
        side = str(a.get("side", "")).upper()
        usdc = _f(a.get("usdcSize")) or 0.0
        price = _f(a.get("price"))
        rows.append(
            {
                "ts": ts,
                "ts_iso": _iso(ts),
                "type": typ,
                "side": side,
                "outcome": a.get("outcome", ""),
                "title": a.get("title") or a.get("slug", ""),
                "slug": a.get("slug", ""),
                "price": price,
                "price_cents": round(price * 100) if price is not None else None,
                "size": _f(a.get("size")),
                "usdc": round(usdc, 4),
                "tx": a.get("transactionHash", ""),
            }
        )
    rows.sort(key=lambda x: x["ts"], reverse=True)
    return rows


def summarize_activity(activity: list[dict]) -> dict:
    """Rough session stats from public activity feed."""
    buys = sells = redeems = 0.0
    trade_count = redeem_count = 0
    for a in activity:
        u = float(a.get("usdc") or 0)
        if a.get("type") == "TRADE":
            if a.get("side") == "BUY":
                buys += u
                trade_count += 1
            elif a.get("side") == "SELL":
                sells += u
                trade_count += 1
        elif a.get("type") == "REDEEM" and u > 0:
            redeems += u
            redeem_count += 1
    # Net USDC flow from listed activity (not full lifetime PnL).
    net_flow = round(redeems + sells - buys, 4)
    return {
        "buy_usdc": round(buys, 2),
        "sell_usdc": round(sells, 2),
        "redeem_usdc": round(redeems, 2),
        "net_flow_usdc": net_flow,
        "trade_events": trade_count,
        "redeem_events": redeem_count,
    }


def group_trades_for_pnl(activity: list[dict]) -> list[dict]:
    """Group BUY/SELL/REDEEM by market slug for per-market PnL estimate."""
    by_slug: dict[str, dict] = {}
    for a in sorted(activity, key=lambda x: x["ts"]):
        slug = a.get("slug") or "unknown"
        g = by_slug.setdefault(
            slug,
            {
                "slug": slug,
                "title": a.get("title", slug),
                "spent": 0.0,
                "received": 0.0,
                "last_ts": a["ts"],
                "last_action": "",
                "outcome": a.get("outcome", ""),
            },
        )
        g["title"] = a.get("title") or g["title"]
        g["last_ts"] = a["ts"]
        u = float(a.get("usdc") or 0)
        if a.get("type") == "TRADE" and a.get("side") == "BUY":
            g["spent"] += u
            g["last_action"] = f"BUY {a.get('outcome', '')} @ {a.get('price_cents', '?')}¢"
            g["outcome"] = a.get("outcome") or g["outcome"]
        elif a.get("type") == "TRADE" and a.get("side") == "SELL":
            g["received"] += u
            g["last_action"] = f"SELL {a.get('outcome', '')}"
        elif a.get("type") == "REDEEM" and u > 0:
            g["received"] += u
            g["last_action"] = "REDEEM"
    rows = []
    for g in by_slug.values():
        if g["spent"] <= 0 and g["received"] <= 0:
            continue
        pnl = round(g["received"] - g["spent"], 4)
        rows.append(
            {
                **g,
                "spent": round(g["spent"], 2),
                "received": round(g["received"], 2),
                "pnl_usdc": pnl,
                "last_ts_iso": _iso(g["last_ts"]),
            }
        )
    rows.sort(key=lambda x: x["last_ts"], reverse=True)
    return rows[:40]


def fetch_trader_snapshot() -> dict | None:
    pushed = _trader_push.get("data")
    if pushed and time.time() - float(_trader_push.get("ts") or 0) < 120:
        return pushed if isinstance(pushed, dict) else None

    url = os.environ.get("POLY_TRADER_SNAPSHOT_URL", "").strip()
    if not url:
        return None
    try:
        r = requests.get(url, timeout=5)
        if r.status_code == 200:
            data = r.json()
            return data if isinstance(data, dict) else None
    except Exception as e:
        log.debug("trader snapshot fetch failed: %s", e)
    return None


def fetch_polygon_usdc(wallet: str) -> float | None:
    """On-chain USDC.e (often 0 for Polymarket proxy — trading balance is on CLOB)."""
    try:
        addr = wallet.lower().replace("0x", "")
        data = "0x70a08231" + ("0" * 24) + addr
        r = requests.post(
            POLYGON_RPC,
            json={
                "jsonrpc": "2.0",
                "method": "eth_call",
                "params": [
                    {"to": USDC_POLYGON, "data": data},
                    "latest",
                ],
                "id": 1,
            },
            timeout=8,
        )
        if r.status_code != 200:
            return None
        hex_val = r.json().get("result", "0x0")
        return int(hex_val, 16) / 1_000_000
    except Exception:
        return None


def build_portfolio_payload() -> dict:
    wallet = wallet_address()
    if not wallet:
        return {
            "enabled": False,
            "message": "Set POLY_WALLET_ADDRESS on the server to show Polymarket portfolio.",
        }

    now = time.time()
    if _cache["payload"] and now - float(_cache["ts"]) < CACHE_TTL_S:
        return _cache["payload"]

    positions = fetch_positions(wallet)
    activity = fetch_activity(wallet)
    stats = summarize_activity(activity)
    trade_groups = group_trades_for_pnl(activity)
    portfolio_value = fetch_portfolio_value(wallet)
    snapshot = fetch_trader_snapshot() or {}
    clob_cash = _f(snapshot.get("collateral_usdc"))
    onchain_usdc = fetch_polygon_usdc(wallet)

    open_pnl = sum(float(p.get("cash_pnl") or 0) for p in positions)
    payload = {
        "enabled": True,
        "wallet": wallet,
        "wallet_short": f"{wallet[:6]}…{wallet[-4:]}",
        "profile_url": f"https://polymarket.com/profile/{wallet}",
        "updated_at": _iso(int(now)),
        "cash": {
            "clob_usdc": clob_cash,
            "onchain_usdc": onchain_usdc,
            "source": "trader_snapshot" if clob_cash is not None else "unavailable",
        },
        "portfolio_value_usdc": portfolio_value,
        "open_positions_count": len(positions),
        "open_cash_pnl_usdc": round(open_pnl, 2),
        "positions": positions,
        "activity": activity,
        "activity_stats": stats,
        "trade_pnl": trade_groups,
        "trader_snapshot": {
            "open_bot_trades": snapshot.get("open_trades", []),
            "last_trade": snapshot.get("last_trade"),
            "ts": snapshot.get("ts"),
        },
    }
    _cache["ts"] = now
    _cache["payload"] = payload
    return payload


def _f(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _iso(ts: int) -> str:
    if not ts:
        return ""
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
