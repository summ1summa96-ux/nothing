#!/usr/bin/env python3
"""BTC AI → Polymarket 5m auto-trader (paper or live).

Polls the hosted predictor at second ~90 each 5m candle.
Default: paper trade (no orders). Use --live only with credentials on the host.

Credentials (never commit):
  trading/polymarket_api.json  or env POLY_API_KEY, POLY_SECRET, POLY_PASSPHRASE
  trading/trading_wallet.json  or env POLY_WALLET_ADDRESS, POLY_PRIVATE_KEY
"""
from __future__ import annotations

import argparse
import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

# --- configuration (env overrides) ---
PREDICTOR_URL = os.environ.get(
    "PREDICTOR_URL", "https://btc-predictor-dharanidharan.fly.dev"
).strip().rstrip("/")
PREDICTOR_URL_FALLBACK = os.environ.get("PREDICTOR_URL_FALLBACK", "").strip().rstrip("/").rstrip("/")
MIN_CONFIDENCE = float(os.environ.get("MIN_CONFIDENCE", "0.90"))
MAX_EDGE_PRICE = float(os.environ.get("MAX_EDGE_PRICE", "0.75"))
# First buy and re-buy both require ask in [MIN_ENTRY, MAX] (default 65¢–76¢).
MIN_ENTRY_EDGE_PRICE = float(
    os.environ.get("MIN_ENTRY_EDGE_PRICE", os.environ.get("REENTRY_MIN_EDGE_PRICE", "0.65"))
)
TRADE_SIZE_USDC = float(os.environ.get("TRADE_SIZE_USDC", "2.00"))
# Halt all new buys (entries + re-entries) when wallet capital falls below this.
MIN_TRADING_CAPITAL_USDC = float(os.environ.get("MIN_TRADING_CAPITAL_USDC", "1.00"))
REENTRY_MAX_EDGE_PRICE = float(os.environ.get("REENTRY_MAX_EDGE_PRICE", "0.75"))
REENTRY_MIN_EDGE_PRICE = float(os.environ.get("REENTRY_MIN_EDGE_PRICE", "0.65"))
REENTRY_POLL_INTERVAL = float(os.environ.get("REENTRY_POLL_INTERVAL", "0.05"))
MAX_TRADES_PER_CANDLE = int(os.environ.get("MAX_TRADES_PER_CANDLE", "3"))
# New entries on a different candle are allowed while an older OPEN leg is still exiting.
MAX_CONCURRENT_OPEN_LEGS = int(os.environ.get("MAX_CONCURRENT_OPEN_LEGS", "2"))
REENTRY_AFTER_STOP_ENABLED = os.environ.get("REENTRY_AFTER_STOP_ENABLED", "1").strip() not in (
    "0",
    "false",
    "no",
)
STOP_LOSS_PRICE = float(os.environ.get("STOP_LOSS_PRICE", "0.55"))
STOP_LOSS_ENABLED = os.environ.get("STOP_LOSS_ENABLED", "1").strip() not in (
    "0",
    "false",
    "no",
)
STOP_LOSS_POLL = float(os.environ.get("STOP_LOSS_POLL", "0.02"))
# Trigger stop this many cents BEFORE STOP_LOSS_PRICE to catch fast drops (sell ~55¢ not 22¢).
STOP_LOSS_ANTICIPATE = float(os.environ.get("STOP_LOSS_ANTICIPATE", "0.03"))
# Anti-whipsaw: a price in the anticipate zone (55¢–58¢) must PERSIST this long before we
# sell, so a single-tick wick that instantly recovers does not cut a winner. A touch of the
# real 55¢ stop still sells immediately (see at_hard_stop below).
STOP_LOSS_CONFIRM_SEC = float(os.environ.get("STOP_LOSS_CONFIRM_SEC", "0.6"))
# TRUTH GATE: decide winner-vs-loser from the live BTC price vs the candle's OPEN price,
# not the noisy Polymarket edge. If BTC is on our bet's side, an edge dip to 55¢ is just
# market noise → HOLD to resolution (profit). Only cash out at 55¢ when BTC is actually
# against us (a real loss). Set USE=0 to fall back to pure edge-based stops.
STOP_LOSS_USE_BTC_TRUTH = os.environ.get("STOP_LOSS_USE_BTC_TRUTH", "1").strip() not in (
    "0",
    "false",
    "no",
)
# Ignore live BTC if the quote is older than this (ms) — then fall back to edge-only stop.
BTC_PRICE_MAX_AGE_MS = float(os.environ.get("BTC_PRICE_MAX_AGE_MS", "8000"))
# Loss cap: if BTC is on the LOSING side this late into the candle, cash out at market even
# if the edge has not fallen to 55¢ yet — never hold a losing bet to a full $0 at resolution.
STOP_LOSS_LOSER_EXIT_SEC = float(os.environ.get("STOP_LOSS_LOSER_EXIT_SEC", "240"))
# BTC must be this many USD on our side to count as "winning" (avoids coin-flip flapping
# right at the open price). 0 = pure sign of (live − open).
BTC_WIN_MARGIN_USD = float(os.environ.get("BTC_WIN_MARGIN_USD", "0"))
# Also exit if bid drops this much from entry (71¢ entry → exit ~55¢).
STOP_LOSS_MAX_DROP_FROM_ENTRY = float(os.environ.get("STOP_LOSS_MAX_DROP_FROM_ENTRY", "0.16"))
STOP_BOOK_TIMEOUT = float(os.environ.get("STOP_BOOK_TIMEOUT", "0.25"))
PREDICTOR_STATUS_CACHE_SEC = float(os.environ.get("PREDICTOR_STATUS_CACHE_SEC", "1.0"))
STOP_DASHBOARD_PUSH_SEC = float(os.environ.get("STOP_DASHBOARD_PUSH_SEC", "15"))
# Cash out when Polymarket UI mid OR sellable bid is at/below STOP_LOSS_PRICE (default 55¢).
STOP_LOSS_USE_UI_MID = os.environ.get("STOP_LOSS_USE_UI_MID", "1").strip() not in (
    "0",
    "false",
    "no",
)
STOP_LOSS_USE_BID = os.environ.get("STOP_LOSS_USE_BID", "1").strip() not in (
    "0",
    "false",
    "no",
)
# Never FOK-sell below this on stop (except mandatory last-N-s book collapse).
STOP_LOSS_MIN_SELL_PRICE = float(os.environ.get("STOP_LOSS_MIN_SELL_PRICE", "0.50"))
STOP_LOSS_SLIP_TICKS = tuple(
    float(x)
    for x in os.environ.get("STOP_LOSS_SLIP_TICKS", "0.03,0.06,0.10,0.15").split(",")
)
QUICK_EXEC_RETRIES = int(
    os.environ.get(
        "QUICK_EXEC_RETRIES",
        os.environ.get("STOP_LOSS_SELL_RETRIES", "3"),
    )
)
QUICK_EXEC_RETRY_DELAY = float(os.environ.get("QUICK_EXEC_RETRY_DELAY", "0.05"))
QUICK_EXEC_SLIP_TICKS = tuple(
    float(x)
    for x in os.environ.get("QUICK_EXEC_SLIP_TICKS", "0.01,0.02,0.04").split(",")
)
POSITION_WATCH_LOG_SEC = int(os.environ.get("POSITION_WATCH_LOG_SEC", "15"))
# WIN = PROFIT: a position that never hit the 55¢ stop is a winner — hold it through
# resolution so correct calls pay the full $1.00/share (redeemed), instead of being
# force-sold at the candle-end market price (~75¢ = no profit). Losers still cash out
# at the 55¢ stop during the candle.
HOLD_WINNERS_TO_RESOLUTION = os.environ.get(
    "HOLD_WINNERS_TO_RESOLUTION", "1"
).strip() not in ("0", "false", "no")
# Abort a soft stop FOK when REST bid recovers above this (phantom wick in 55¢–58¢ zone).
STOP_SELL_ABORT_ABOVE = float(os.environ.get("STOP_SELL_ABORT_ABOVE", "0.60"))
WALLET_ADOPT_INTERVAL_SEC = float(os.environ.get("WALLET_ADOPT_INTERVAL_SEC", "0.5"))
WALLET_SCAN_CANDLES = int(os.environ.get("WALLET_SCAN_CANDLES", "4"))
TRADER_DASHBOARD_TIMEOUT = float(os.environ.get("TRADER_DASHBOARD_TIMEOUT", "4"))
REDEEM_EVERY_N = int(os.environ.get("REDEEM_EVERY_N", "2"))
REDEEM_INTERVAL_SEC = int(os.environ.get("REDEEM_INTERVAL_SEC", "300"))
REDEEM_ON_STARTUP = os.environ.get("REDEEM_ON_STARTUP", "1").strip() not in (
    "0",
    "false",
    "no",
)
REDEEM_WHEN_LOW_BALANCE = os.environ.get("REDEEM_WHEN_LOW_BALANCE", "1").strip() not in (
    "0",
    "false",
    "no",
)
# CLOB balance-allowance is rate-limited; cache to avoid Cloudflare 429 on fast polls.
BALANCE_CACHE_SEC = float(os.environ.get("BALANCE_CACHE_SEC", "45"))
# CLOB balance API lags after BUY — never mark wallet-flat during this window.
POST_BUY_BALANCE_GRACE_SEC = float(os.environ.get("POST_BUY_BALANCE_GRACE_SEC", "60"))
WALLET_FLAT_CONFIRM_POLLS = int(os.environ.get("WALLET_FLAT_CONFIRM_POLLS", "5"))
_STATE_LOCK = threading.RLock()
WALLET_SYNC_INTERVAL_SEC = float(os.environ.get("WALLET_SYNC_INTERVAL_SEC", "90"))
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "0.25"))
SIGNAL_SEC_MIN = int(os.environ.get("SIGNAL_SEC_MIN", "90"))
SIGNAL_SEC_MAX = int(os.environ.get("SIGNAL_SEC_MAX", "120"))
# After conf ≥ MIN_CONFIDENCE, keep polling CLOB ask until this second (full candle hunt).
PRICE_HUNT_UNTIL_SEC = int(os.environ.get("PRICE_HUNT_UNTIL_SEC", "285"))
# Arm / hunt first entry through this second (not just the 90–120s signal window).
ENTRY_ARM_UNTIL_SEC = int(
    os.environ.get("ENTRY_ARM_UNTIL_SEC", str(PRICE_HUNT_UNTIL_SEC))
)
ARMED_POLL_INTERVAL = float(os.environ.get("ARMED_POLL_INTERVAL", "0.1"))
FORCE_EXIT_LAST_SEC = int(os.environ.get("FORCE_EXIT_LAST_SEC", "3"))
CANDLE_LENGTH_SEC = int(os.environ.get("CANDLE_LENGTH_SEC", "300"))
_DEFAULT_MANDATORY_EXIT = CANDLE_LENGTH_SEC - FORCE_EXIT_LAST_SEC
PAPER_FORCE_EXIT_SEC = int(
    os.environ.get("PAPER_FORCE_EXIT_SEC", str(_DEFAULT_MANDATORY_EXIT))
)
# Re-entry hunt can run slightly longer than first-entry hunt (paper uses 297s force exit).
REENTRY_HUNT_UNTIL_SEC = int(
    os.environ.get("REENTRY_HUNT_UNTIL_SEC", str(PAPER_FORCE_EXIT_SEC))
)
# Before Rule-A window: adopt any wallet fill we failed to track as OPEN (avoids full $1 loss).
MANDATORY_PRE_ADOPT_SEC = int(
    os.environ.get("MANDATORY_PRE_ADOPT_SEC", str(max(0, PAPER_FORCE_EXIT_SEC - 30)))
)
# Keep retrying mandatory sells briefly after the 5m book closes (CLOB lag).
POST_CANDLE_SELL_GRACE_SEC = int(os.environ.get("POST_CANDLE_SELL_GRACE_SEC", "90"))
# Invalidate balance cache this many seconds before Rule-A (avoid stale 0 → missed cash-out).
BALANCE_CACHE_EXIT_FLUSH_SEC = int(
    os.environ.get(
        "BALANCE_CACHE_EXIT_FLUSH_SEC",
        str(max(0, PAPER_FORCE_EXIT_SEC - 10)),
    )
)

TRADING_DIR = Path(__file__).resolve().parent
import sys

if str(TRADING_DIR) not in sys.path:
    sys.path.insert(0, str(TRADING_DIR))
API_CREDS_PATH = Path(os.environ.get("POLY_API_CREDS_PATH", TRADING_DIR / "polymarket_api.json"))
WALLET_PATH = Path(os.environ.get("POLY_WALLET_PATH", TRADING_DIR / "trading_wallet.json"))
STATE_FILE = Path(os.environ.get("TRADER_STATE_FILE", TRADING_DIR / "ai_trader_state.json"))

GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"
# Real-time CLOB order book over WebSocket — perceive over WS, act over REST FOK.
# Removes per-quote HTTP round-trips so buy/cash-out/retrade see the live book instantly.
CLOB_WS_URL = os.environ.get(
    "CLOB_WS_URL", "wss://ws-subscriptions-clob.polymarket.com/ws/market"
)
CLOB_WS_ENABLED = os.environ.get("CLOB_WS_ENABLED", "1").strip() not in (
    "0",
    "false",
    "no",
)
# WS quote is trusted only if fresher than this; otherwise fall back to REST.
CLOB_WS_STALE_SEC = float(os.environ.get("CLOB_WS_STALE_SEC", "2.5"))
# Drop a token's WS subscription if nothing read it for this long (keeps the set small).
CLOB_WS_IDLE_DROP_SEC = float(os.environ.get("CLOB_WS_IDLE_DROP_SEC", "180"))

# Set POLY_WALLET_ADDRESS in paper mode to preview redeemable positions
POLY_WALLET_ADDRESS = os.environ.get("POLY_WALLET_ADDRESS", "")
PAPER_STARTING_CAPITAL = float(os.environ.get("PAPER_CAPITAL_USDC", "100.00"))
PAPER_SCALP_PUSH_URL = os.environ.get("PAPER_SCALP_PUSH_URL", "").strip()
PAPER_SCALP_PUSH_SECRET = os.environ.get(
    "PAPER_SCALP_PUSH_SECRET",
    os.environ.get("TRADER_SNAPSHOT_SECRET", ""),
).strip()
BOOK_HTTP_TIMEOUT = float(os.environ.get("BOOK_HTTP_TIMEOUT", "1.2"))
MID_HTTP_TIMEOUT = float(os.environ.get("MID_HTTP_TIMEOUT", "1.0"))
# Buys MUST use a fresh REST book (never WS) — stale WS caused 4¢/31¢ sweep fills.
ENTRY_REST_ONLY = os.environ.get("ENTRY_REST_ONLY", "1").strip() not in ("0", "false", "no")
ENTRY_ASK_STABLE_MAX_DRIFT = float(os.environ.get("ENTRY_ASK_STABLE_MAX_DRIFT", "0.05"))
ENTRY_ASK_VALIDATE_GAP_SEC = float(os.environ.get("ENTRY_ASK_VALIDATE_GAP_SEC", "0.03"))
# Exits use the same REST-first FOK-market pattern as entry (never WS-only for sells).
EXIT_REST_ONLY = os.environ.get("EXIT_REST_ONLY", "1").strip() not in ("0", "false", "no")
EXIT_BID_STABLE_MAX_DRIFT = float(os.environ.get("EXIT_BID_STABLE_MAX_DRIFT", "0.03"))
MANDATORY_SELL_RETRIES = int(os.environ.get("MANDATORY_SELL_RETRIES", "16"))
# Retry CLOB trade history until the true fill price is known (never trust quoted ask).
ENTRY_FILL_VERIFY_SEC = float(os.environ.get("ENTRY_FILL_VERIFY_SEC", "3.0"))
# Pause re-entry hunting after an emergency sell so stale quotes cannot flip-flop buy/sell.
EMERGENCY_ENTRY_COOLDOWN_SEC = float(os.environ.get("EMERGENCY_ENTRY_COOLDOWN_SEC", "15"))


def log(msg: str, level: str = "INFO") -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    print(f"[{ts}] [{level}] {msg}", flush=True)


def log_trade(msg: str) -> None:
    log(msg, "TRADE")


def log_signal(msg: str) -> None:
    log(msg, "SIGNAL")


def log_error(msg: str) -> None:
    log(msg, "ERROR")


DEFAULT_STATE: dict = {
    "trades": [],
    "paper_trades": [],
    "total_trades": 0,
    "wins": 0,
    "losses": 0,
    "total_pnl": 0.0,
    "traded_candles": [],
    "pending_positions": [],
    "trades_since_redeem": 0,
    "last_redeem_at": None,
    "total_redeemed_conditions": 0,
    "candle_trade_counts": {},
    "reentry_ready": {},
    "entry_hunt": {},
    "candle_5m_edge": {},
    "candle_5m_edge_history": [],
}


def normalize_state(state: dict | None) -> dict:
    """Repair partial/corrupt state files so live trades and stop-loss always work."""
    out = dict(DEFAULT_STATE)
    if state:
        out.update(state)
        for key, val in DEFAULT_STATE.items():
            if key not in out:
                out[key] = val
    if not isinstance(out.get("trades"), list):
        out["trades"] = []
    if not isinstance(out.get("traded_candles"), list):
        out["traded_candles"] = []
    if not isinstance(out.get("candle_trade_counts"), dict):
        out["candle_trade_counts"] = {}
    if not isinstance(out.get("reentry_ready"), dict):
        out["reentry_ready"] = {}
    if not isinstance(out.get("entry_hunt"), dict):
        out["entry_hunt"] = {}
    if not isinstance(out.get("candle_5m_edge"), dict):
        out["candle_5m_edge"] = out.pop("candle_edge_watch", {}) or {}
    if not isinstance(out.get("candle_5m_edge_history"), list):
        out["candle_5m_edge_history"] = out.pop("candle_edge_history", []) or []
    for field in ("total_trades", "wins", "losses"):
        if out.get(field) is None:
            out[field] = 0
    if out.get("total_pnl") is None:
        out["total_pnl"] = 0.0
    for trade in out.get("trades") or []:
        if trade.get("token_id") is not None:
            trade["token_id"] = str(trade["token_id"]).strip()
    return out


def load_state() -> dict:
    with _STATE_LOCK:
        if STATE_FILE.exists():
            try:
                with STATE_FILE.open() as f:
                    return normalize_state(json.load(f))
            except (json.JSONDecodeError, OSError) as e:
                log_error(f"State file corrupt, resetting schema: {e}")
        return normalize_state(None)


def save_state(state: dict) -> None:
    with _STATE_LOCK:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        clean = normalize_state(state)
        tmp = STATE_FILE.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump(clean, f, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(STATE_FILE)


_PREDICTOR_STATUS_CACHE: tuple[float, dict] | None = None
_PREDICTOR_HTTP_SESSION: requests.Session | None = None
_PREDICTOR_HTTP_FAIL_AT = 0.0


def _predictor_base_urls() -> list[str]:
    urls: list[str] = []
    for raw in (PREDICTOR_URL, PREDICTOR_URL_FALLBACK):
        u = (raw or "").strip().rstrip("/")
        if u and u not in urls:
            urls.append(u)
    return urls


def _predictor_http_session() -> requests.Session:
    global _PREDICTOR_HTTP_SESSION
    if _PREDICTOR_HTTP_SESSION is None:
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry

        sess = requests.Session()
        retry = Retry(
            total=2,
            connect=2,
            read=2,
            backoff_factor=0.15,
            status_forcelist=(502, 503, 504),
            allowed_methods=frozenset(["GET", "POST"]),
        )
        adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
        sess.mount("http://", adapter)
        sess.mount("https://", adapter)
        _PREDICTOR_HTTP_SESSION = sess
    return _PREDICTOR_HTTP_SESSION


def _predictor_http_get(
    path: str, *, timeout: float | None = None
) -> requests.Response | None:
    """GET predictor API — tries primary URL then fallback; Connection: close avoids SSL EOF."""
    global _PREDICTOR_HTTP_FAIL_AT
    if timeout is None:
        timeout = float(os.environ.get("PREDICTOR_HTTP_TIMEOUT", "8"))
    headers = {"Connection": "close"}
    sess = _predictor_http_session()
    last_err: Exception | None = None
    for base in _predictor_base_urls():
        try:
            return sess.get(f"{base}{path}", timeout=timeout, headers=headers)
        except Exception as e:
            last_err = e
            continue
    now = time.time()
    if last_err is not None and now - _PREDICTOR_HTTP_FAIL_AT >= 15:
        _PREDICTOR_HTTP_FAIL_AT = now
        log_error(f"Predictor HTTP {path} failed on all URLs: {last_err}")
    return None


def get_predictor_status() -> dict | None:
    r = _predictor_http_get("/api/status")
    if r is not None and r.status_code == 200:
        return r.json()
    return None


_PREDICTION_CACHE: dict[int, tuple[float, dict | None]] = {}
PREDICTION_CACHE_SEC = float(os.environ.get("PREDICTION_CACHE_SEC", "2.0"))
PREDICTION_HIST_CACHE_SEC = float(os.environ.get("PREDICTION_HIST_CACHE_SEC", "120"))
# Polymarket market (token IDs, condition_id, slug) is STATIC per candle — cache it so the
# hunt loop never blocks on the Gamma API while watching the 65¢-75¢ entry window.
_MARKET_CACHE: dict[str, tuple[float, dict | None]] = {}
MARKET_CACHE_SEC = float(os.environ.get("MARKET_CACHE_SEC", "120"))


def get_prediction(candle_open_ms: int) -> dict | None:
    """Predictor row for a candle. Cached so hot loops don't hammer the predictor API."""
    cid = int(candle_open_ms or 0)
    now = time.time()
    ent = _PREDICTION_CACHE.get(cid)
    cache_sec = PREDICTION_CACHE_SEC
    live_cid = int((_PREDICTOR_STATUS_CACHE or (0, {}))[1].get("current_candle_open_ms", 0) or 0)
    if live_cid and cid != live_cid:
        cache_sec = max(cache_sec, PREDICTION_HIST_CACHE_SEC)
    if ent is not None and now - ent[0] < cache_sec:
        return ent[1]
    r = _predictor_http_get(f"/api/prediction/{candle_open_ms}", timeout=5)
    if r is not None and r.status_code == 200:
        data = r.json() or None
        _PREDICTION_CACHE[cid] = (now, data)
        return data
    if ent is not None:
        return ent[1]
    return None


def candle_slug(candle_open_ms: int) -> str:
    """Align Polymarket slug with predictor candle bucket (seconds)."""
    return f"btc-updown-5m-{candle_open_ms // 1000}"


class ClobBookFeed:
    """Live CLOB order book via WebSocket — instant best bid/ask with no REST polling lag.

    Perceive over WS, act over REST FOK. Filters/algorithms are unchanged; they just read
    fresher quotes. Any failure falls back transparently to REST in PolymarketPublic.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # token_id -> {"bids": {price: size}, "asks": {price: size}, "ts": float}
        self._books: dict[str, dict] = {}
        self._want: set[str] = set()
        self._subscribed: frozenset[str] = frozenset()
        self._last_access: dict[str, float] = {}
        self._ws = None
        self._thread: threading.Thread | None = None
        self._reconnect = threading.Event()
        self._started = False
        self._last_msg_at = 0.0

    def start(self) -> None:
        if self._started or not CLOB_WS_ENABLED:
            return
        try:
            import websocket  # noqa: F401  (websocket-client)
        except Exception as e:  # pragma: no cover - import guard
            log_error(f"CLOB WS disabled (websocket-client missing): {e}")
            return
        self._started = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="clob-book-ws"
        )
        self._thread.start()
        log_trade("CLOB book WS feed started (perceive over WS, act over REST)")

    def _note_interest(self, token_id: str) -> None:
        if not token_id:
            return
        now = time.time()
        with self._lock:
            self._last_access[token_id] = now
            if token_id not in self._want:
                self._want.add(token_id)
                self._reconnect.set()

    def _prune(self) -> None:
        now = time.time()
        with self._lock:
            drop = [
                t
                for t, ts in self._last_access.items()
                if now - ts > CLOB_WS_IDLE_DROP_SEC
            ]
            for t in drop:
                self._want.discard(t)
                self._last_access.pop(t, None)
                self._books.pop(t, None)
            if drop:
                self._reconnect.set()

    def best_bid_ask(
        self, token_id: str
    ) -> tuple[float | None, float | None, float | None]:
        """Return (best_bid, best_ask, age_sec) from the live book, or (None, None, None)."""
        if not CLOB_WS_ENABLED:
            return None, None, None
        self._note_interest(token_id)
        with self._lock:
            book = self._books.get(token_id)
            if not book:
                return None, None, None
            age = time.time() - book["ts"]
            if age > CLOB_WS_STALE_SEC:
                return None, None, age
            bids = book["bids"]
            asks = book["asks"]
            best_bid = max(bids) if bids else None
            best_ask = min(asks) if asks else None
        return best_bid, best_ask, age

    def _apply_book_snapshot(self, asset_id: str, bids: list, asks: list) -> None:
        bid_map = {
            float(b["price"]): float(b["size"])
            for b in bids
            if float(b.get("size", 0)) > 0
        }
        ask_map = {
            float(a["price"]): float(a["size"])
            for a in asks
            if float(a.get("size", 0)) > 0
        }
        with self._lock:
            self._books[asset_id] = {
                "bids": bid_map,
                "asks": ask_map,
                "ts": time.time(),
            }

    def _apply_price_change(self, asset_id: str, changes: list) -> None:
        with self._lock:
            book = self._books.get(asset_id)
            if book is None:
                book = {"bids": {}, "asks": {}, "ts": time.time()}
                self._books[asset_id] = book
            for ch in changes:
                try:
                    price = float(ch["price"])
                    size = float(ch.get("size", 0))
                except (KeyError, TypeError, ValueError):
                    continue
                side = str(ch.get("side", "")).upper()
                book_side = book["bids"] if side in ("BUY", "BID") else book["asks"]
                if size <= 0:
                    book_side.pop(price, None)
                else:
                    book_side[price] = size
            book["ts"] = time.time()

    def _on_message(self, raw: str) -> None:
        self._last_msg_at = time.time()
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return
        events = data if isinstance(data, list) else [data]
        for ev in events:
            if not isinstance(ev, dict):
                continue
            etype = ev.get("event_type") or ev.get("type")
            asset_id = ev.get("asset_id") or ev.get("assetId")
            if not asset_id:
                continue
            if etype == "book":
                self._apply_book_snapshot(
                    asset_id, ev.get("bids") or [], ev.get("asks") or []
                )
            elif etype == "price_change":
                changes = ev.get("changes")
                if changes is None and ev.get("price") is not None:
                    changes = [ev]
                self._apply_price_change(asset_id, changes or [])

    def _run(self) -> None:
        import websocket

        while True:
            try:
                with self._lock:
                    tokens = sorted(self._want)
                    self._subscribed = frozenset(tokens)
                if not tokens:
                    self._reconnect.wait(timeout=2.0)
                    self._reconnect.clear()
                    self._prune()
                    continue

                self._reconnect.clear()
                ws = websocket.create_connection(
                    CLOB_WS_URL, timeout=10, enable_multithread=True
                )
                self._ws = ws
                ws.send(json.dumps({"assets_ids": tokens, "type": "market"}))
                ws.settimeout(1.0)
                last_ping = time.time()
                while True:
                    # Re-subscribe when the desired token set changes (new candle / new leg).
                    with self._lock:
                        if frozenset(self._want) != self._subscribed:
                            break
                    try:
                        msg = ws.recv()
                        if msg:
                            self._on_message(msg)
                    except websocket.WebSocketTimeoutException:
                        pass
                    except Exception:
                        break
                    now = time.time()
                    if now - last_ping >= 20:
                        try:
                            ws.ping()
                        except Exception:
                            break
                        last_ping = now
                    self._prune()
                try:
                    ws.close()
                except Exception:
                    pass
                self._ws = None
            except Exception as e:
                log_error(f"CLOB WS reconnect ({e}); retrying")
                time.sleep(1.0)


_BOOK_FEED: ClobBookFeed | None = None


def get_book_feed() -> ClobBookFeed:
    global _BOOK_FEED
    if _BOOK_FEED is None:
        _BOOK_FEED = ClobBookFeed()
        _BOOK_FEED.start()
    return _BOOK_FEED


class PolymarketPublic:
    """Read-only Gamma + CLOB (no wallet). Live book over WS, REST fallback."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self._feed = get_book_feed() if CLOB_WS_ENABLED else None

    def get_market_for_candle(self, candle_open_ms: int) -> dict | None:
        slug = candle_slug(candle_open_ms)
        now = time.time()
        ent = _MARKET_CACHE.get(slug)
        if ent is not None and now - ent[0] < MARKET_CACHE_SEC:
            return ent[1]
        try:
            r = self.session.get(
                f"{GAMMA_API}/events", params={"slug": slug}, timeout=8
            )
            if r.status_code == 200:
                events = r.json()
                if events:
                    _MARKET_CACHE[slug] = (now, events[0])
                    return events[0]
        except Exception as e:
            log_error(f"Market fetch failed ({slug}): {e}")
        if ent is not None:
            return ent[1]  # market id/tokens are static per candle; serve cached on error
        return None

    def get_market_prices(self, market: dict) -> tuple[float | None, float | None]:
        if not market or "markets" not in market:
            return None, None
        m = market["markets"][0]
        prices_raw = m.get("outcomePrices", '["0.5", "0.5"]')
        prices = json.loads(prices_raw) if isinstance(prices_raw, str) else prices_raw
        return float(prices[0]), float(prices[1])

    def get_market_meta(self, market: dict) -> dict:
        """conditionId + negRisk for redeem after resolution."""
        if not market or "markets" not in market:
            return {}
        m = market["markets"][0]
        return {
            "condition_id": m.get("conditionId"),
            "neg_risk": bool(m.get("negRisk") or market.get("negRisk")),
            "slug": market.get("slug", ""),
        }

    def get_token_ids(self, market: dict) -> tuple[str | None, str | None]:
        if not market or "markets" not in market:
            return None, None
        m = market["markets"][0]
        tokens_raw = m.get("clobTokenIds", "[]")
        tokens = json.loads(tokens_raw) if isinstance(tokens_raw, str) else tokens_raw
        if len(tokens) >= 2:
            return tokens[0], tokens[1]
        return None, None

    def get_display_mid(self, token_id: str) -> float | None:
        """Polymarket UI price (midpoint of bid/ask) — e.g. 'Up 66¢' on the app."""
        if self._feed is not None:
            bid, ask, _ = self._feed.best_bid_ask(token_id)
            if bid is not None and ask is not None:
                return (bid + ask) / 2
        try:
            r = self.session.get(
                f"{CLOB_API}/midpoint", params={"token_id": token_id}, timeout=MID_HTTP_TIMEOUT
            )
            if r.status_code == 200:
                m = r.json().get("mid")
                if m is not None:
                    return float(m)
        except Exception:
            pass
        return None

    def get_best_quotes(self, token_id: str, *, timeout: float | None = None) -> tuple[float | None, float | None]:
        """Best bid/ask — live WS book first (no lag), REST fallback for freshness.

        A WS quote older than CLOB_WS_STALE_SEC is NOT trusted: a stale book showing an
        old ask (e.g. 72¢ before the side crashed to 31¢) would otherwise pass the entry
        band check and let a market buy sweep cheap liquidity far below the 65¢ floor.
        """
        if self._feed is not None:
            bid, ask, age = self._feed.best_bid_ask(token_id)
            if (
                age is not None
                and age <= CLOB_WS_STALE_SEC
                and (bid is not None or ask is not None)
            ):
                return bid, ask
        tmo = BOOK_HTTP_TIMEOUT if timeout is None else timeout
        try:
            r = self.session.get(
                f"{CLOB_API}/book", params={"token_id": token_id}, timeout=tmo
            )
            if r.status_code != 200:
                return None, None
            book = r.json()
            bids = book.get("bids") or []
            asks = book.get("asks") or []
            best_bid = max(float(b["price"]) for b in bids) if bids else None
            best_ask = min(float(a["price"]) for a in asks) if asks else None
            return best_bid, best_ask
        except Exception:
            return None, None

    def clob_book_closed(self, token_id: str, *, timeout: float | None = None) -> bool:
        """True when the 5m market book is gone (post-close / resolved)."""
        tid = str(token_id or "").strip()
        if not tid:
            return True
        tmo = BOOK_HTTP_TIMEOUT if timeout is None else timeout
        try:
            r = self.session.get(
                f"{CLOB_API}/book", params={"token_id": tid}, timeout=tmo
            )
            if r.status_code in (404, 410):
                return True
            if r.status_code != 200:
                return False
            body = r.json()
            err = str(body.get("error") or "").lower()
            if "no orderbook" in err or "invalid token" in err:
                return True
            return False
        except Exception:
            return False

    def get_rest_best_quotes(
        self, token_id: str, *, timeout: float | None = None
    ) -> tuple[float | None, float | None]:
        """Best bid/ask from REST only — used for entry (never trust WS for buys)."""
        tid = str(token_id or "").strip()
        if not tid or self.clob_book_closed(tid, timeout=timeout):
            return None, None
        tmo = BOOK_HTTP_TIMEOUT if timeout is None else timeout
        try:
            r = self.session.get(
                f"{CLOB_API}/book", params={"token_id": tid}, timeout=tmo
            )
            if r.status_code != 200:
                return None, None
            book = r.json()
            err = str(book.get("error") or "").lower()
            if err:
                return None, None
            bids = book.get("bids") or []
            asks = book.get("asks") or []
            best_bid = max(float(b["price"]) for b in bids) if bids else None
            best_ask = min(float(a["price"]) for a in asks) if asks else None
            return best_bid, best_ask
        except Exception:
            return None, None

    def rest_ask_levels(
        self, token_id: str, *, timeout: float | None = None
    ) -> list[tuple[float, float]]:
        """Sorted (price, size) ask levels from REST — used to block FOK sweep traps."""
        tmo = BOOK_HTTP_TIMEOUT if timeout is None else timeout
        try:
            r = self.session.get(
                f"{CLOB_API}/book", params={"token_id": token_id}, timeout=tmo
            )
            if r.status_code != 200:
                return []
            asks = (r.json().get("asks") or [])
            levels: list[tuple[float, float]] = []
            for a in asks:
                try:
                    p = float(a["price"])
                    s = float(a["size"])
                except (KeyError, TypeError, ValueError):
                    continue
                if p > 0 and s > 0:
                    levels.append((p, s))
            levels.sort(key=lambda x: x[0])
            return levels
        except Exception:
            return []

    def entry_book_blocks_sweep(
        self, token_id: str, *, floor_ask: float, cap_ask: float
    ) -> bool:
        """True when the REST book is safe for a $1 FOK buy (no cheap asks below floor).

        A displayed best ask in the 65¢-75¢ band can still hide lower asks on the book.
        FOK buys sweep from the cheapest ask up to the limit price, which produced the
        repeated 31¢/35¢ fills when the quoted ask looked in-band.
        """
        levels = self.rest_ask_levels(token_id)
        if not levels:
            # Thin book: best-ask already passed get_validated_entry_ask; don't block on empty levels.
            return False
        lowest = levels[0][0]
        if lowest < floor_ask - 1e-9:
            log_error(
                f"Entry blocked: book has ask {PolymarketPublic.fmt_cents(lowest)} "
                f"below floor {PolymarketPublic.fmt_cents(floor_ask)} (FOK sweep trap)"
            )
            return True
        need = float(TRADE_SIZE_USDC)
        cum = 0.0
        worst_px = lowest
        for px, sz in levels:
            if px > cap_ask + 1e-9:
                break
            if px < floor_ask - 1e-9:
                log_error(
                    f"Entry blocked: book liquidity at {PolymarketPublic.fmt_cents(px)} "
                    f"below floor {PolymarketPublic.fmt_cents(floor_ask)}"
                )
                return True
            worst_px = px
            cum += px * sz
            if cum >= need - 1e-6:
                break
        else:
            return False
        if worst_px < floor_ask - 1e-9:
            log_error(
                f"Entry blocked: ${need:.2f} fill would sweep below "
                f"{PolymarketPublic.fmt_cents(floor_ask)}"
            )
            return True
        return False

    def get_validated_entry_ask(
        self, token_id: str, *, floor_ask: float, cap_ask: float
    ) -> float | None:
        """Two back-to-back REST reads; both must be in-band and stable (anti-stale/sweep)."""
        _, a1 = self.get_rest_best_quotes(token_id)
        if a1 is None or not _entry_price_in_band(a1, floor=floor_ask) or a1 > cap_ask:
            return None
        if self.entry_book_blocks_sweep(token_id, floor_ask=floor_ask, cap_ask=cap_ask):
            return None
        time.sleep(ENTRY_ASK_VALIDATE_GAP_SEC)
        _, a2 = self.get_rest_best_quotes(token_id)
        if a2 is None or not _entry_price_in_band(a2, floor=floor_ask) or a2 > cap_ask:
            return None
        if self.entry_book_blocks_sweep(token_id, floor_ask=floor_ask, cap_ask=cap_ask):
            return None
        if abs(a1 - a2) > ENTRY_ASK_STABLE_MAX_DRIFT:
            log_error(
                f"Entry ask unstable {PolymarketPublic.fmt_cents(a1)}→"
                f"{PolymarketPublic.fmt_cents(a2)} — skip buy"
            )
            return None
        return max(a1, a2)

    def get_validated_any_bid(self, token_id: str) -> float | None:
        """Two back-to-back REST bids; stable read for mandatory / sub-floor exits."""
        b1, _ = self.get_rest_best_quotes(token_id)
        if b1 is None or b1 < 0.01:
            return None
        time.sleep(0.05)
        b2, _ = self.get_rest_best_quotes(token_id)
        if b2 is None or b2 < 0.01:
            return None
        if abs(b1 - b2) > EXIT_BID_STABLE_MAX_DRIFT:
            log_error(
                f"Exit bid unstable {PolymarketPublic.fmt_cents(b1)}→"
                f"{PolymarketPublic.fmt_cents(b2)} — retry"
            )
            return None
        return min(b1, b2)

    def get_validated_stop_bid(
        self, token_id: str, *, floor_bid: float, cap_bid: float
    ) -> float | None:
        """Two fast REST bids ≥ floor (sell price clamped to 50¢–55¢ — mirror entry ask read)."""
        b1, _ = self.get_rest_best_quotes(token_id)
        if b1 is None or b1 < floor_bid:
            return None
        time.sleep(0.03)
        b2, _ = self.get_rest_best_quotes(token_id)
        if b2 is None or b2 < floor_bid:
            return None
        if abs(b1 - b2) > EXIT_BID_STABLE_MAX_DRIFT:
            log_error(
                f"Stop bid unstable {PolymarketPublic.fmt_cents(b1)}→"
                f"{PolymarketPublic.fmt_cents(b2)} — retry"
            )
            return None
        return min(b1, b2)

    def get_stop_quotes(self, token_id: str) -> tuple[float | None, float | None]:
        """Bid/ask for stop trigger — REST when EXIT_REST_ONLY (same book as FOK sell)."""
        if EXIT_REST_ONLY:
            return self.get_rest_best_quotes(token_id, timeout=STOP_BOOK_TIMEOUT)
        return self.get_best_quotes(token_id, timeout=STOP_BOOK_TIMEOUT)

    def get_position_edge_price(self, token_id: str) -> tuple[float | None, float | None, float | None]:
        """UI edge (midpoint), best bid (cash-out), best ask — for stop-loss vs Polymarket UI."""
        bid, ask = self.get_best_quotes(token_id)
        mid = self.get_display_mid(token_id)
        # Polymarket buttons track midpoint; stop triggers on that, not a wide-spread bid alone.
        edge = mid
        if edge is None:
            edge = bid
        elif bid is not None:
            edge = min(edge, bid)
        return edge, bid, ask

    def get_best_bid(self, token_id: str, *, timeout: float | None = None) -> float | None:
        """Highest bid — price you receive when selling (cash out)."""
        bid, _ = self.get_best_quotes(token_id, timeout=timeout)
        return bid

    def get_best_ask(self, token_id: str) -> float | None:
        """Price you pay to buy now (lowest ask). Used for the max-edge filter."""
        _, ask = self.get_best_quotes(token_id)
        return ask if ask is not None else self.get_display_mid(token_id)

    @staticmethod
    def fmt_cents(price: float | None) -> str:
        if price is None:
            return "?"
        return f"{round(price * 100)}¢"


def resolve_signature_type(wallet_address: str, private_key: str) -> int:
    """EOA: 0 when signer==funder; Polymarket proxy/Safe: 1/2 (env or auto)."""
    from eth_account import Account

    env_val = os.environ.get("POLY_SIGNATURE_TYPE", "").strip()
    if env_val != "":
        return int(env_val)
    if not private_key:
        return 1
    signer = Account.from_key(private_key).address
    if signer.lower() == wallet_address.lower():
        return 0
    return 1


class PolymarketTrader(PolymarketPublic):
    """Live CLOB V2 orders via py-clob-client-v2 (EIP-712 domain version 2)."""

    def __init__(self) -> None:
        super().__init__()
        creds = self._load_creds()
        wallet = self._load_wallet()
        self.wallet_address = wallet.get(
            "address",
            wallet.get("proxyWallet", wallet.get("proxy_wallet", "")),
        )
        pk = wallet.get("privateKey", wallet.get("phantom_private_key", ""))
        if pk and not str(pk).startswith("0x"):
            pk = "0x" + pk
        self.private_key = pk
        self.signature_type = resolve_signature_type(
            self.wallet_address, self.private_key
        )
        self._creds_dict = creds
        self._wallet_dict = {
            **wallet,
            "address": self.wallet_address,
            "privateKey": self.private_key,
            "signatureType": self.signature_type,
        }
        self._collateral_cache: tuple[float, float] | None = None
        self._token_balance_cache: dict[str, tuple[float, float]] = {}
        self._last_wallet_sync_at = 0.0

        from py_clob_client_v2.client import ClobClient
        from py_clob_client_v2.clob_types import ApiCreds, AssetType, BalanceAllowanceParams

        self._clob = ClobClient(
            host=CLOB_API,
            chain_id=137,
            key=self.private_key,
            signature_type=self.signature_type,
            funder=self.wallet_address,
        )
        try:
            derived = self._clob.derive_api_key()
            self._clob.set_api_creds(derived)
            log("CLOB V2 L2 credentials derived from wallet (OK)")
        except Exception as e:
            log_error(f"CLOB derive creds failed, trying JSON keys: {e}")
            self._clob.set_api_creds(
                ApiCreds(
                    api_key=creds["apiKey"],
                    api_secret=creds["secret"],
                    api_passphrase=creds["passphrase"],
                )
            )

        try:
            self._clob.update_balance_allowance(
                BalanceAllowanceParams(
                    asset_type=AssetType.COLLATERAL,
                    signature_type=self.signature_type,
                )
            )
        except Exception as e:
            log_error(f"Balance allowance refresh failed: {e}")

        bal = self.collateral_balance_usdc()
        log(
            f"Live trader wallet {self.wallet_address[:10]}…{self.wallet_address[-6:]} "
            f"sig_type={self.signature_type} collateral=${bal:.2f}"
        )
        if bal < TRADE_SIZE_USDC:
            log_error(
                f"CLOB collateral ${bal:.2f} < trade size ${TRADE_SIZE_USDC:.2f} — "
                "deposit USDC on Polymarket (wraps to pUSD for V2) before live orders"
            )

    @staticmethod
    def _load_json(path: Path) -> dict:
        if not path.exists():
            raise FileNotFoundError(f"Missing credentials file: {path}")
        return json.loads(path.read_text())

    def _load_creds(self) -> dict:
        if API_CREDS_PATH.exists():
            return self._load_json(API_CREDS_PATH)
        creds = {
            "apiKey": os.environ["POLY_API_KEY"],
            "secret": os.environ["POLY_SECRET"],
            "passphrase": os.environ["POLY_PASSPHRASE"],
        }
        if os.environ.get("POLY_RELAYER_API_KEY"):
            creds["relayerApiKey"] = os.environ["POLY_RELAYER_API_KEY"]
        return creds

    def _load_wallet(self) -> dict:
        if WALLET_PATH.exists():
            return self._load_json(WALLET_PATH)
        return {
            "address": os.environ["POLY_WALLET_ADDRESS"],
            "privateKey": os.environ.get("POLY_PRIVATE_KEY", ""),
        }

    def _invalidate_balance_cache(self) -> None:
        self._collateral_cache = None
        self._token_balance_cache.clear()

    def collateral_balance_usdc(self, *, force: bool = False) -> float:
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

        now = time.time()
        if not force and self._collateral_cache is not None:
            val, ts = self._collateral_cache
            if now - ts < BALANCE_CACHE_SEC:
                return val

        try:
            bal = self._clob.get_balance_allowance(
                BalanceAllowanceParams(
                    asset_type=AssetType.COLLATERAL,
                    signature_type=self.signature_type,
                )
            )
            val = int(bal.get("balance", 0)) / 1_000_000
            self._collateral_cache = (val, now)
            return val
        except Exception:
            if self._collateral_cache is not None:
                return self._collateral_cache[0]
            return 0.0

    def refresh_collateral_allowance(self) -> None:
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

        try:
            self._clob.update_balance_allowance(
                BalanceAllowanceParams(
                    asset_type=AssetType.COLLATERAL,
                    signature_type=self.signature_type,
                )
            )
        except Exception as e:
            log_error(f"Collateral allowance refresh failed: {e}")

    def buy_market(
        self,
        token_id: str,
        usdc_amount: float,
        *,
        min_ask: float | None = None,
        validated_ask: float | None = None,
    ) -> tuple[str | None, float | None]:
        """FOK buy for the exact USDC amount after a validated REST ask in the entry band.

        Uses amount=${usdc_amount} exactly (no share rounding) so Polymarket's $1 minimum
        is met. Two stable REST reads must show ask in 65¢-75¢ before ordering; the true
        fill is verified from trade history afterward (rejects out-of-band sweeps).

        When ``validated_ask`` is passed (from try_live_buy_tick), skip a second full
        double-REST validation so the ask cannot leave the band during re-check.
        """
        from py_clob_client_v2.clob_types import MarketOrderArgsV2, OrderType
        from py_clob_client_v2.order_builder.constants import BUY

        floor_ask = float(
            MIN_ENTRY_EDGE_PRICE if min_ask is None else min_ask
        )
        cap_ask = MAX_EDGE_PRICE
        spend = float(usdc_amount)

        bal = self.collateral_balance_usdc(force=True)
        if bal < spend:
            log_error(
                f"Insufficient CLOB collateral: ${bal:.2f} < ${spend:.2f}"
            )
            return None, None

        self.refresh_collateral_allowance()
        best_ask: float | None = None
        if (
            validated_ask is not None
            and _entry_price_in_band(validated_ask, floor=floor_ask)
            and float(validated_ask) <= cap_ask
        ):
            best_ask = float(validated_ask)
            if self.entry_book_blocks_sweep(
                token_id, floor_ask=floor_ask, cap_ask=cap_ask
            ):
                return None, None
        if best_ask is None:
            best_ask = (
                self.get_validated_entry_ask(token_id, floor_ask=floor_ask, cap_ask=cap_ask)
                if ENTRY_REST_ONLY
                else self.get_best_ask(token_id)
            )
        if best_ask is None:
            log_error(
                f"No in-band REST ask for buy "
                f"({PolymarketPublic.fmt_cents(floor_ask)}-"
                f"{PolymarketPublic.fmt_cents(cap_ask)})"
            )
            return None, None
        if not _entry_price_in_band(best_ask, floor=floor_ask) or best_ask > cap_ask:
            log_error(
                f"Buy {PolymarketPublic.fmt_cents(best_ask)} outside "
                f"{PolymarketPublic.fmt_cents(floor_ask)}-"
                f"{PolymarketPublic.fmt_cents(cap_ask)} — skip"
            )
            return None, None
        if self.entry_book_blocks_sweep(token_id, floor_ask=floor_ask, cap_ask=cap_ask):
            return None, None

        for attempt in range(QUICK_EXEC_RETRIES):
            slip = QUICK_EXEC_SLIP_TICKS[min(attempt, len(QUICK_EXEC_SLIP_TICKS) - 1)]
            buy_price = min(cap_ask, min(0.99, best_ask + slip))
            buy_price = max(buy_price, floor_ask)
            try:
                resp = self._clob.create_and_post_market_order(
                    MarketOrderArgsV2(
                        token_id=token_id,
                        amount=spend,
                        side=BUY,
                        price=buy_price,
                    ),
                    order_type=OrderType.FOK,
                )
                order_id = None
                if isinstance(resp, dict):
                    order_id = resp.get("orderID") or resp.get("id")
                if order_id:
                    log_trade(
                        f"FOK BUY: {order_id} ${spend:.2f} @ ≤"
                        f"{PolymarketPublic.fmt_cents(buy_price)} "
                        f"(REST ask {PolymarketPublic.fmt_cents(best_ask)}, "
                        f"attempt {attempt + 1})"
                    )
                    self.refresh_conditional_allowance(token_id)
                    self._invalidate_balance_cache()
                    return str(order_id), best_ask
                log_error(f"Buy attempt {attempt + 1} no id: {str(resp)[:300]}")
            except Exception as e:
                log_error(f"Buy attempt {attempt + 1} failed: {e}")
            self.refresh_collateral_allowance()
            best_ask = (
                self.get_validated_entry_ask(token_id, floor_ask=floor_ask, cap_ask=cap_ask)
                if ENTRY_REST_ONLY
                else self.get_best_ask(token_id)
            )
            if best_ask is None:
                break
            if not _entry_price_in_band(best_ask, floor=floor_ask) or best_ask > cap_ask:
                log_error(
                    f"Buy {PolymarketPublic.fmt_cents(best_ask)} left band after retry — abort"
                )
                break
            time.sleep(QUICK_EXEC_RETRY_DELAY)
        return None, None

    def refresh_conditional_allowance(self, token_id: str) -> None:
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

        try:
            self._clob.update_balance_allowance(
                BalanceAllowanceParams(
                    asset_type=AssetType.CONDITIONAL,
                    token_id=token_id,
                    signature_type=self.signature_type,
                )
            )
        except Exception as e:
            log_error(f"Conditional allowance refresh failed: {e}")

    def token_balance_shares(self, token_id: str, *, force: bool = False) -> float:
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

        now = time.time()
        cached = self._token_balance_cache.get(token_id)
        if not force and cached is not None:
            val, ts = cached
            if now - ts < BALANCE_CACHE_SEC:
                return val

        try:
            bal = self._clob.get_balance_allowance(
                BalanceAllowanceParams(
                    asset_type=AssetType.CONDITIONAL,
                    token_id=token_id,
                    signature_type=self.signature_type,
                )
            )
            val = int(bal.get("balance", 0)) / 1_000_000
            self._token_balance_cache[token_id] = (val, now)
            return val
        except Exception:
            if cached is not None:
                return cached[0]
            return 0.0

    def seed_token_balance_cache(self, token_id: str, shares: float) -> None:
        """After BUY, CLOB balance can lag — seed cache so stop-loss does not false flat."""
        if shares >= 0.01:
            self._token_balance_cache[token_id] = (float(shares), time.time())

    @staticmethod
    def _floor_shares(shares: float) -> float:
        """Never round up past wallet balance (CLOB uses 6-decimal share units)."""
        return math.floor(float(shares) * 100 + 1e-9) / 100

    def sell_market(
        self,
        token_id: str,
        shares: float,
        *,
        urgent: bool = False,
        min_price: float | None = None,
        stop_target: float | None = None,
        allow_sub_floor: bool = False,
        mode: str = "stop",
    ) -> str | None:
        """Sell shares. Stop = REST-validated FOK market in 50¢–55¢ (mirrors entry).
        Mandatory = unconditional FOK market at whatever REST bid (last 3s / post-candle)."""
        from py_clob_client_v2.clob_types import MarketOrderArgsV2, OrderType
        from py_clob_client_v2.order_builder.constants import SELL

        _ = (min_price, stop_target, allow_sub_floor)  # legacy kwargs; mode drives logic
        mandatory = mode == "mandatory"
        token_id = str(token_id or "").strip()
        if not token_id:
            log_error("Sell skipped: empty token_id")
            return None
        if self.clob_book_closed(token_id):
            log_trade("CLOB book closed — cannot place new sell on this token")
            return "BOOK_CLOSED"

        bal = self.token_balance_shares(token_id, force=True)
        requested = float(shares)
        if bal < 0.01:
            log_trade(f"Sell skipped: wallet flat ({bal:.4f} sh on {token_id[:12]}…)")
            return None
        shares = min(requested, bal)
        shares = self._floor_shares(shares)
        if shares < 0.01:
            log_error("Sell skipped: no shares")
            return None
        if shares < requested - 0.001:
            log_trade(
                f"Sell size {requested:.2f} → {shares:.2f} sh "
                f"(wallet {bal:.6f}, avoid balance/allowance reject)"
            )

        self.refresh_conditional_allowance(token_id)
        floor_bid = float(STOP_LOSS_MIN_SELL_PRICE)
        cap_bid = float(STOP_LOSS_PRICE)
        slip_ticks = STOP_LOSS_SLIP_TICKS if urgent or mandatory else QUICK_EXEC_SLIP_TICKS
        attempts = (
            MANDATORY_SELL_RETRIES
            if mandatory
            else max(QUICK_EXEC_RETRIES, len(slip_ticks), 14 if urgent else 8)
        )

        def _fetch_bid() -> float | None:
            if mandatory:
                # Last-3s: one fast REST read (no double-read delay) while edge is still moving.
                bid, _ = self.get_rest_best_quotes(token_id, timeout=STOP_BOOK_TIMEOUT)
                return bid
            if EXIT_REST_ONLY:
                bid, _ = self.get_rest_best_quotes(token_id, timeout=STOP_BOOK_TIMEOUT)
                # In the real stop band (≤55¢): single REST read → immediate FOK (no 60ms validate lag).
                if bid is not None and bid <= cap_bid:
                    return bid
                return self.get_validated_stop_bid(
                    token_id, floor_bid=floor_bid, cap_bid=cap_bid
                )
            bid = self.get_best_bid(token_id, timeout=STOP_BOOK_TIMEOUT)
            if bid is not None and bid < floor_bid:
                return None
            return bid

        def _sell_price_for_bid(best_bid: float, attempt: int) -> float:
            slip = slip_ticks[min(attempt, len(slip_ticks) - 1)]
            if mandatory:
                return max(0.01, (best_bid or 0.01) - slip)
            # Stop: always FOK in 50¢–55¢ — never chase a collapsed book to 21¢/39¢.
            return _stop_cashout_limit_price(best_bid)

        def _try_fok_market(sell_price: float, label: str, attempt: int) -> str | None:
            try:
                resp = self._clob.create_and_post_market_order(
                    MarketOrderArgsV2(
                        token_id=token_id,
                        amount=shares,
                        side=SELL,
                        price=sell_price,
                    ),
                    order_type=OrderType.FOK,
                )
                order_id = None
                if isinstance(resp, dict):
                    order_id = resp.get("orderID") or resp.get("id")
                if order_id:
                    log_trade(
                        f"FOK SELL: {order_id} {shares} sh @ ≥"
                        f"{PolymarketPublic.fmt_cents(sell_price)} "
                        f"(REST bid {PolymarketPublic.fmt_cents(best_bid)}, "
                        f"{label}, attempt {attempt + 1})"
                    )
                    self._invalidate_balance_cache()
                    return str(order_id)
                log_error(f"Sell attempt {attempt + 1} no id: {str(resp)[:300]}")
            except Exception as e:
                log_error(f"Sell attempt {attempt + 1} failed: {e}")
                err = str(e).lower()
                if (
                    ("orderbook" in err and "does not exist" in err)
                    or "invalid token" in err
                    or "no orderbook" in err
                ):
                    return "BOOK_CLOSED"
            return None

        label = "mandatory-exit" if mandatory else "stop-exit"
        if mandatory:
            log_trade(
                f"Mandatory FOK market sell ({attempts} tries) — "
                f"unconditional cash-out at market bid"
            )
        else:
            log_trade(
                f"Stop FOK market {PolymarketPublic.fmt_cents(floor_bid)}-"
                f"{PolymarketPublic.fmt_cents(cap_bid)} ({attempts} REST tries)"
            )

        best_bid = _fetch_bid()
        for attempt in range(attempts):
            if best_bid is None:
                if mandatory:
                    best_bid = 0.01
                    log_trade("No REST bid — mandatory exit trying 1¢ floor")
                else:
                    time.sleep(QUICK_EXEC_RETRY_DELAY)
                    best_bid = _fetch_bid()
                    continue
            if (
                not mandatory
                and attempt == 0
                and best_bid is not None
                and best_bid < floor_bid
            ):
                log_trade(
                    f"Stop bid {PolymarketPublic.fmt_cents(best_bid)} below "
                    f"{PolymarketPublic.fmt_cents(floor_bid)} floor — "
                    f"FOK at {PolymarketPublic.fmt_cents(floor_bid)} (no market chase)"
                )
            if not mandatory:
                fresh_bid, _ = self.get_rest_best_quotes(
                    token_id, timeout=STOP_BOOK_TIMEOUT
                )
                if (
                    fresh_bid is not None
                    and fresh_bid > STOP_SELL_ABORT_ABOVE
                    and fresh_bid > cap_bid
                ):
                    log_trade(
                        f"Stop sell aborted — REST bid "
                        f"{PolymarketPublic.fmt_cents(fresh_bid)} recovered above "
                        f"{PolymarketPublic.fmt_cents(STOP_SELL_ABORT_ABOVE)}"
                    )
                    return None
            sell_price = _sell_price_for_bid(best_bid, attempt)
            got = _try_fok_market(sell_price, label, attempt)
            if got:
                return got
            self.refresh_conditional_allowance(token_id)
            best_bid = _fetch_bid()
            delay = 0.01 if mandatory else QUICK_EXEC_RETRY_DELAY
            time.sleep(delay)

        log_error(f"{label} failed after {attempts} tries")
        return None


_CAPITAL_HALT_LOG_AT = 0.0
_LIVE_BUY_LOCK = threading.Lock()


def capital_allows_trading(
    *,
    trader: PolymarketTrader | None,
    state: dict,
    paper: bool,
) -> tuple[bool, float]:
    """True when collateral/bankroll is at or above MIN_TRADING_CAPITAL_USDC."""
    if paper:
        cap = float(state.get("paper_capital", PAPER_STARTING_CAPITAL))
    elif trader is not None:
        cap = float(trader.collateral_balance_usdc(force=True))
    else:
        return True, 0.0
    need = max(MIN_TRADING_CAPITAL_USDC, TRADE_SIZE_USDC)
    return cap >= need, cap


def prediction_confidence(prediction: dict) -> float:
    if prediction.get("confidence") is not None:
        return float(prediction["confidence"])
    p = float(prediction.get("pred_proba", 0.5))
    return abs(p - 0.5) * 2


def should_trade(
    prediction: dict,
    market: dict,
    state: dict,
    pm: PolymarketPublic,
    *,
    max_edge_price: float | None = None,
    min_edge_price: float | None = None,
    display_mid: float | None = None,
    ask: float | None = None,
    is_reentry: bool = False,
) -> tuple[str | None, float | None, str | None]:
    conf = prediction_confidence(prediction)
    # Retrade: first entry already passed 90%; hunt only the 65¢–75¢ ask band.
    if not is_reentry and conf < MIN_CONFIDENCE:
        return None, None, f"Confidence {conf:.1%} < {MIN_CONFIDENCE:.0%}"

    pred_dir = int(prediction.get("pred_dir", 1 if prediction.get("pred_proba", 0.5) >= 0.5 else 0))
    up_token, down_token = pm.get_token_ids(market)
    if pred_dir == 1:
        side, token_id = "UP", up_token
    else:
        side, token_id = "DOWN", down_token
    if not token_id:
        return None, None, "Could not get token ID"

    if ask is None or display_mid is None:
        bid_q, ask_q = pm.get_best_quotes(token_id)
        if ask is None:
            ask = ask_q if ask_q is not None else pm.get_display_mid(token_id)
        if display_mid is None:
            display_mid = (
                (bid_q + ask_q) / 2
                if bid_q is not None and ask_q is not None
                else (ask or bid_q or pm.get_display_mid(token_id))
            )
    display = display_mid
    if ask is None:
        return None, None, f"No CLOB ask for {side}"
    cap_price = float(MAX_EDGE_PRICE if max_edge_price is None else max_edge_price)
    floor_price = (
        None if min_edge_price is None else float(min_edge_price)
    )
    if floor_price is not None and ask < floor_price:
        ui = pm.fmt_cents(display)
        buy = pm.fmt_cents(ask)
        floor = pm.fmt_cents(floor_price)
        return (
            None,
            None,
            f"{side} buy ask {buy} < floor {floor} (UI {ui}; need ask ≥ {floor})",
        )
    if ask > cap_price:
        ui = pm.fmt_cents(display)
        buy = pm.fmt_cents(ask)
        cap = pm.fmt_cents(cap_price)
        return (
            None,
            None,
            f"{side} buy ask {buy} > max {cap} (UI {ui}; need ask ≤ {cap} to fill)",
        )

    return side, ask, None


def classify_hunt_no_fill_reason(
    min_ask: float | None,
    *,
    floor: float | None = None,
    cap: float | None = None,
) -> str:
    """Why a 90%+ candle never filled — for logs and dashboard."""
    lo = float(MIN_ENTRY_EDGE_PRICE if floor is None else floor)
    hi = float(MAX_EDGE_PRICE if cap is None else cap)
    if min_ask is None:
        return "no_ask_seen"
    a = float(min_ask)
    if a < lo - 1e-9:
        return "ask_below_floor"
    if a > hi + 1e-9:
        return "ask_above_max"
    return "in_band_no_fill"


def track_armed_min_ask(
    armed: dict[int, dict],
    candle_id: int,
    pm: PolymarketPublic,
    market: dict,
    prediction: dict,
    *,
    ask: float | None = None,
) -> None:
    """Record lowest ask while armed so end-of-candle logs are actionable."""
    info = armed.get(candle_id)
    if not info:
        return
    if ask is None:
        pred_dir = int(
            prediction.get("pred_dir", 1 if prediction.get("pred_proba", 0.5) >= 0.5 else 0)
        )
        up_token, down_token = pm.get_token_ids(market)
        token_id = up_token if pred_dir == 1 else down_token
        if not token_id:
            return
        if ENTRY_REST_ONLY:
            _, ask = pm.get_rest_best_quotes(token_id)
        else:
            ask = pm.get_best_ask(token_id)
    if ask is None:
        return
    prev = info.get("min_ask")
    info["min_ask"] = ask if prev is None else min(prev, ask)


def finalize_armed_candle(state: dict, candle_id: int, armed_info: dict) -> None:
    """One summary line when conf passed but no buy ≤ MAX_EDGE_PRICE this candle."""
    if armed_info.get("traded"):
        return
    conf = float(armed_info.get("conf", 0))
    min_ask = armed_info.get("min_ask")
    eh = get_entry_hunt(state, candle_id)
    if min_ask is None and eh is not None:
        min_ask = eh.get("min_ask")
    min_s = (
        PolymarketPublic.fmt_cents(min_ask)
        if min_ask is not None
        else "?"
    )
    edge_cap = float(armed_info.get("edge_cap", MAX_EDGE_PRICE))
    floor_ask = float(
        armed_info.get("floor_ask", armed_info.get("edge_floor", MIN_ENTRY_EDGE_PRICE))
    )
    pred = armed_info.get("prediction") or {}
    pred_dir = int(
        pred.get("pred_dir", armed_info.get("pred_dir", 0))
    )
    no_fill_reason = classify_hunt_no_fill_reason(
        min_ask, floor=floor_ask, cap=edge_cap
    )
    if no_fill_reason == "ask_above_max" and eh and eh.get("saw_in_band_ask"):
        no_fill_reason = "in_band_no_fill"
    log_trade(
        f"No fill {candle_slug(candle_id)}: conf {conf:.1%} ≥ {MIN_CONFIDENCE:.0%} "
        f"but no buy in {PolymarketPublic.fmt_cents(floor_ask)}-"
        f"{PolymarketPublic.fmt_cents(edge_cap)} "
        f"(lowest ask seen {min_s}, {no_fill_reason})"
    )
    record_hunt_outcome(
        state,
        candle_id,
        conf=conf,
        pred_dir=pred_dir,
        min_ask=min_ask,
        reason=no_fill_reason,
        edge_cap=edge_cap,
        floor_ask=floor_ask,
    )
    pop_entry_hunt(state, candle_id)


def record_hunt_outcome(
    state: dict,
    candle_id: int,
    *,
    conf: float,
    pred_dir: int,
    min_ask: float | None,
    reason: str,
    edge_cap: float | None = None,
    floor_ask: float | None = None,
) -> None:
    """Persist why a 90%+ candle did not fill (dashboard + post-mortem)."""
    lo = float(MIN_ENTRY_EDGE_PRICE if floor_ask is None else floor_ask)
    hi = float(MAX_EDGE_PRICE if edge_cap is None else edge_cap)
    outcomes = state.setdefault("hunt_outcomes", {})
    outcomes[str(candle_id)] = {
        "candle_open_ms": int(candle_id),
        "side": "UP" if int(pred_dir) == 1 else "DOWN",
        "confidence": round(float(conf), 4),
        "min_ask": min_ask,
        "min_entry": lo,
        "max_entry": hi,
        "max_ask": hi,
        "reason": reason,
        "at": datetime.now(timezone.utc).isoformat(),
    }
    if len(outcomes) > 24:
        for old in sorted(outcomes.keys(), key=int)[:-24]:
            outcomes.pop(old, None)


def resolve_paper_trades(state: dict) -> None:
    """Settle open paper positions when prediction has actual_dir."""
    pending = state.get("pending_positions", [])
    if not pending:
        return
    still_open = []
    for pos in pending:
        cid = pos["candle_open_ms"]
        pred = get_prediction(cid)
        if not pred or pred.get("actual_dir") is None:
            still_open.append(pos)
            continue
        actual = int(pred["actual_dir"])
        won = int(pos["pred_dir"] == actual)
        stake = float(pos["size_usdc"])
        entry = float(pos["entry_price"])
        # Binary payout approx: win -> (1/entry - 1)*stake, lose -> -stake
        pnl = stake * (1.0 / entry - 1.0) if won else -stake
        pos["status"] = "WON" if won else "LOST"
        pos["actual_dir"] = actual
        pos["pnl_usdc"] = round(pnl, 4)
        pos["resolved_at"] = datetime.now(timezone.utc).isoformat()
        finalize_candle_5m_edge_scan(state, int(cid), pos)
        state["paper_trades"].append(pos)
        state["wins"] += won
        state["losses"] += 1 - won
        state["total_pnl"] = round(state.get("total_pnl", 0) + pnl, 4)
        log_trade(
            f"Paper settled {pos['side']} candle={cid}: "
            f"{'WIN' if won else 'LOSS'} pnl=${pnl:+.2f} total=${state['total_pnl']:+.2f}"
        )
    state["pending_positions"] = still_open
    save_state(state)


def record_paper_trade(
    state: dict,
    prediction: dict,
    market: dict,
    side: str,
    price: float,
    *,
    sec_into: int | None = None,
) -> None:
    cid = prediction["candle_open_ms"]
    up_t, down_t = PolymarketPublic().get_token_ids(market)
    token_id = up_t if side == "UP" else down_t
    pos = {
        "mode": "paper",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "candle_open_ms": cid,
        "market_slug": market.get("slug", candle_slug(cid)),
        "side": side,
        "token_id": token_id,
        "pred_dir": int(prediction.get("pred_dir", 1 if side == "UP" else 0)),
        "entry_price": price,
        "confidence": prediction_confidence(prediction),
        "pred_proba": float(prediction.get("pred_proba", 0.5)),
        "size_usdc": TRADE_SIZE_USDC,
        "status": "OPEN",
    }
    state["pending_positions"].append(pos)
    state["total_trades"] += 1
    ensure_candle_5m_edge_scan(
        state,
        PolymarketPublic(),
        market,
        prediction,
        sec_into,
    )
    save_state(state)
    log_trade(f"PAPER BUY {side} @ ${price:.3f} conf={pos['confidence']:.1%} ${TRADE_SIZE_USDC}")
    push_paper_dashboard(state, pm=PolymarketPublic())


def run_auto_redeem(
    state: dict,
    trader: PolymarketTrader | None,
    *,
    paper: bool,
    reason: str,
    force: bool = False,
) -> int:
    """Redeem resolved positions back to tradeable USDC."""
    if not force:
        since = int(state.get("trades_since_redeem", 0))
        if since < REDEEM_EVERY_N:
            return 0

    log_trade(f"Auto-redeem ({reason})")
    redeemed = 0
    try:
        from polymarket_redeem import paper_redeem_preview, try_auto_redeem_from_creds

        if paper:
            wallet = POLY_WALLET_ADDRESS or (
                trader.wallet_address if trader is not None else ""
            )
            if wallet:
                redeemed = paper_redeem_preview(wallet)
            else:
                log("Paper redeem: set POLY_WALLET_ADDRESS to preview redeemable")
        elif trader is not None:
            from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

            redeemed = try_auto_redeem_from_creds(
                trader._creds_dict,
                trader._wallet_dict,
                signature_type=trader.signature_type,
            )
            try:
                trader._clob.update_balance_allowance(
                    BalanceAllowanceParams(
                        asset_type=AssetType.COLLATERAL,
                        signature_type=trader.signature_type,
                    )
                )
            except Exception as e:
                log_error(f"Balance refresh after redeem: {e}")
    except Exception as e:
        log_error(f"Auto-redeem failed: {e}")
        return 0

    state["trades_since_redeem"] = 0
    state["last_redeem_at"] = datetime.now(timezone.utc).isoformat()
    state["total_redeemed_conditions"] = int(
        state.get("total_redeemed_conditions", 0)
    ) + redeemed
    save_state(state)
    if trader is not None and not paper:
        bal = trader.collateral_balance_usdc()
        log_trade(f"Auto-redeem done ({redeemed} condition(s)); collateral=${bal:.2f}")
    else:
        log_trade(f"Auto-redeem done ({redeemed} condition(s))")
    return redeemed


def maybe_auto_redeem(
    state: dict,
    trader: PolymarketTrader | None,
    *,
    paper: bool,
) -> None:
    """After every REDEEM_EVERY_N successful trades."""
    run_auto_redeem(
        state, trader, paper=paper, reason=f"every {REDEEM_EVERY_N} trade(s)"
    )


def mark_candle_used(state: dict, candle_open_ms: int) -> None:
    """Mark candle as traded (first entry); re-entries use reentry_ready + trade count."""
    if candle_open_ms not in state.get("traded_candles", []):
        state.setdefault("traded_candles", []).append(candle_open_ms)
        save_state(state)


def trade_count_for_candle(state: dict, candle_open_ms: int) -> int:
    """Entries this candle — max of bump counter and recorded legs (adopted buys count too)."""
    cid = int(candle_open_ms or 0)
    bumped = int((state.get("candle_trade_counts") or {}).get(str(cid), 0))
    legs = sum(
        1
        for t in state.get("trades", [])
        if int(t.get("candle_open_ms") or 0) == cid and t.get("side") in ("UP", "DOWN")
    )
    return max(bumped, legs)


def bump_trade_count(state: dict, candle_open_ms: int) -> int:
    d = state.setdefault("candle_trade_counts", {})
    k = str(candle_open_ms)
    d[k] = int(d.get(k, 0)) + 1
    return int(d[k])


def reentry_hunt_until_sec() -> int:
    return max(PRICE_HUNT_UNTIL_SEC, REENTRY_HUNT_UNTIL_SEC)


def _stopped_token_ids(state: dict) -> set[str]:
    out: set[str] = set()
    for t in state.get("trades", []):
        if (
            t.get("status") in ("STOPPED", "EXPIRED", "LOST", "WON", "RESOLVED")
            and t.get("token_id")
        ):
            out.add(str(t["token_id"]))
    return out


def set_reentry_ready(
    state: dict,
    candle_open_ms: int,
    pred_dir: int,
    *,
    trade: dict | None = None,
) -> None:
    """After cash-out, allow next buy when ask returns to re-entry band (up to MAX_TRADES_PER_CANDLE)."""
    if not REENTRY_AFTER_STOP_ENABLED:
        return
    entries = trade_count_for_candle(state, candle_open_ms)
    if entries >= MAX_TRADES_PER_CANDLE:
        log_trade(
            f"Retrade limit reached ({entries}/{MAX_TRADES_PER_CANDLE} entries on "
            f"{candle_slug(candle_open_ms)}) — no more buys this candle"
        )
        return
    next_entry = entries + 1
    snap: dict = {
        "pred_dir": int(pred_dir),
        "ready_at": datetime.now(timezone.utc).isoformat(),
        "next_entry_num": next_entry,
    }
    if trade:
        if trade.get("confidence") is not None:
            snap["confidence"] = float(trade["confidence"])
        if trade.get("pred_proba") is not None:
            snap["pred_proba"] = float(trade["pred_proba"])
    state.setdefault("reentry_ready", {})[str(candle_open_ms)] = snap
    state.get("entry_hunt", {}).pop(str(candle_open_ms), None)
    bf = state.get("buy_in_flight") or {}
    if int(bf.get("candle_id") or 0) == int(candle_open_ms):
        state.pop("buy_in_flight", None)
    save_state(state)
    re_floor, re_cap = buy_edge_bounds({"pred_dir": int(pred_dir)})
    log_trade(
        f"Retrade {next_entry}/{MAX_TRADES_PER_CANDLE} armed on {candle_slug(candle_open_ms)}: "
        f"buy when ask is {PolymarketPublic.fmt_cents(re_floor)}-"
        f"{PolymarketPublic.fmt_cents(re_cap)} after cash-out"
    )


def reentry_prediction_snapshot(reentry: dict, candle_open_ms: int) -> dict:
    """Fixed candle prediction for retrade — same conf/dir as first entry (sec ~90)."""
    rd = int(reentry.get("pred_dir", 0))
    pred: dict = {
        "candle_open_ms": int(candle_open_ms),
        "pred_dir": rd,
        "pred_proba": float(reentry.get("pred_proba", 0.9 if rd == 1 else 0.1)),
        "confidence": float(reentry.get("confidence", MIN_CONFIDENCE)),
    }
    row = get_prediction(int(candle_open_ms))
    if row:
        pred.update(
            {
                k: row[k]
                for k in (
                    "pred_dir",
                    "pred_proba",
                    "confidence",
                    "model_version",
                    "open_price",
                )
                if row.get(k) is not None
            }
        )
        pred["pred_dir"] = rd
    return pred


def ensure_entry_hunt_for_candle(
    state: dict, candle_id: int, hunt_sec: int
) -> bool:
    """Arm disk-backed first-entry hunt through ENTRY_ARM_UNTIL_SEC (not only 90–120s)."""
    if hunt_sec < SIGNAL_SEC_MIN or hunt_sec > ENTRY_ARM_UNTIL_SEC:
        return False
    if get_entry_hunt(state, candle_id) or get_reentry_ready(state, candle_id):
        return False
    if candle_id in state.get("traded_candles", []):
        return False
    if trade_count_for_candle(state, candle_id) >= MAX_TRADES_PER_CANDLE:
        return False
    row = get_prediction(candle_id)
    if not row:
        return False
    return persist_entry_hunt(state, candle_id, row)


def persist_entry_hunt(state: dict, candle_id: int, prediction: dict) -> bool:
    """Disk-backed first-entry hunt so the 10ms stop thread can execute buys."""
    conf = prediction_confidence(prediction)
    if conf < MIN_CONFIDENCE:
        return False
    if trade_count_for_candle(state, candle_id) >= MAX_TRADES_PER_CANDLE:
        return False
    pred_dir = int(
        prediction.get("pred_dir", 1 if prediction.get("pred_proba", 0.5) >= 0.5 else 0)
    )
    snap = {
        "pred_dir": pred_dir,
        "confidence": conf,
        "pred_proba": float(prediction.get("pred_proba", 0.5)),
        "armed_at": datetime.now(timezone.utc).isoformat(),
    }
    key = str(candle_id)
    if (state.get("entry_hunt") or {}).get(key) == snap:
        return False
    state.setdefault("entry_hunt", {})[key] = snap
    return True


def sync_armed_from_entry_hunt(
    state: dict,
    armed: dict[int, dict],
    candle_id: int,
    prediction: dict | None,
) -> bool:
    """Mirror disk entry_hunt into in-memory armed so main loop hunts too."""
    if candle_id in armed:
        return False
    eh = get_entry_hunt(state, candle_id)
    if not eh:
        return False
    pred = prediction or entry_hunt_prediction_snapshot(eh, candle_id)
    conf = prediction_confidence(pred)
    floor_ask, cap_ask = buy_edge_bounds(None)
    armed[candle_id] = {
        "prediction": pred,
        "conf": conf,
        "min_ask": None,
        "blocked_logged": False,
        "traded": False,
        "edge_cap": cap_ask,
        "edge_floor": floor_ask,
        "is_reentry": False,
    }
    return True


def get_entry_hunt(state: dict, candle_open_ms: int) -> dict | None:
    return (state.get("entry_hunt") or {}).get(str(candle_open_ms))


def pop_entry_hunt(state: dict, candle_open_ms: int) -> dict | None:
    return (state.get("entry_hunt") or {}).pop(str(candle_open_ms), None)


def entry_hunt_prediction_snapshot(hunt: dict, candle_open_ms: int) -> dict:
    """Locked first-entry prediction — never re-check live conf mid-candle."""
    rd = int(hunt.get("pred_dir", 0))
    pred: dict = {
        "candle_open_ms": int(candle_open_ms),
        "pred_dir": rd,
        "pred_proba": float(hunt.get("pred_proba", 0.9 if rd == 1 else 0.1)),
        "confidence": float(hunt.get("confidence", MIN_CONFIDENCE)),
    }
    row = get_prediction(int(candle_open_ms))
    if row:
        pred.update(
            {
                k: row[k]
                for k in ("model_version", "open_price")
                if row.get(k) is not None
            }
        )
    return pred


def try_live_buy_tick(
    state: dict,
    trader: PolymarketTrader,
    pm: PolymarketPublic,
    *,
    candle_id: int,
    hunt_sec: int,
) -> bool:
    """Fast-path LIVE buy (first entry + retrade) — 10ms poll, validated REST ask, no signal gate."""
    state = normalize_state(load_state())
    blocked, why = blocks_live_entry(state, candle_id)
    if blocked:
        return False
    if _buy_in_flight_active(state, candle_id):
        return False

    reentry = get_reentry_ready(state, candle_id)
    entry_hunt = get_entry_hunt(state, candle_id)
    is_retrade = reentry is not None
    if is_retrade and not REENTRY_AFTER_STOP_ENABLED:
        return False
    if not is_retrade and entry_hunt is None:
        return False

    entries = trade_count_for_candle(state, candle_id)
    if entries >= MAX_TRADES_PER_CANDLE:
        return False

    hunt_until = (
        reentry_hunt_until_sec() if is_retrade else PRICE_HUNT_UNTIL_SEC
    )
    if hunt_sec < 0 or hunt_sec > hunt_until:
        if hunt_sec > hunt_until:
            if is_retrade:
                pop_reentry_ready(state, candle_id)
                log_trade(
                    f"Re-entry window ended for {candle_slug(candle_id)} "
                    f"(sec {hunt_sec} > {hunt_until})"
                )
            else:
                pop_entry_hunt(state, candle_id)
                log_trade(
                    f"Entry hunt ended for {candle_slug(candle_id)} "
                    f"(sec {hunt_sec} > {hunt_until})"
                )
        return False

    if entry_blocked(state, candle_id):
        log_at = state.setdefault("_entry_block_log", {})
        if not log_at.get(str(candle_id)):
            until = float((state.get("entry_cooldown") or {}).get(str(candle_id), 0))
            log_trade(
                f"Entry cooldown active on {candle_slug(candle_id)} "
                f"for {max(0.0, until - time.time()):.0f}s more"
            )
            log_at[str(candle_id)] = True
        return False

    allows, cap_usdc = capital_allows_trading(trader=trader, state=state, paper=False)
    if not allows:
        return False

    market = pm.get_market_for_candle(candle_id)
    if not market:
        return False

    if is_retrade:
        snap = reentry
        prediction = reentry_prediction_snapshot(reentry, candle_id)
        floor_ask, cap_ask = buy_edge_bounds(reentry)
        leg_kind = "retrade"
    else:
        snap = entry_hunt
        prediction = entry_hunt_prediction_snapshot(entry_hunt, candle_id)
        floor_ask, cap_ask = buy_edge_bounds(None)
        leg_kind = "entry"

    pred_dir = int(snap.get("pred_dir", prediction.get("pred_dir", 0)))
    up_t, down_t = pm.get_token_ids(market)
    hunt_token = up_t if pred_dir == 1 else down_t
    if not hunt_token:
        return False

    # Same double-REST validation as buy_market — avoids "looks in band" but FOK never fires.
    validated_ask = pm.get_validated_entry_ask(
        hunt_token, floor_ask=floor_ask, cap_ask=cap_ask
    )
    if validated_ask is None:
        if ENTRY_REST_ONLY:
            _, raw_ask = pm.get_rest_best_quotes(hunt_token)
        else:
            _, raw_ask = pm.get_best_quotes(hunt_token)
        touch_entry_hunt_min_ask(state, candle_id, raw_ask)
        log_at = state.setdefault("_buy_wait_log", {})
        wkey = f"{candle_id}:{leg_kind}"
        if raw_ask is not None and not log_at.get(wkey):
            if raw_ask < floor_ask:
                reason = (
                    f"buy ask {pm.fmt_cents(raw_ask)} < floor {pm.fmt_cents(floor_ask)}"
                )
            elif raw_ask > cap_ask:
                reason = (
                    f"buy ask {pm.fmt_cents(raw_ask)} > max {pm.fmt_cents(cap_ask)}"
                )
            else:
                reason = (
                    f"ask {pm.fmt_cents(raw_ask)} in band but not stable for FOK "
                    f"(need 2 matching REST reads)"
                )
            log_trade(
                f"{leg_kind.capitalize()} waiting: {reason} — "
                f"sec={hunt_sec} until {hunt_until}s"
            )
            log_at[wkey] = True
        return False

    side = "UP" if pred_dir == 1 else "DOWN"
    entry_num = entries + 1
    conf = prediction_confidence(prediction)
    log_trade(
        f"Execute LIVE {leg_kind} {entry_num}/{MAX_TRADES_PER_CANDLE}: "
        f"{side} @ ${validated_ask:.3f} (conf {conf:.1%}, "
        f"band {pm.fmt_cents(floor_ask)}-{pm.fmt_cents(cap_ask)}, validated REST)"
    )
    order_id = execute_live_trade(
        trader,
        market,
        side,
        state,
        prediction,
        min_entry_ask=floor_ask,
        validated_ask=validated_ask,
    )
    if order_id:
        mark_candle_used(state, candle_id)
        bump_trade_count(state, candle_id)
        if is_retrade:
            pop_reentry_ready(state, candle_id)
        else:
            pop_entry_hunt(state, candle_id)
        state.get("_buy_wait_log", {}).pop(f"{candle_id}:{leg_kind}", None)
        state.get("_retrade_wait_log", {}).pop(str(candle_id), None)
        state.get("_entry_block_log", {}).pop(str(candle_id), None)
        save_state(state)
        return True
    log_trade(
        f"LIVE {leg_kind} order failed after validated ask "
        f"{pm.fmt_cents(validated_ask)} — retrying"
    )
    state.get("_buy_wait_log", {}).pop(f"{candle_id}:{leg_kind}", None)
    return False


def try_live_retrade_tick(
    state: dict,
    trader: PolymarketTrader,
    pm: PolymarketPublic,
    *,
    candle_id: int,
    hunt_sec: int,
) -> bool:
    """Backward-compatible wrapper — retrade + first-entry hunts use try_live_buy_tick."""
    return try_live_buy_tick(
        state, trader, pm, candle_id=candle_id, hunt_sec=hunt_sec
    )


def _finalize_candle_unless_retrade_pending(
    state: dict, candle_open_ms: int, pred_dir: int, *, trade: dict | None = None
) -> None:
    """Keep edge scan alive while a same-candle retrade is still allowed."""
    cid = int(candle_open_ms or 0)
    if cid <= 0:
        return
    if (
        REENTRY_AFTER_STOP_ENABLED
        and trade_count_for_candle(state, cid) < MAX_TRADES_PER_CANDLE
    ):
        set_reentry_ready(state, cid, int(pred_dir), trade=trade)
        return
    finalize_candle_5m_edge_scan(state, cid)


def arm_retrade_hunt(
    state: dict,
    armed: dict[int, dict],
    candle_id: int,
    prediction: dict | None,
    *,
    hunt_until: int,
    entries: int,
) -> bool:
    """Arm ask-band hunt for a pending retrade (direction locked; no live 90% re-check)."""
    reentry_now = get_reentry_ready(state, candle_id)
    if reentry_now is None:
        return False
    if candle_id in armed and armed[candle_id].get("is_reentry"):
        return True
    rd = int(reentry_now.get("pred_dir", 0))
    direction = "UP" if rd == 1 else "DOWN"
    floor_ask, cap_ask = buy_edge_bounds(reentry_now)
    pred_use = dict(prediction) if prediction else {"candle_open_ms": candle_id}
    pred_use["pred_dir"] = rd
    if pred_use.get("candle_open_ms") is None:
        pred_use["candle_open_ms"] = candle_id
    armed[candle_id] = {
        "prediction": pred_use,
        "conf": max(prediction_confidence(pred_use), MIN_CONFIDENCE),
        "min_ask": None,
        "blocked_logged": False,
        "traded": False,
        "edge_cap": cap_ask,
        "edge_floor": floor_ask,
        "is_reentry": True,
    }
    nxt = int(reentry_now.get("next_entry_num") or entries + 1)
    log_trade(
        f"Hunting retrade {nxt}/{MAX_TRADES_PER_CANDLE} on "
        f"{candle_slug(candle_id)} — ask "
        f"{PolymarketPublic.fmt_cents(floor_ask)}-"
        f"{PolymarketPublic.fmt_cents(cap_ask)} "
        f"(locked {direction}, hunt until {hunt_until}s)"
    )
    return True


def pop_reentry_ready(state: dict, candle_open_ms: int) -> dict | None:
    return (state.get("reentry_ready") or {}).pop(str(candle_open_ms), None)


def get_reentry_ready(state: dict, candle_open_ms: int) -> dict | None:
    return (state.get("reentry_ready") or {}).get(str(candle_open_ms))


def buy_edge_bounds(reentry: dict | None) -> tuple[float, float]:
    """Min/max Polymarket buy ask allowed for the next leg."""
    if reentry is not None:
        return REENTRY_MIN_EDGE_PRICE, REENTRY_MAX_EDGE_PRICE
    return MIN_ENTRY_EDGE_PRICE, MAX_EDGE_PRICE


def _edge_track_snapshot(
    edge: float | None,
    *,
    sec_into: int | None,
    ts_utc: str | None = None,
    bid: float | None = None,
    ask: float | None = None,
) -> dict:
    cents = round(float(edge) * 100) if edge is not None else None
    out = {
        "edge": edge,
        "edge_cents": cents,
        "sec_into": sec_into,
        "at_utc": ts_utc or datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
    }
    if bid is not None:
        out["bid"] = bid
        out["bid_cents"] = round(float(bid) * 100)
    if ask is not None:
        out["ask"] = ask
        out["ask_cents"] = round(float(ask) * 100)
    return out


def _update_min_max(scan: dict, snap: dict, track_val: float, prefix: str = "") -> None:
    key_min = f"min{prefix}"
    key_max = f"max{prefix}"
    cur_min = (scan.get(key_min) or {}).get("edge")
    cur_max = (scan.get(key_max) or {}).get("edge")
    if cur_min is None or track_val < float(cur_min):
        scan[key_min] = snap
    if cur_max is None or track_val > float(cur_max):
        scan[key_max] = snap


def start_candle_5m_edge_scan(
    state: dict,
    *,
    candle_open_ms: int,
    side: str,
    pred_dir: int,
    token_id: str,
    sec_into: int | None,
) -> None:
    """Track predicted-side Polymarket edge for the entire 5m candle (0–300s)."""
    key = str(candle_open_ms)
    existing = (state.get("candle_5m_edge") or {}).get(key)
    if existing and existing.get("token_id"):
        return
    state.setdefault("candle_5m_edge", {})[key] = {
        "candle_open_ms": candle_open_ms,
        "side": side,
        "pred_dir": int(pred_dir),
        "token_id": token_id,
        "scan_from_sec": sec_into,
        "scan_until_sec": CANDLE_LENGTH_SEC,
        "min": None,
        "max": None,
        "min_bid": None,
        "max_bid": None,
        "last": None,
        "sample_count": 0,
    }


def tick_candle_5m_edge_scan(
    state: dict,
    pm: PolymarketPublic,
    candle_open_ms: int,
    sec_into: int | None,
) -> dict | None:
    """Sample UI mid + bid/ask on predicted side until candle ends."""
    if sec_into is None or sec_into > CANDLE_LENGTH_SEC:
        return None
    scan = (state.get("candle_5m_edge") or {}).get(str(candle_open_ms))
    if not scan:
        return None
    token_id = scan.get("token_id")
    if not token_id:
        return scan
    edge, bid, ask = pm.get_position_edge_price(token_id)
    ui_mid = edge
    if ui_mid is None and bid is not None and ask is not None:
        ui_mid = (bid + ask) / 2
    track_mid = ui_mid if ui_mid is not None else edge
    if track_mid is None and bid is None and ask is None:
        return scan
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    lo_val = track_mid if track_mid is not None else bid
    hi_val = track_mid if track_mid is not None else ask
    if bid is not None:
        lo_val = bid if lo_val is None else min(float(lo_val), float(bid))
    if ask is not None:
        hi_val = ask if hi_val is None else max(float(hi_val), float(ask))
    if lo_val is not None:
        lo_snap = _edge_track_snapshot(
            float(lo_val), sec_into=sec_into, ts_utc=ts, bid=bid, ask=ask
        )
        cur_min = (scan.get("min") or {}).get("edge")
        if cur_min is None or float(lo_val) < float(cur_min):
            scan["min"] = lo_snap
    if hi_val is not None:
        hi_snap = _edge_track_snapshot(
            float(hi_val), sec_into=sec_into, ts_utc=ts, bid=bid, ask=ask
        )
        cur_max = (scan.get("max") or {}).get("edge")
        if cur_max is None or float(hi_val) > float(cur_max):
            scan["max"] = hi_snap
    if track_mid is not None:
        scan["last"] = _edge_track_snapshot(
            float(track_mid), sec_into=sec_into, ts_utc=ts, bid=bid, ask=ask
        )
    scan["sample_count"] = int(scan.get("sample_count") or 0) + 1
    return scan


def ensure_candle_5m_edge_scan(
    state: dict,
    pm: PolymarketPublic,
    market: dict,
    prediction: dict,
    sec_into: int | None,
) -> None:
    """Start full-candle edge scan on predicted side (once per candle)."""
    cid = int(prediction["candle_open_ms"])
    pred_dir = int(prediction.get("pred_dir", 1 if prediction.get("pred_proba", 0.5) >= 0.5 else 0))
    side = "UP" if pred_dir == 1 else "DOWN"
    up_t, down_t = pm.get_token_ids(market)
    token_id = up_t if pred_dir == 1 else down_t
    if not token_id:
        return
    start_candle_5m_edge_scan(
        state,
        candle_open_ms=cid,
        side=side,
        pred_dir=pred_dir,
        token_id=token_id,
        sec_into=sec_into,
    )


def run_paper_candle_edge_scans(
    state: dict,
    pm: PolymarketPublic,
    candle_open_ms: int | None,
    sec_into: int | None,
) -> None:
    """Tick full-candle edge scan(s) and mirror stats onto paper rows for this candle."""
    if not candle_open_ms or sec_into is None:
        return
    cm = int(candle_open_ms)
    scan = tick_candle_5m_edge_scan(state, pm, cm, sec_into)
    if scan:
        attach_candle_5m_edge_to_trades(state, cm, scan)
    if sec_into >= CANDLE_LENGTH_SEC:
        finalize_candle_5m_edge_scan(state, cm)


def paper_has_open_positions(state: dict) -> bool:
    return any(p.get("status") == "OPEN" for p in state.get("pending_positions", []))


def attach_candle_5m_edge_to_trades(state: dict, candle_open_ms: int, scan: dict) -> None:
    """Copy full-candle edge stats onto every paper leg for this candle."""
    snap = {
        "side": scan.get("side"),
        "min": scan.get("min"),
        "max": scan.get("max"),
        "min_bid": scan.get("min_bid"),
        "max_bid": scan.get("max_bid"),
        "scan_from_sec": scan.get("scan_from_sec"),
        "scan_until_sec": scan.get("scan_until_sec"),
        "sample_count": scan.get("sample_count"),
    }
    for bucket in (
        state.get("paper_trades", []),
        state.get("pending_positions", []),
        state.get("trades", []),
    ):
        for row in bucket:
            if int(row.get("candle_open_ms", 0)) == int(candle_open_ms):
                row["candle_5m_edge"] = snap


def finalize_candle_5m_edge_scan(
    state: dict,
    candle_open_ms: int,
    pos: dict | None = None,
) -> dict | None:
    scan = (state.get("candle_5m_edge") or {}).pop(str(candle_open_ms), None)
    if not scan:
        return None
    scan["finalized_sec"] = scan.get("last", {}).get("sec_into")
    attach_candle_5m_edge_to_trades(state, candle_open_ms, scan)
    if pos is not None:
        pos["candle_5m_edge"] = {
            "side": scan.get("side"),
            "min": scan.get("min"),
            "max": scan.get("max"),
            "min_bid": scan.get("min_bid"),
            "max_bid": scan.get("max_bid"),
        }
    hist = state.setdefault("candle_5m_edge_history", [])
    hist.append(scan)
    state["candle_5m_edge_history"] = hist[-40:]
    save_state(state)
    return scan


# Legacy names (same 5m scan API)
def start_candle_edge_watch(state, *, candle_open_ms, side, entry_price=None, sec_into=None, pred_dir=None, token_id=None, **kw):
    if token_id and pred_dir is not None:
        start_candle_5m_edge_scan(
            state,
            candle_open_ms=candle_open_ms,
            side=side,
            pred_dir=int(pred_dir),
            token_id=token_id,
            sec_into=sec_into,
        )


tick_candle_edge_watch = tick_candle_5m_edge_scan
finalize_candle_edge_watch = finalize_candle_5m_edge_scan


def open_live_trades(state: dict) -> list[dict]:
    return [t for t in state.get("trades", []) if t.get("status") == "OPEN"]


def blocks_live_entry(state: dict, candle_open_ms: int) -> tuple[bool, str | None]:
    """Whether a new buy on this candle is blocked by an existing OPEN leg.

  Only same-candle OPEN blocks re-entry; a prior candle still exiting must not
  freeze hunts on the current 90%+ signal.
    """
    cid = int(candle_open_ms or 0)
    if _open_leg_on_candle(state, cid):
        return True, f"OPEN leg already on {candle_slug(cid)}"
    opens = open_live_trades(state)
    if len(opens) >= MAX_CONCURRENT_OPEN_LEGS:
        slugs = ", ".join(candle_slug(int(t.get("candle_open_ms") or 0)) for t in opens[:3])
        return (
            True,
            f"{len(opens)} OPEN leg(s) (max {MAX_CONCURRENT_OPEN_LEGS}): {slugs}",
        )
    return False, None


def touch_entry_hunt_min_ask(state: dict, candle_open_ms: int, ask: float | None) -> None:
    """Track lowest REST ask during disk-backed hunt (survives main-loop OPEN skips)."""
    if ask is None:
        return
    key = str(int(candle_open_ms))
    eh = (state.get("entry_hunt") or {}).get(key)
    if not eh:
        return
    prev = eh.get("min_ask")
    a = float(ask)
    if prev is None or a < float(prev):
        eh["min_ask"] = a
    floor_ask, cap_ask = buy_edge_bounds(None)
    if _entry_price_in_band(a, floor=floor_ask) and a <= cap_ask:
        eh["saw_in_band_ask"] = True


def trade_monitor_window_sec() -> int:
    """Monitor stop-loss until this many seconds after candle open (covers full 5m + book)."""
    return int(os.environ.get("TRADE_MONITOR_MAX_AGE_SEC", "1800"))


def _liquidate_orphan_shares(
    trader: PolymarketTrader,
    token_id: str,
    shares: float,
    *,
    side: str,
    edge: float | None,
    slug: str,
    fill_avg: float | None = None,
) -> bool:
    """Shares in wallet but not bot OPEN — liquidate if fill or quote is outside 65–75¢."""
    sh = trader._floor_shares(shares)
    if sh < 0.01:
        return False
    if fill_avg is not None and not _entry_price_in_band(float(fill_avg)):
        log_trade(
            f"WALLET orphan {side} {sh:.2f} sh filled @ "
            f"{PolymarketPublic.fmt_cents(fill_avg)} outside "
            f"{PolymarketPublic.fmt_cents(MIN_ENTRY_EDGE_PRICE)}-"
            f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)} — emergency sell ({slug})"
        )
        emergency_liquidate_shares(
            trader,
            token_id,
            reason=f"orphan fill {PolymarketPublic.fmt_cents(fill_avg)} outside band",
        )
        return True
    ask = trader.get_best_ask(token_id)
    edge_px = float(edge or ask or 0)
    in_band = _entry_price_in_band(ask or edge_px)
    if in_band and (ask is None or ask >= MIN_ENTRY_EDGE_PRICE):
        log_trade(
            f"WALLET orphan {side} {sh:.2f} sh in-band @ "
            f"{PolymarketPublic.fmt_cents(ask or edge_px)} ({slug}) — not auto-entry"
        )
        return False
    log_trade(
        f"WALLET orphan {side} {sh:.2f} sh OUT OF BAND "
        f"(edge={PolymarketPublic.fmt_cents(edge_px)} ask={PolymarketPublic.fmt_cents(ask)}) "
        f"— emergency sell ({slug})"
    )
    emergency_liquidate_shares(
        trader, token_id, reason=f"orphan quote {PolymarketPublic.fmt_cents(edge_px)} outside band"
    )
    return True


_WALLET_ADOPT_AT = 0.0


def adopt_wallet_stop_legs(
    state: dict,
    trader: PolymarketTrader,
    pm: PolymarketPublic,
    *,
    status: dict | None = None,
    force: bool = False,
) -> bool:
    """BUY filled on CLOB but no OPEN leg in state — adopt so 55¢ stop / last-3s still run."""
    global _WALLET_ADOPT_AT
    now = time.time()
    if not force and now - _WALLET_ADOPT_AT < WALLET_ADOPT_INTERVAL_SEC:
        return False
    _WALLET_ADOPT_AT = now
    if status is None:
        status = _cached_predictor_status()
    now_candle = int(status.get("current_candle_open_ms", 0) or 0)
    scan = set(active_candle_ids_for_wallet_scan(now_candle))
    for t in state.get("trades", []):
        if t.get("candle_open_ms"):
            scan.add(int(t["candle_open_ms"]))
    dirty = False
    for candle_ms in sorted(scan, reverse=True):
        if not candle_ms:
            continue
        if trade_seconds_into(candle_ms) > CANDLE_LENGTH_SEC + 120:
            continue
        market = pm.get_market_for_candle(candle_ms)
        if not market:
            continue
        slug = market.get("slug", "")
        up_id, down_id = pm.get_token_ids(market)
        meta = trader.get_market_meta(market)
        buy_since = (candle_ms / 1000.0) + SIGNAL_SEC_MIN - 60
        for side, token_id in (("UP", up_id), ("DOWN", down_id)):
            if not token_id:
                continue
            legs = [
                t
                for t in state.get("trades", [])
                if int(t.get("candle_open_ms") or 0) == candle_ms
                and str(t.get("side")) == side
            ]
            if any(t.get("status") == "OPEN" for t in legs):
                continue
            sh = trader.token_balance_shares(token_id, force=True)
            if sh < 0.01:
                continue
            fill = realized_buy_avg(trader, token_id, since_ts=buy_since)
            if fill:
                fill_px, filled_sh = fill
                shares = trader._floor_shares(min(sh, filled_sh))
            else:
                fill_px = TRADE_SIZE_USDC / sh if sh > 0 else 0.5
                shares = trader._floor_shares(sh)
            if not _entry_price_in_band(fill_px):
                log_trade(
                    f"Wallet {side} {shares:.2f} sh @ "
                    f"{PolymarketPublic.fmt_cents(fill_px)} outside "
                    f"{PolymarketPublic.fmt_cents(MIN_ENTRY_EDGE_PRICE)}-"
                    f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)} — "
                    f"emergency sell, NOT adopting ({slug})"
                )
                emergency_liquidate_shares(
                    trader,
                    token_id,
                    reason=f"wallet fill {PolymarketPublic.fmt_cents(fill_px)} outside band",
                )
                dirty = True
                continue
            if legs:
                leg = legs[-1]
                leg["status"] = "OPEN"
                leg["token_id"] = token_id
                leg["shares"] = shares
                leg["price"] = fill_px
                leg.pop("exit_reason", None)
                leg.pop("exit_price", None)
                leg.pop("closed_at", None)
                leg.pop("pnl_usdc", None)
                leg["opened_at"] = time.time()
                leg["balance_grace_until"] = leg["opened_at"] + POST_BUY_BALANCE_GRACE_SEC
                leg["reopened_from_wallet"] = True
                dirty = True
                log_trade(
                    f"Reopened {side} {shares:.2f} sh @ "
                    f"{PolymarketPublic.fmt_cents(fill_px)} — wallet still holds shares "
                    f"({slug})"
                )
                trader.seed_token_balance_cache(token_id, shares)
                continue
            opened = time.time()
            pred_dir = 1 if side == "UP" else 0
            state["trades"].append(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "opened_at": opened,
                    "balance_grace_until": opened + POST_BUY_BALANCE_GRACE_SEC,
                    "candle_open_ms": candle_ms,
                    "market": slug,
                    "condition_id": meta.get("condition_id"),
                    "neg_risk": meta.get("neg_risk", False),
                    "side": side,
                    "token_id": token_id,
                    "price": fill_px,
                    "shares": shares,
                    "size_usdc": TRADE_SIZE_USDC,
                    "pred_dir": pred_dir,
                    "status": "OPEN",
                    "adopted_from_wallet": True,
                }
            )
            dirty = True
            bump_trade_count(state, candle_ms)
            mark_candle_used(state, candle_ms)
            log_trade(
                f"Adopted wallet {side} {shares:.2f} sh @ "
                f"{PolymarketPublic.fmt_cents(fill_px)} for stop monitoring ({slug})"
            )
            trader.seed_token_balance_cache(token_id, shares)
            bf = state.get("buy_in_flight") or {}
            if int(bf.get("candle_id") or 0) == int(candle_ms):
                state.pop("buy_in_flight", None)
    return dirty


def sync_wallet_open_positions(state: dict, trader: PolymarketTrader) -> int:
    """Adopt wallet orphans for stop monitoring; liquidate out-of-band strays."""
    normalize_state(state)
    pm = PolymarketPublic()
    if adopt_wallet_stop_legs(state, trader, pm):
        save_state(state)
    now = time.time()
    if now - trader._last_wallet_sync_at < WALLET_SYNC_INTERVAL_SEC:
        return 0
    trader._last_wallet_sync_at = now
    open_token_ids = {
        t.get("token_id")
        for t in state["trades"]
        if t.get("status") == "OPEN" and t.get("token_id")
    }
    status = _cached_predictor_status()
    now_candle = int(status.get("current_candle_open_ms", 0) or 0)
    scan_candles: set[int] = set()
    if now_candle:
        scan_candles.add(now_candle)
    for t in state.get("trades", []):
        if t.get("status") == "OPEN" and t.get("candle_open_ms"):
            scan_candles.add(int(t["candle_open_ms"]))
    liquidated = 0
    for candle_ms in scan_candles:
        market = trader.get_market_for_candle(int(candle_ms))
        if not market:
            continue
        up_id, down_id = trader.get_token_ids(market)
        stopped_tokens = _stopped_token_ids(state)
        slug = market.get("slug", "")
        for side, token_id in (("UP", up_id), ("DOWN", down_id)):
            if not token_id or token_id in open_token_ids:
                continue
            if token_id in stopped_tokens:
                continue
            shares = trader.token_balance_shares(token_id)
            if shares < 0.01:
                continue
            buy_since = (int(candle_ms) / 1000.0) + SIGNAL_SEC_MIN - 60
            fill = realized_buy_avg(trader, token_id, since_ts=buy_since)
            fill_avg = fill[0] if fill else None
            edge, _, _ = trader.get_position_edge_price(token_id)
            if _liquidate_orphan_shares(
                trader,
                token_id,
                shares,
                side=side,
                edge=edge,
                slug=slug,
                fill_avg=fill_avg,
            ):
                liquidated += 1
    return liquidated


def _close_expired_unsold_leg(
    state: dict,
    trade: dict,
    *,
    actual_dir: int | None = None,
) -> None:
    """Book a leg we failed to cash out — never silent EXPIRED -$1 without exit_reason."""
    stake = float(trade.get("size_usdc", TRADE_SIZE_USDC))
    entry = float(trade.get("price") or trade.get("entry_price") or 0)
    pred_dir = int(trade.get("pred_dir", 1 if trade.get("side") == "UP" else 0))
    cid = int(trade.get("candle_open_ms") or 0)
    trade["closed_at"] = datetime.now(timezone.utc).isoformat()
    if actual_dir is not None and pred_dir == int(actual_dir):
        shares = float(trade.get("shares") or (stake / entry if entry > 0 else 0))
        pnl = round(shares * 1.0 - stake, 4)
        trade["status"] = "WON"
        trade["exit_price"] = 1.0
        trade["exit_reason"] = "resolved-win-redeem"
        trade["pnl_usdc"] = pnl
    else:
        trade["status"] = "LOST"
        trade["exit_price"] = 0.0
        trade["exit_reason"] = "expired-unsold-loss"
        trade["pnl_usdc"] = round(-stake, 4)
    _record_live_leg_pnl(state, float(trade["pnl_usdc"]))
    if cid:
        finalize_candle_5m_edge_scan(state, cid)
    log_trade(
        f"LIVE leg {trade.get('side')} closed unsold — "
        f"{trade['exit_reason']} pnl=${trade['pnl_usdc']:+.2f}"
    )


def _force_rule_a_sell(
    state: dict,
    trade: dict,
    trader: PolymarketTrader,
    *,
    token_id: str,
    trade_sec: int,
) -> bool:
    """Rule A / post-candle mandatory sell — bypasses wallet-flat skip paths."""
    if _try_close_wallet_flat_leg(state, trade, trader, token_id=token_id):
        return True
    cid = int(trade.get("candle_open_ms") or 0)
    shares = open_leg_effective_shares(trader, trade, token_id, trade_sec)
    if shares < 0.01:
        return False
    entry = float(trade.get("price") or trade.get("entry_price") or 0.5)
    bid, ask = trader.get_stop_quotes(token_id)
    ui_mid = (bid + ask) / 2 if bid is not None and ask is not None else (bid or ask)
    timed_exit = trade_sec >= PAPER_FORCE_EXIT_SEC or trade_sec >= CANDLE_LENGTH_SEC
    log_trade(
        f"RULE-A cash-out {trade.get('side')} sec={trade_sec} "
        f"({candle_slug(cid)}) — {shares:.2f} sh, "
        f"bid={PolymarketPublic.fmt_cents(bid)}"
    )
    sell_id = trader.sell_market(token_id, shares, urgent=True, mode="mandatory")
    trade["last_sell_attempt_at"] = time.time()
    if sell_id == "BOOK_CLOSED":
        return _settle_open_leg_when_book_closed(
            state, trade, trader, token_id=token_id
        )
    if not sell_id:
        log_error(
            f"RULE-A SELL failed sec={trade_sec} for {shares:.2f} sh — retry next poll"
        )
        return False
    trade["last_sell_order_id"] = str(sell_id)
    sell_since = float(trade.get("opened_at") or time.time()) - 5
    last_sell_at = float(trade.get("last_sell_attempt_at") or 0)
    if last_sell_at > 0:
        sell_since = max(sell_since, last_sell_at - 15.0)
    exit_px = float(bid or ui_mid or entry or STOP_LOSS_MIN_SELL_PRICE)
    booked_px = exit_px
    for _ in range(8):
        sold = realized_sell_avg(trader, token_id, since_ts=sell_since)
        if sold is not None:
            booked_px, sold_sh = sold
            if sold_sh > 0:
                shares = sold_sh
            break
        time.sleep(0.12)
    exit_px = booked_px
    reason = "time-exit" if timed_exit else "stop-loss"
    _close_live_leg_stopped(
        state,
        trade,
        exit_price=exit_px,
        exit_bid=bid,
        exit_order_id=str(sell_id),
        reason=reason,
    )
    log_trade(f"RULE-A closed pnl=${trade.get('pnl_usdc', 0):+.2f} ({str(sell_id)[:16]}…)")
    return True


def expire_stale_open_trades(
    state: dict,
    trader: PolymarketTrader | None = None,
    *,
    status: dict | None = None,
) -> None:
    """Close OPEN legs only after post-candle grace + extra buffer — never mid-candle."""
    now_ms = int(time.time() * 1000)
    stale_after_ms = (POST_CANDLE_SELL_GRACE_SEC + 600) * 1000
    if status is None:
        status = get_predictor_status() or {}
    now_candle = int(status.get("current_candle_open_ms", 0) or 0)
    changed = False
    for trade in list(state.get("trades", [])):
        if trade.get("status") != "OPEN":
            continue
        ms = trade.get("candle_open_ms")
        if not ms:
            continue
        cid = int(ms)
        if cid == now_candle:
            continue
        candle_end_ms = cid + CANDLE_LENGTH_SEC * 1000
        if now_ms < candle_end_ms + stale_after_ms:
            continue
        token_id = trade.get("token_id")
        if not token_id and trader is not None:
            token_id = backfill_open_trade_token(trade, PolymarketPublic())
            if token_id:
                trade["token_id"] = token_id
                changed = True
        trade_sec = trade_seconds_into(cid) if _candle_open_is_live_ms(cid) else 9999
        if trader is not None and token_id:
            if _try_close_wallet_flat_leg(state, trade, trader, token_id=token_id):
                changed = True
                continue
            sh = open_leg_effective_shares(trader, trade, token_id, trade_sec)
            if sh >= 0.01:
                log_trade(
                    f"Stale OPEN {trade.get('side')} still holds {sh:.2f} sh — "
                    f"RULE-A retry before close ({candle_slug(cid)})"
                )
                if _force_rule_a_sell(state, trade, trader, token_id=token_id, trade_sec=trade_sec):
                    changed = True
                continue
        rdir = resolved_actual_dir(cid)
        if rdir is not None:
            if trader is not None and token_id:
                sh = trader.token_balance_shares(token_id, force=True)
                if sh >= 0.01:
                    settle_resolved_leg(state, trade, trader, actual_dir=rdir)
                    changed = True
                    continue
            _close_expired_unsold_leg(state, trade, actual_dir=rdir)
            changed = True
            continue
        _close_expired_unsold_leg(state, trade, actual_dir=None)
        changed = True
    if changed:
        save_state(state)


def _cached_predictor_status() -> dict:
    """Avoid 15s predictor hangs stalling the stop-loss thread."""
    global _PREDICTOR_STATUS_CACHE
    now = time.time()
    cached = _PREDICTOR_STATUS_CACHE
    if cached and now - cached[0] < PREDICTOR_STATUS_CACHE_SEC:
        return cached[1]
    status = get_predictor_status() or {}
    _PREDICTOR_STATUS_CACHE = (now, status)
    return status


def stop_trigger_threshold(entry_price: float | None = None) -> float:
    """Bid at/below this fires cash-out (anticipate 3¢ above 55¢ + entry drop floor)."""
    floor = STOP_LOSS_PRICE + STOP_LOSS_ANTICIPATE
    if entry_price and entry_price > 0:
        entry_stop = float(entry_price) - STOP_LOSS_MAX_DROP_FROM_ENTRY
        floor = min(floor, max(STOP_LOSS_PRICE, entry_stop) + STOP_LOSS_ANTICIPATE)
    return floor


def should_trigger_stop_loss(
    *,
    ui_mid: float | None,
    bid: float | None,
    entry_price: float | None = None,
) -> bool:
    """Cash out when sellable bid (primary) or UI mid hits stop threshold."""
    threshold = stop_trigger_threshold(entry_price)
    if STOP_LOSS_USE_BID and bid is not None and bid <= threshold:
        return True
    if STOP_LOSS_USE_UI_MID and ui_mid is not None and ui_mid <= threshold:
        return True
    return False


def _candle_open_is_live_ms(candle_open_ms: int) -> bool:
    """Real Polymarket candle ids are ms timestamps (2021+); tests use small ints."""
    return int(candle_open_ms or 0) >= 1_000_000_000_000


def trade_seconds_into(candle_open_ms: int) -> int:
    """Seconds into a candle from wall clock (ms open timestamp)."""
    cid = int(candle_open_ms or 0)
    if not _candle_open_is_live_ms(cid):
        return -1
    return max(0, (int(time.time() * 1000) - cid) // 1000)


def active_candle_ids_for_wallet_scan(
    now_candle: int, *, lookback: int | None = None
) -> list[int]:
    """Current + recent 5m candles — catch wallet orphans after OPEN save missed."""
    cid = int(now_candle or 0)
    if not _candle_open_is_live_ms(cid):
        return []
    n = max(1, int(lookback or WALLET_SCAN_CANDLES))
    step = CANDLE_LENGTH_SEC * 1000
    return [cid - i * step for i in range(n)]


def in_mandatory_cashout_window(
    sec_into: int, candle_open_ms: int, now_candle: int
) -> bool:
    """Last FORCE_EXIT_LAST_SEC of the 5m candle — must cash out (sec ≥ 297 on a 300s candle)."""
    if PAPER_FORCE_EXIT_SEC < 0:
        return False
    return (
        sec_into >= PAPER_FORCE_EXIT_SEC
        and int(candle_open_ms or 0) == int(now_candle)
    )


def in_mandatory_cashout_window_for_trade(
    candle_open_ms: int,
    *,
    predictor_sec: int = -1,
    predictor_candle: int = 0,
) -> bool:
    """Last FORCE_EXIT_LAST_SEC for this leg — wall-clock on live candles; predictor for tests."""
    if PAPER_FORCE_EXIT_SEC < 0:
        return False
    cid = int(candle_open_ms or 0)
    if _candle_open_is_live_ms(cid):
        sec = trade_seconds_into(cid)
    elif int(predictor_candle or 0) == cid and predictor_sec >= 0:
        sec = predictor_sec
    else:
        return False
    return PAPER_FORCE_EXIT_SEC <= sec < CANDLE_LENGTH_SEC


def open_leg_trade_sec(
    trade: dict,
    *,
    predictor_sec: int = -1,
    predictor_candle: int = 0,
) -> int:
    """Seconds into this leg's candle (wall clock on live candles)."""
    cid = int(trade.get("candle_open_ms") or 0)
    if _candle_open_is_live_ms(cid):
        return trade_seconds_into(cid)
    if int(predictor_candle or 0) == cid and predictor_sec >= 0:
        return predictor_sec
    return -1


def open_leg_requires_rule_a(
    trade_sec: int,
    candle_open_ms: int,
    *,
    predictor_sec: int = -1,
    predictor_candle: int = 0,
) -> bool:
    """Rule A (sec ≥297) and post-candle grace — must attempt unconditional cash-out."""
    if trade_sec < 0:
        return False
    if in_mandatory_cashout_window_for_trade(
        candle_open_ms,
        predictor_sec=predictor_sec,
        predictor_candle=predictor_candle,
    ):
        return True
    return trade_sec >= CANDLE_LENGTH_SEC


def open_leg_effective_shares(
    trader: PolymarketTrader,
    trade: dict,
    token_id: str,
    trade_sec: int,
) -> float:
    """Share count for exits — never 0 when we recorded a fill (stale balance API)."""
    recorded = float(trade.get("shares") or 0)
    entry = float(trade.get("price") or trade.get("entry_price") or 0)
    stake = float(trade.get("size_usdc", TRADE_SIZE_USDC))
    est = round(stake / entry, 2) if entry > 0 else 0.0
    near_exit = (
        trade_sec >= BALANCE_CACHE_EXIT_FLUSH_SEC
        or trade_sec >= PAPER_FORCE_EXIT_SEC - 5
        or trade_sec >= CANDLE_LENGTH_SEC
    )
    if near_exit:
        trader._invalidate_balance_cache()
    sh = _wallet_shares_for_open_leg(trader, token_id, trade, trade_sec=trade_sec)
    if sh < 0.01 and (recorded >= 0.01 or est >= 0.01):
        sh = max(recorded, est)
    return trader._floor_shares(sh) if sh >= 0.01 else 0.0


def trade_is_past_candle(
    candle_open_ms: int,
    *,
    predictor_sec: int = -1,
    predictor_candle: int = 0,
) -> bool:
    """True when this leg's candle has ended (wall-clock on live candles)."""
    cid = int(candle_open_ms or 0)
    if cid <= 0:
        return False
    if _candle_open_is_live_ms(cid):
        return trade_seconds_into(cid) >= CANDLE_LENGTH_SEC
    pc = int(predictor_candle or 0)
    return pc > 0 and cid != pc


def hunt_sec_into(candle_open_ms: int, predictor_sec: int) -> int:
    """Seconds into candle for entry/re-entry hunts — wall-clock on live candles."""
    cid = int(candle_open_ms or 0)
    if _candle_open_is_live_ms(cid):
        s = trade_seconds_into(cid)
        if s >= 0:
            return s
    return int(predictor_sec)


def leg_cashout_due(
    *,
    sec_into: int,
    candle_open_ms: int,
    now_candle: int,
    ui_mid: float | None,
    bid: float | None,
    entry_price: float | None = None,
) -> tuple[bool, bool]:
    """Return (should_cash_out, mandatory_last_N_seconds)."""
    mandatory = in_mandatory_cashout_window(sec_into, candle_open_ms, now_candle)
    if mandatory:
        return True, True
    if should_trigger_stop_loss(ui_mid=ui_mid, bid=bid, entry_price=entry_price):
        return True, False
    return False, False


def _stop_cashout_limit_price(
    bid: float | None,
    ui_mid: float | None = None,
    edge: float | None = None,
    *,
    allow_sub_floor: bool = False,
) -> float:
    """FOK sell limit for a stop: 50¢–55¢ band; sub-floor only when book bid is already below floor."""
    ref = bid if bid is not None else (ui_mid if ui_mid is not None else edge)
    floor = float(STOP_LOSS_MIN_SELL_PRICE)
    cap = float(STOP_LOSS_PRICE)
    if ref is None:
        return floor
    px = float(ref)
    if px >= floor:
        return max(floor, min(cap, px))
    if allow_sub_floor and px >= 0.01:
        return px
    return floor


def _fallback_cashout_fill_px(
    leg: dict,
    *,
    bid: float | None,
    ui_mid: float | None,
    edge: float | None,
    allow_sub_floor: bool = False,
) -> float:
    return _stop_cashout_limit_price(
        bid, ui_mid, edge, allow_sub_floor=allow_sub_floor
    )


def _position_watch_key(trade: dict) -> str:
    return str(trade.get("order_id") or trade.get("candle_open_ms"))


_EXPIRE_STALE_AT = 0.0
# Per-position timestamp when the price first entered the anticipate zone (55¢–58¢).
# Used to debounce single-tick wicks so winners are not stopped out on a momentary dip.
_STOP_CONFIRM_AT: dict[str, float] = {}
# Candle open price (BTC), keyed by candle_open_ms. Fixed once known, so cache it.
_CANDLE_OPEN_PX: dict[int, float] = {}


def candle_open_price(candle_open_ms: int) -> float | None:
    """BTC price at the start of the candle (what UP/DOWN resolves against). Cached."""
    cid = int(candle_open_ms or 0)
    if cid <= 0:
        return None
    if cid in _CANDLE_OPEN_PX:
        return _CANDLE_OPEN_PX[cid]
    pred = get_prediction(cid)
    if not pred:
        return None
    op = pred.get("open_price")
    if op is None:
        try:
            op = json.loads(pred.get("features_json") or "{}").get("open")
        except Exception:
            op = None
    if op:
        _CANDLE_OPEN_PX[cid] = float(op)
        return float(op)
    return None


def live_bet_winning(status: dict, trade: dict) -> bool | None:
    """Is BTC currently on this bet's side vs the candle open?

    True  = winning now (edge dips are noise → hold to resolution),
    False = losing now (a real loss → cash out at 55¢),
    None  = unknown/stale (caller falls back to edge-based stop).
    """
    if not STOP_LOSS_USE_BTC_TRUTH:
        return None
    try:
        live = float(status.get("latest_price") or 0)
        age = float(status.get("latest_price_age_ms") or 0)
    except (TypeError, ValueError):
        return None
    if live <= 0 or age > BTC_PRICE_MAX_AGE_MS:
        return None
    open_px = candle_open_price(int(trade.get("candle_open_ms") or 0))
    if not open_px:
        return None
    pred_dir = int(trade.get("pred_dir", 1 if trade.get("side") == "UP" else 0))
    if pred_dir == 1:  # UP bet wins when BTC is above open
        return live > open_px + BTC_WIN_MARGIN_USD
    return live < open_px - BTC_WIN_MARGIN_USD


def realized_sell_avg(
    trader: PolymarketTrader, token_id: str, since_ts: float | None = None
) -> tuple[float, float] | None:
    """Volume-weighted SELL fill (avg_price, shares) for a token from CLOB trade history.

    A flat wallet usually means the shares were SOLD (cash received), not that they
    expired worthless. This reads what actually filled so PnL reflects reality.
    """
    try:
        from py_clob_client_v2.clob_types import TradeParams

        trades = trader._clob.get_trades(TradeParams(asset_id=token_id)) or []
    except Exception as e:
        log_error(f"get_trades failed for fill lookup: {e}")
        return None
    notional = 0.0
    qty = 0.0
    for t in trades:
        if not isinstance(t, dict):
            continue
        if str(t.get("side", "")).upper() != "SELL":
            continue
        mt = t.get("match_time") or t.get("matchTime") or t.get("timestamp")
        try:
            mt = float(mt) if mt is not None else None
        except (TypeError, ValueError):
            mt = None
        if since_ts and mt is not None and mt < since_ts - 10:
            continue
        try:
            p = float(t.get("price"))
            s = float(t.get("size"))
        except (TypeError, ValueError):
            continue
        if p <= 0 or s <= 0:
            continue
        notional += p * s
        qty += s
    if qty <= 0:
        return None
    return notional / qty, qty


def realized_buy_avg(
    trader: PolymarketTrader, token_id: str, since_ts: float | None = None
) -> tuple[float, float] | None:
    """Volume-weighted BUY fill (avg_price, shares) for a token from CLOB trade history.

    This is the AUTHORITATIVE entry price — a FOK market buy sweeps the cheapest asks
    first, so it can fill far below the displayed/quoted ask (e.g. fill 31¢ when the WS
    book showed a stale 72¢). The balance-derived price can also be wrong when the
    post-buy balance read lags. Only the actual matched trades tell the truth, so we
    gate the 65¢-75¢ band on this and emergency-sell anything that filled out of band.
    """
    try:
        from py_clob_client_v2.clob_types import TradeParams

        trades = trader._clob.get_trades(TradeParams(asset_id=token_id)) or []
    except Exception as e:
        log_error(f"get_trades failed for buy-fill lookup: {e}")
        return None
    notional = 0.0
    qty = 0.0
    for t in trades:
        if not isinstance(t, dict):
            continue
        if str(t.get("side", "")).upper() != "BUY":
            continue
        mt = t.get("match_time") or t.get("matchTime") or t.get("timestamp")
        try:
            mt = float(mt) if mt is not None else None
        except (TypeError, ValueError):
            mt = None
        if since_ts and mt is not None and mt < since_ts - 10:
            continue
        try:
            p = float(t.get("price"))
            s = float(t.get("size"))
        except (TypeError, ValueError):
            continue
        if p <= 0 or s <= 0:
            continue
        notional += p * s
        qty += s
    if qty <= 0:
        return None
    return notional / qty, qty


def wait_for_buy_fill(
    trader: PolymarketTrader,
    token_id: str,
    since_ts: float,
    *,
    deadline: float | None = None,
) -> tuple[float, float] | None:
    """Poll CLOB trade history until a BUY fill appears or deadline expires."""
    end = time.time() + (ENTRY_FILL_VERIFY_SEC if deadline is None else deadline)
    while time.time() < end:
        got = realized_buy_avg(trader, token_id, since_ts=since_ts)
        if got is not None:
            return got
        time.sleep(0.15)
    return None


def emergency_liquidate_shares(
    trader: PolymarketTrader, token_id: str, *, reason: str
) -> None:
    """Sell every share of token_id (retries) — used when fill is outside the entry band."""
    for attempt in range(QUICK_EXEC_RETRIES + 2):
        sh = trader.token_balance_shares(token_id, force=True)
        if sh < 0.01:
            return
        log_trade(
            f"Emergency liquidate {sh:.2f} sh ({reason}, attempt {attempt + 1})"
        )
        trader.sell_market(token_id, sh, urgent=True, mode="mandatory")
        time.sleep(0.2)
        if trader.token_balance_shares(token_id, force=True) < 0.01:
            return


def block_entry_for_candle(state: dict, candle_open_ms: int, seconds: float) -> None:
    until = time.time() + seconds
    state.setdefault("entry_cooldown", {})[str(candle_open_ms)] = until


def entry_blocked(state: dict, candle_open_ms: int) -> bool:
    until = float((state.get("entry_cooldown") or {}).get(str(candle_open_ms), 0) or 0)
    return until > time.time()


def _open_leg_on_candle(state: dict, candle_open_ms: int) -> bool:
    cid = int(candle_open_ms or 0)
    return any(
        t.get("status") == "OPEN" and int(t.get("candle_open_ms") or 0) == cid
        for t in state.get("trades", [])
    )


def _buy_in_flight_active(state: dict, candle_open_ms: int) -> bool:
    row = state.get("buy_in_flight") or {}
    if int(row.get("candle_id") or 0) != int(candle_open_ms or 0):
        return False
    return float(row.get("until") or 0) > time.time()


def _claim_live_buy_slot(candle_open_ms: int) -> dict | None:
    """One buy at a time per candle — main loop + stop thread share this lock."""
    cid = int(candle_open_ms or 0)
    with _LIVE_BUY_LOCK:
        state = normalize_state(load_state())
        blocked, why = blocks_live_entry(state, cid)
        if blocked:
            log_trade(f"LIVE BUY blocked — {why}")
            return None
        if _buy_in_flight_active(state, cid):
            return None
        state["buy_in_flight"] = {"candle_id": cid, "until": time.time() + 60}
        save_state(state)
        return state


def _release_live_buy_slot() -> None:
    with _LIVE_BUY_LOCK:
        state = normalize_state(load_state())
        state.pop("buy_in_flight", None)
        save_state(state)


_RESOLVED_DIR_CACHE: dict[int, int] = {}


def resolved_actual_dir(candle_open_ms: int) -> int | None:
    """Actual UP/DOWN outcome (1/0) once the candle has resolved, else None. Cached."""
    cid = int(candle_open_ms or 0)
    if cid <= 0:
        return None
    if cid in _RESOLVED_DIR_CACHE:
        return _RESOLVED_DIR_CACHE[cid]
    pred = get_prediction(cid)
    if pred and pred.get("actual_dir") is not None:
        ad = int(pred["actual_dir"])
        _RESOLVED_DIR_CACHE[cid] = ad
        return ad
    return None


def settle_resolved_leg(
    state: dict,
    trade: dict,
    trader: PolymarketTrader,
    *,
    actual_dir: int,
) -> None:
    """Book a held-to-resolution leg by its real outcome: win pays $1.00/share (redeemed)."""
    stake = float(trade.get("size_usdc", TRADE_SIZE_USDC))
    shares = float(trade.get("shares") or 0)
    pred_dir = int(trade.get("pred_dir", 1 if trade.get("side") == "UP" else 0))
    won = int(pred_dir) == int(actual_dir)
    trade["actual_dir"] = int(actual_dir)
    trade["closed_at"] = datetime.now(timezone.utc).isoformat()
    if won:
        # Winning binary shares redeem at $1.00 each.
        pnl = round(shares * 1.0 - stake, 4)
        trade["status"] = "WON"
        trade["exit_price"] = 1.0
        trade["exit_reason"] = "resolved-win-redeem"
        trade["pnl_usdc"] = pnl
        log_trade(
            f"LIVE leg {trade.get('side')} WON at resolution — "
            f"{shares:.2f} sh × $1.00, pnl=${pnl:+.2f} (redeeming)"
        )
        _record_live_leg_pnl(state, pnl)
        run_auto_redeem(state, trader, paper=False, reason="resolved win", force=True)
    else:
        pnl = round(-stake, 4)
        trade["status"] = "LOST"
        trade["exit_price"] = 0.0
        trade["exit_reason"] = "resolved-loss"
        trade["pnl_usdc"] = pnl
        log_trade(
            f"LIVE leg {trade.get('side')} LOST at resolution (held to settle), "
            f"pnl=${pnl:+.2f}"
        )
        _record_live_leg_pnl(state, pnl)
    cid = int(trade.get("candle_open_ms") or 0)
    if cid:
        finalize_candle_5m_edge_scan(state, cid)


def monitor_stop_losses(
    state: dict,
    trader: PolymarketTrader,
    pm: PolymarketPublic | None = None,
    *,
    watch_log_at: dict[str, float] | None = None,
) -> bool:
    """Live exit: 55¢ stop cuts losers during the candle; winners HOLD to resolution
    (full $1.00/share) instead of being force-sold at the candle-end price."""
    global _EXPIRE_STALE_AT
    if not STOP_LOSS_ENABLED:
        return False
    if pm is None:
        pm = trader
    normalize_state(state)
    status = _cached_predictor_status()
    now = time.time()
    sec_into = int(status.get("seconds_into_candle", -1) or -1)
    now_candle = int(status.get("current_candle_open_ms", 0) or 0)
    if now - _EXPIRE_STALE_AT >= 30.0:
        _EXPIRE_STALE_AT = now
        expire_stale_open_trades(state, trader, status=status)
    stop_fired = False
    force_adopt = False
    if now_candle and _candle_open_is_live_ms(now_candle):
        if trade_seconds_into(now_candle) >= MANDATORY_PRE_ADOPT_SEC:
            force_adopt = True
    for ot in open_live_trades(state):
        ocid = int(ot.get("candle_open_ms") or 0)
        if _candle_open_is_live_ms(ocid):
            osec = trade_seconds_into(ocid)
            if osec >= MANDATORY_PRE_ADOPT_SEC or osec >= CANDLE_LENGTH_SEC:
                force_adopt = True
                break
    dirty = adopt_wallet_stop_legs(
        state, trader, pm, status=status, force=force_adopt
    )
    if dirty:
        save_state(state)
    if watch_log_at is None:
        watch_log_at = {}

    for trade in list(state.get("trades", [])):
        if trade.get("status") != "OPEN":
            continue
        token_id = backfill_open_trade_token(trade, pm)
        if not token_id:
            continue
        dirty = True

        cid = int(trade.get("candle_open_ms") or 0)
        entry_px = float(trade.get("price") or 0)
        trade_sec = open_leg_trade_sec(
            trade, predictor_sec=sec_into, predictor_candle=now_candle
        )
        rule_a_due = open_leg_requires_rule_a(
            trade_sec,
            cid,
            predictor_sec=sec_into,
            predictor_candle=now_candle,
        )

        # Rule A (last 3s + post-candle) before book-closed settle — keeps retrying
        # mandatory cash-out while the CLOB may still accept orders.
        if rule_a_due:
            if _force_rule_a_sell(
                state, trade, trader, token_id=token_id, trade_sec=trade_sec
            ):
                stop_fired = True
            dirty = True
            continue

        past_candle = trade_is_past_candle(
            cid, predictor_sec=sec_into, predictor_candle=now_candle
        )
        if pm.clob_book_closed(token_id) and (
            past_candle
            or trade_sec >= PAPER_FORCE_EXIT_SEC - 5
            or trade_sec >= CANDLE_LENGTH_SEC
        ):
            if _settle_open_leg_when_book_closed(
                state, trade, trader, token_id=token_id, pm=pm
            ):
                stop_fired = True
            dirty = True
            continue

        out_of_band_entry = entry_px > 0 and not _entry_price_in_band(entry_px)
        if out_of_band_entry:
            log_trade(
                f"LIVE {trade.get('side')} entry {PolymarketPublic.fmt_cents(entry_px)} "
                f"outside {PolymarketPublic.fmt_cents(MIN_ENTRY_EDGE_PRICE)}-"
                f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)} — emergency liquidate"
            )
            emergency_liquidate_shares(
                trader,
                token_id,
                reason=f"tracked entry {PolymarketPublic.fmt_cents(entry_px)} outside band",
            )
            if _try_close_wallet_flat_leg(state, trade, trader, token_id=token_id):
                trade["exit_reason"] = "out-of-band-liquidated"
                stop_fired = True
                dirty = True
            elif trader.token_balance_shares(token_id, force=True) < 0.01:
                stake = float(trade.get("size_usdc", TRADE_SIZE_USDC))
                trade["status"] = "STOPPED"
                trade["exit_reason"] = "out-of-band-liquidated"
                trade["closed_at"] = datetime.now(timezone.utc).isoformat()
                trade["exit_price"] = entry_px
                trade["pnl_usdc"] = round(-stake, 4)
                _record_live_leg_pnl(state, float(trade["pnl_usdc"]))
                if cid:
                    finalize_candle_5m_edge_scan(state, cid)
                stop_fired = True
                dirty = True
            continue

        trigger_at = stop_trigger_threshold(entry_px if entry_px > 0 else None)
        opened_at = float(trade.get("opened_at") or 0)
        grace_until = float(
            trade.get("balance_grace_until") or (opened_at + POST_BUY_BALANCE_GRACE_SEC)
        )
        recorded_sh = float(trade.get("shares") or 0)
        raw_wallet_sh = trader.token_balance_shares(token_id, force=False)
        if raw_wallet_sh < 0.01:
            raw_wallet_sh = trader.token_balance_shares(token_id, force=True)
        wallet_sh = open_leg_effective_shares(
            trader, trade, token_id, trade_sec
        )
        in_balance_grace = now < grace_until

        if raw_wallet_sh < 0.01 and not in_balance_grace and not rule_a_due:
            if recorded_sh >= 0.01 and trade_sec >= MANDATORY_PRE_ADOPT_SEC:
                # Balance API often lags; still must Rule-A cash out using recorded fill size.
                wallet_sh = recorded_sh
                trade.pop("wallet_flat_misses", None)
            else:
                wallet_sh = trader.token_balance_shares(token_id, force=True)
            if wallet_sh < 0.01 and recorded_sh >= 0.01:
                misses = int(trade.get("wallet_flat_misses") or 0) + 1
                trade["wallet_flat_misses"] = misses
                dirty = True
                if misses < WALLET_FLAT_CONFIRM_POLLS:
                    if misses == 1:
                        log_trade(
                            f"LIVE {trade.get('side')} wallet balance 0 — "
                            f"waiting for CLOB sync ({misses}/{WALLET_FLAT_CONFIRM_POLLS}) "
                            f"(recorded {recorded_sh:.2f} sh)"
                        )
                    continue
            if wallet_sh >= 0.01:
                trade.pop("wallet_flat_misses", None)
                dirty = True
            elif wallet_sh < 0.01:
                # Sold on CLOB — close now and arm retrade (never wait post-buy grace).
                if _try_close_wallet_flat_leg(
                    state, trade, trader, token_id=token_id
                ):
                    stop_fired = True
                    dirty = True
                    continue
                # Trade history can lag after forced exits; if we already submitted
                # a sell and wallet is flat, keep polling fills before forcing LOST.
                last_sell_at = float(trade.get("last_sell_attempt_at") or 0)
                if last_sell_at and now < last_sell_at + 300:
                    continue
                if recorded_sh >= 0.01 and trade_sec < CANDLE_LENGTH_SEC + POST_CANDLE_SELL_GRACE_SEC:
                    dirty = True
                    log_trade(
                        f"LIVE {trade.get('side')} wallet flat but recorded "
                        f"{recorded_sh:.2f} sh — keep retrying cash-out "
                        f"(sec={trade_sec})"
                    )
                    if _force_rule_a_sell(
                        state, trade, trader, token_id=token_id, trade_sec=trade_sec
                    ):
                        stop_fired = True
                    continue
                # Post-BUY balance lag only — not a completed sell yet.
                if recorded_sh >= 0.01 and now < grace_until + 120:
                    continue
                stake = float(trade.get("size_usdc", TRADE_SIZE_USDC))
                trade["status"] = "LOST"
                trade["exit_reason"] = "resolved-wallet-flat"
                trade["closed_at"] = datetime.now(timezone.utc).isoformat()
                trade["pnl_usdc"] = round(-stake, 4)
                _record_live_leg_pnl(state, float(trade["pnl_usdc"]))
                if cid:
                    finalize_candle_5m_edge_scan(state, cid)
                stop_fired = True
                dirty = True
                log_trade(
                    f"LIVE leg {trade.get('side')} closed — no shares in wallet, "
                    f"no SELL fills found (resolved/expired), pnl=${trade['pnl_usdc']:+.2f}"
                )
                continue

        bid, ask = trader.get_stop_quotes(token_id)
        ui_mid = (bid + ask) / 2 if bid is not None and ask is not None else (bid or ask)
        mandatory = in_mandatory_cashout_window_for_trade(
            cid, predictor_sec=sec_into, predictor_candle=now_candle
        )
        wkey = _position_watch_key(trade)
        if now - watch_log_at.get(wkey, 0) >= POSITION_WATCH_LOG_SEC:
            watch_log_at[wkey] = now
            log_trade(
                f"POSITION {trade.get('side')} ui={PolymarketPublic.fmt_cents(ui_mid)} "
                f"bid={PolymarketPublic.fmt_cents(bid)} ask={PolymarketPublic.fmt_cents(ask)} "
                f"trigger≤{PolymarketPublic.fmt_cents(trigger_at)} "
                f"stop={PolymarketPublic.fmt_cents(STOP_LOSS_PRICE)} "
                f"entry={PolymarketPublic.fmt_cents(entry_px)}"
                + (f" [mandatory last {FORCE_EXIT_LAST_SEC}s]" if mandatory else "")
            )

        # 55¢ stop = the ONLY market exit, and it cuts losers during the candle.
        # Anti-whipsaw: the 55¢–58¢ anticipate zone must PERSIST for STOP_LOSS_CONFIRM_SEC
        # before selling (filters one-tick wicks that recover → winner held to profit).
        # Touching the real 55¢ stop sells immediately.
        trigger_hit = (
            (STOP_LOSS_USE_BID and bid is not None and bid <= trigger_at)
            or (STOP_LOSS_USE_UI_MID and ui_mid is not None and ui_mid <= trigger_at)
        )
        at_hard_stop = (
            (STOP_LOSS_USE_BID and bid is not None and bid <= STOP_LOSS_PRICE)
            or (STOP_LOSS_USE_UI_MID and ui_mid is not None and ui_mid <= STOP_LOSS_PRICE)
        )
        # TRUTH GATE: decide winner/loser from live BTC vs candle open, not the noisy edge.
        btc_winning = live_bet_winning(status, trade)
        # BTC has turned against us with little time left → cash out now and cap the loss,
        # even if the edge has not reached 55¢ yet (prevents full-loss late reversals).
        loser_late = (
            btc_winning is False
            and not past_candle
            and trade_sec >= STOP_LOSS_LOSER_EXIT_SEC
        )
        if at_hard_stop:
            # 55¢ HARD FLOOR — immediate cash-out (50¢–55¢ band, or market if bid < 50¢).
            _STOP_CONFIRM_AT.pop(wkey, None)
            stop_hit = True
        elif (
            STOP_LOSS_USE_BTC_TRUTH
            and btc_winning is True
            and not past_candle
            and not at_hard_stop
        ):
            # Optional truth gate (off in live): hold only on soft dips above 55¢.
            if trigger_hit and now - watch_log_at.get(f"hold:{wkey}", 0) >= 20:
                watch_log_at[f"hold:{wkey}"] = now
                op = candle_open_price(cid)
                log_trade(
                    f"HOLD {trade.get('side')} — edge {PolymarketPublic.fmt_cents(bid)} dipped but "
                    f"BTC {status.get('latest_price')} is winning vs open {op} (noise, riding to win)"
                )
            _STOP_CONFIRM_AT.pop(wkey, None)
            stop_hit = False
        elif trigger_hit and STOP_LOSS_CONFIRM_SEC > 0:
            t0 = _STOP_CONFIRM_AT.setdefault(wkey, now)
            stop_hit = (now - t0) >= STOP_LOSS_CONFIRM_SEC
        elif trigger_hit:
            stop_hit = True
        else:
            _STOP_CONFIRM_AT.pop(wkey, None)
            stop_hit = False
        exit_from_edge_stop = False
        if out_of_band_entry:
            due, timed_exit = True, False
        elif mandatory:
            # Last FORCE_EXIT_LAST_SEC — cash out at whatever the market pays (Rule A).
            due, timed_exit = True, True
            log_trade(
                f"LIVE mandatory cash-out {trade.get('side')} — last "
                f"{FORCE_EXIT_LAST_SEC}s sec={trade_sec} ({candle_slug(cid)}), "
                f"edge {PolymarketPublic.fmt_cents(bid)}"
            )
        elif stop_hit:
            due, timed_exit = True, False
            exit_from_edge_stop = True
        elif loser_late:
            # BTC against us in the final stretch → cash out at the 50¢–55¢ stop floor
            # (never naked market dump below floor).
            due, timed_exit = True, False
            op = candle_open_price(cid)
            log_trade(
                f"LIVE cash-out {trade.get('side')} — BTC {status.get('latest_price')} LOSING "
                f"vs open {op} with {CANDLE_LENGTH_SEC - trade_sec}s left "
                f"(edge {PolymarketPublic.fmt_cents(bid)}, capping loss at stop floor)"
            )
        elif past_candle:
            rdir = resolved_actual_dir(cid) if HOLD_WINNERS_TO_RESOLUTION else None
            pred_dir = int(
                trade.get("pred_dir", 1 if trade.get("side") == "UP" else 0)
            )
            if rdir is not None and wallet_sh < 0.01:
                settle_resolved_leg(state, trade, trader, actual_dir=rdir)
                stop_fired = True
                dirty = True
                continue
            if rdir is not None and wallet_sh >= 0.01 and pred_dir == int(rdir):
                settle_resolved_leg(state, trade, trader, actual_dir=rdir)
                stop_fired = True
                dirty = True
                continue
            if wallet_sh >= 0.01:
                due, timed_exit = True, True
                log_trade(
                    f"LIVE post-candle cash-out {trade.get('side')} — still holding "
                    f"{wallet_sh:.2f} sh ({candle_slug(cid)}), mandatory market retry"
                )
            else:
                due, timed_exit = True, False
                log_trade(
                    f"LIVE force cash-out {trade.get('side')} — candle ended "
                    f"({candle_slug(cid)}), wallet holds {wallet_sh:.2f} sh"
                )
        else:
            # During the candle the ONLY market exit is the (debounced) stop above;
            # everything else holds. A brief wick into 55¢–58¢ that recovers is NOT a sell.
            due, timed_exit = False, False
        if not due:
            if bid is not None and bid <= trigger_at:
                latched = _fallback_cashout_fill_px(
                    trade, bid=bid, ui_mid=ui_mid, edge=ui_mid
                )
                prev = float(trade.get("stop_latched_px") or 0)
                if latched > prev:
                    trade["stop_latched_px"] = latched
                    dirty = True
            continue
        if ui_mid is None and bid is None and not mandatory and not past_candle and not timed_exit:
            continue

        # REST truth check: only for 55¢/58¢ edge stop — not loser-late or mandatory paths.
        if (
            due
            and exit_from_edge_stop
            and EXIT_REST_ONLY
            and not out_of_band_entry
            and not at_hard_stop
        ):
            rest_bid, _ = trader.get_rest_best_quotes(token_id, timeout=STOP_BOOK_TIMEOUT)
            if rest_bid is not None and rest_bid > trigger_at:
                log_trade(
                    f"HOLD {trade.get('side')} — REST bid {PolymarketPublic.fmt_cents(rest_bid)} "
                    f"above trigger {PolymarketPublic.fmt_cents(trigger_at)} "
                    f"(trigger bid={PolymarketPublic.fmt_cents(bid)} ui={PolymarketPublic.fmt_cents(ui_mid)}); "
                    f"skip false stop"
                )
                _STOP_CONFIRM_AT.pop(wkey, None)
                continue

        stake = float(trade.get("size_usdc", TRADE_SIZE_USDC))
        entry = entry_px if entry_px > 0 else float(trade.get("price") or 0.5)
        shares = float(trade.get("shares") or 0)
        if shares <= 0 and entry > 0:
            shares = round(stake / entry, 2)
        wallet_sh = _wallet_shares_for_open_leg(
            trader, token_id, trade, trade_sec=trade_sec
        )
        if wallet_sh >= 0.01:
            shares = trader._floor_shares(min(shares, wallet_sh))
        elif recorded_sh >= 0.01:
            shares = trader._floor_shares(
                recorded_sh if shares < 0.01 else shares
            )
        elif in_balance_grace and entry > 0:
            shares = trader._floor_shares(stake / entry)
        else:
            shares = trader._floor_shares(min(shares, wallet_sh))
        if shares < 0.01:
            if _try_close_wallet_flat_leg(
                state, trade, trader, token_id=token_id
            ):
                stop_fired = True
                dirty = True
                continue
            if mandatory or past_candle:
                dirty = True
                log_trade(
                    f"LIVE {trade.get('side')} mandatory/past-candle but "
                    f"wallet reads {wallet_sh:.2f} sh (recorded {recorded_sh:.2f}) — "
                    f"retry sell, not booking flat"
                )
            continue

        fill_px = float(
            trade.get("stop_latched_px")
            or _fallback_cashout_fill_px(
                trade,
                bid=bid,
                ui_mid=ui_mid,
                edge=ui_mid,
                allow_sub_floor=not timed_exit,
            )
            or float(STOP_LOSS_MIN_SELL_PRICE)
        )
        reason = (
            f"mandatory-last-{FORCE_EXIT_LAST_SEC}s"
            if timed_exit
            else f"stop@{PolymarketPublic.fmt_cents(trigger_at)}"
        )
        trade["exit_trigger_bid"] = bid
        trade["exit_trigger_threshold"] = trigger_at
        log_trade(
            f"LIVE cash-out {trade.get('side')} {reason} "
            f"(ui={PolymarketPublic.fmt_cents(ui_mid)} bid={PolymarketPublic.fmt_cents(bid)})"
        )
        sell_id = trader.sell_market(
            token_id,
            shares,
            urgent=True,
            mode="mandatory" if timed_exit else "stop",
        )
        trade["last_sell_attempt_at"] = time.time()
        if sell_id == "BOOK_CLOSED":
            if _settle_open_leg_when_book_closed(
                state, trade, trader, token_id=token_id, pm=pm
            ):
                stop_fired = True
                dirty = True
            continue
        if sell_id:
            trade["last_sell_order_id"] = str(sell_id)
        exit_px = float(bid or ui_mid or fill_px or entry_px)
        sell_since = float(trade.get("opened_at") or time.time()) - 5
        if sell_id and sell_id != "BOOK_CLOSED":
            booked_px = exit_px
            for _ in range(8):
                sold = realized_sell_avg(trader, token_id, since_ts=sell_since)
                if sold is not None:
                    booked_px, sold_sh = sold
                    if sold_sh > 0:
                        shares = sold_sh
                    break
                time.sleep(0.12)
            if abs(booked_px - exit_px) > 0.02:
                log_trade(
                    f"Exit fill truth: quoted {PolymarketPublic.fmt_cents(exit_px)} → "
                    f"actual {PolymarketPublic.fmt_cents(booked_px)}"
                )
            reason = "time-exit" if timed_exit else "stop-loss"
            _close_live_leg_stopped(
                state,
                trade,
                exit_price=booked_px,
                exit_bid=bid,
                exit_order_id=str(sell_id),
                reason=reason,
            )
            stop_fired = True
            log_trade(
                f"LIVE cash-out closed pnl=${trade.get('pnl_usdc', 0):+.2f} "
                f"(quick sell {str(sell_id)[:16]}…)"
            )
        else:
            if trader.token_balance_shares(token_id, force=True) < 0.01:
                if _try_close_wallet_flat_leg(
                    state, trade, trader, token_id=token_id
                ):
                    stop_fired = True
                    dirty = True
                    continue
            dirty = True
            log_error(
                f"LIVE cash-out SELL failed for {shares:.2f} sh — will retry on next poll"
                + (f" (mandatory sec={trade_sec})" if mandatory else "")
                + " (check logs: balance/allowance vs no bids)"
            )

    if stop_fired or dirty:
        save_state(state)
    return stop_fired


def monitor_paper_stop_losses(state: dict, pm: PolymarketPublic) -> bool:
    """Paper mode: cash out on stop rule. Returns True only when a stop-loss fired."""
    if not STOP_LOSS_ENABLED:
        return False
    stop_fired = False
    status = _cached_predictor_status()
    sec_into = int(status.get("seconds_into_candle", -1) or -1)
    now_candle = int(status.get("current_candle_open_ms", 0) or 0)
    still_open = []
    for pos in list(state.get("pending_positions", [])):
        if pos.get("status") != "OPEN":
            still_open.append(pos)
            continue
        token_id = pos.get("token_id")
        if not token_id:
            ms, side = pos.get("candle_open_ms"), pos.get("side")
            market = pm.get_market_for_candle(int(ms)) if ms else None
            if market:
                up, down = pm.get_token_ids(market)
                token_id = up if side == "UP" else down
                pos["token_id"] = token_id
        if not token_id:
            still_open.append(pos)
            continue
        edge, bid, _ = pm.get_position_edge_price(token_id)
        ui_mid = edge
        cid = int(pos.get("candle_open_ms") or 0)
        mandatory = in_mandatory_cashout_window(sec_into, cid, now_candle)
        due, timed_exit = leg_cashout_due(
            sec_into=sec_into,
            candle_open_ms=cid,
            now_candle=now_candle,
            ui_mid=ui_mid,
            bid=bid,
            entry_price=float(pos.get("entry_price") or 0) or None,
        )
        if not due:
            still_open.append(pos)
            continue
        if ui_mid is None and bid is None and not mandatory:
            still_open.append(pos)
            continue

        stake = float(pos.get("size_usdc", TRADE_SIZE_USDC))
        entry = float(pos.get("entry_price", 0.5))
        shares = stake / entry if entry > 0 else 0
        fill_px = _fallback_cashout_fill_px(pos, bid=bid, ui_mid=ui_mid, edge=edge)

        if mandatory and bid is None:
            still_open.append(pos)
            log_error(f"PAPER mandatory cash-out sec={sec_into}: no bid yet — retrying")
            continue

        pnl = shares * fill_px - stake
        pos["status"] = "STOPPED"
        pos["exit_price"] = fill_px
        pos["pnl_usdc"] = round(pnl, 4)
        pos["closed_at"] = datetime.now(timezone.utc).isoformat()
        pos["exit_reason"] = "time-exit" if timed_exit else "stop-loss"
        stop_fired = True
        state["paper_trades"].append(pos)
        state["total_pnl"] = round(state.get("total_pnl", 0) + pnl, 4)
        set_reentry_ready(
            state,
            cid,
            int(pos.get("pred_dir", 1 if pos.get("side") == "UP" else 0)),
            trade=pos,
        )
        reason = (
            f"mandatory-last-{FORCE_EXIT_LAST_SEC}s"
            if timed_exit
            else PolymarketPublic.fmt_cents(fill_px)
        )
        log_trade(
            f"PAPER cash-out {pos['side']} exit={reason} "
            f"(ui={PolymarketPublic.fmt_cents(ui_mid)} bid={PolymarketPublic.fmt_cents(bid)}) "
            f"pnl=${pnl:+.2f}"
        )
    state["pending_positions"] = still_open
    if stop_fired or still_open:
        save_state(state)
    return stop_fired


def backfill_open_trade_token(trade: dict, pm: PolymarketPublic) -> str | None:
    """Resolve token_id from candle + side; always refresh from Gamma (string)."""
    ms = trade.get("candle_open_ms")
    side = trade.get("side")
    if not ms or not side:
        return str(trade.get("token_id") or "").strip() or None
    market = pm.get_market_for_candle(int(ms))
    if not market:
        existing = str(trade.get("token_id") or "").strip()
        return existing or None
    up, down = pm.get_token_ids(market)
    resolved = str((up if side == "UP" else down) or "").strip()
    if not resolved:
        return str(trade.get("token_id") or "").strip() or None
    if trade.get("token_id") != resolved:
        trade["token_id"] = resolved
    return resolved


def _settle_open_leg_when_book_closed(
    state: dict,
    trade: dict,
    trader: PolymarketTrader,
    *,
    token_id: str,
    pm: PolymarketPublic | None = None,
) -> bool:
    """Book gone — close from fills, resolution, or redeem (no invalid-token spam)."""
    if _try_close_wallet_flat_leg(state, trade, trader, token_id=token_id):
        return True
    cid = int(trade.get("candle_open_ms") or 0)
    wallet_sh = trader.token_balance_shares(token_id, force=True)
    rdir = resolved_actual_dir(cid) if cid else None
    if rdir is not None and wallet_sh >= 0.01:
        settle_resolved_leg(state, trade, trader, actual_dir=rdir)
        return True
    if rdir is not None:
        _close_expired_unsold_leg(state, trade, actual_dir=rdir)
        return True
    if wallet_sh < 0.01:
        stake = float(trade.get("size_usdc", TRADE_SIZE_USDC))
        trade["status"] = "LOST"
        trade["exit_reason"] = "market-resolved-no-book"
        trade["closed_at"] = datetime.now(timezone.utc).isoformat()
        trade["exit_price"] = 0.0
        trade["pnl_usdc"] = round(-stake, 4)
        _record_live_leg_pnl(state, float(trade["pnl_usdc"]))
        if cid:
            finalize_candle_5m_edge_scan(state, cid)
        log_trade(
            f"LIVE leg {trade.get('side')} closed — book gone, wallet flat, "
            f"pnl=${trade['pnl_usdc']:+.2f}"
        )
        return True
    run_auto_redeem(state, trader, paper=False, reason="book closed", force=True)
    log_trade(
        f"LIVE {trade.get('side')} book closed with {wallet_sh:.2f} sh — "
        f"redeem triggered ({candle_slug(cid) if cid else '?'})"
    )
    # If shares remain after redeem attempt, book as unsold so retrade logic can proceed.
    wallet_sh2 = trader.token_balance_shares(token_id, force=True)
    if wallet_sh2 < 0.01:
        if _try_close_wallet_flat_leg(state, trade, trader, token_id=token_id):
            return True
        rdir2 = resolved_actual_dir(cid) if cid else None
        _close_expired_unsold_leg(state, trade, actual_dir=rdir2)
        return True
    return False


def _wallet_shares_for_open_leg(
    trader: PolymarketTrader,
    token_id: str,
    trade: dict,
    *,
    trade_sec: int = -1,
) -> float:
    """Reliable share count for exit logic — stale cached 0 caused missed mandatory cash-outs."""
    recorded = float(trade.get("shares") or 0)
    near_exit = trade_sec >= PAPER_FORCE_EXIT_SEC - 5 or trade_sec >= CANDLE_LENGTH_SEC
    sh = trader.token_balance_shares(token_id, force=(recorded >= 0.01 or near_exit))
    if sh < 0.01 and recorded >= 0.01:
        sh = trader.token_balance_shares(token_id, force=True)
    if sh >= 0.01:
        seed = getattr(trader, "seed_token_balance_cache", None)
        if callable(seed):
            seed(token_id, sh)
    return sh


def _append_open_live_leg(
    state: dict,
    *,
    market: dict,
    side: str,
    token_id: str,
    fill_price: float,
    shares: float,
    prediction: dict,
    meta: dict,
    order_id: str | None = None,
) -> None:
    """Record an OPEN live leg after a verified in-band fill."""
    opened = time.time()
    state["trades"].append(
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "opened_at": opened,
            "balance_grace_until": opened + POST_BUY_BALANCE_GRACE_SEC,
            "candle_open_ms": prediction["candle_open_ms"],
            "market": market.get("slug", ""),
            "condition_id": meta.get("condition_id"),
            "neg_risk": meta.get("neg_risk", False),
            "side": side,
            "token_id": token_id,
            "price": fill_price,
            "shares": shares,
            "size_usdc": TRADE_SIZE_USDC,
            "order_id": order_id,
            "confidence": prediction_confidence(prediction),
            "pred_dir": int(prediction.get("pred_dir", 1 if side == "UP" else 0)),
            "pred_proba": float(prediction.get("pred_proba", 0.5)),
            "status": "OPEN",
        }
    )
    state["total_trades"] = int(state.get("total_trades") or 0) + 1
    state["trades_since_redeem"] = int(state.get("trades_since_redeem", 0)) + 1
    cid = int(prediction.get("candle_open_ms") or 0)
    bf = state.get("buy_in_flight") or {}
    if int(bf.get("candle_id") or 0) == cid:
        state.pop("buy_in_flight", None)


def _entry_price_in_band(price: float, *, floor: float | None = None) -> bool:
    lo = float(MIN_ENTRY_EDGE_PRICE if floor is None else floor)
    return lo <= float(price) <= MAX_EDGE_PRICE


def execute_live_trade(
    trader: PolymarketTrader,
    market: dict,
    side: str,
    state: dict,
    prediction: dict,
    *,
    min_entry_ask: float | None = None,
    validated_ask: float | None = None,
) -> str | None:
    cid = int(prediction.get("candle_open_ms") or 0)
    claimed = _claim_live_buy_slot(cid)
    if claimed is None:
        return None
    order_id: str | None = None
    try:
        order_id = _execute_live_trade_locked(
            trader,
            market,
            side,
            claimed,
            prediction,
            min_entry_ask=min_entry_ask,
            validated_ask=validated_ask,
        )
        return order_id
    finally:
        fresh = normalize_state(load_state())
        if order_id is None or _open_leg_on_candle(fresh, cid):
            _release_live_buy_slot()
        else:
            # FOK submitted but OPEN not on disk yet — keep slot to block a double buy.
            save_state(fresh)


def _execute_live_trade_locked(
    trader: PolymarketTrader,
    market: dict,
    side: str,
    state: dict,
    prediction: dict,
    *,
    min_entry_ask: float | None = None,
    validated_ask: float | None = None,
) -> str | None:
    up_token, down_token = trader.get_token_ids(market)
    token_id = up_token if side == "UP" else down_token
    if not token_id:
        log_error("Could not get token ID")
        return None

    allows, cap_usdc = capital_allows_trading(trader=trader, state=state, paper=False)
    if not allows:
        log_error(
            f"LIVE BUY blocked — capital ${cap_usdc:.2f} < "
            f"${MIN_TRADING_CAPITAL_USDC:.2f}"
        )
        return None

    if REDEEM_WHEN_LOW_BALANCE and trader.collateral_balance_usdc() < TRADE_SIZE_USDC:
        run_auto_redeem(
            state, trader, paper=False, reason="low collateral before trade", force=True
        )

    floor_ask = float(
        MIN_ENTRY_EDGE_PRICE if min_entry_ask is None else min_entry_ask
    )
    log_trade(
        f"LIVE BUY {side} for ${TRADE_SIZE_USDC} "
        f"(band {PolymarketPublic.fmt_cents(floor_ask)}-"
        f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)})"
    )
    meta = trader.get_market_meta(market)
    buy_ts = time.time()
    order_id, quoted_ask = trader.buy_market(
        token_id,
        TRADE_SIZE_USDC,
        min_ask=floor_ask,
        validated_ask=validated_ask,
    )
    if order_id and quoted_ask:
        # AUTHORITATIVE entry price = matched BUY fills from CLOB trade history ONLY.
        # Never trust quoted ask or wallet balance — both caused 4¢/31¢/58¢ ghost entries.
        true_fill = wait_for_buy_fill(trader, token_id, buy_ts)
        if true_fill is not None:
            fill_price, filled_sh = true_fill
            shares = trader._floor_shares(filled_sh)
        else:
            wallet_sh = trader.token_balance_shares(token_id, force=True)
            if wallet_sh >= 0.01:
                fill_price = TRADE_SIZE_USDC / wallet_sh
                shares = trader._floor_shares(wallet_sh)
                log_error(
                    f"BUY fill not in trade history yet — using balance-derived "
                    f"{PolymarketPublic.fmt_cents(fill_price)} (will reject if out of band)"
                )
            else:
                log_error(
                    f"BUY {order_id} — no fill in trade history and wallet empty; abort tracking"
                )
                block_entry_for_candle(state, prediction["candle_open_ms"], EMERGENCY_ENTRY_COOLDOWN_SEC)
                save_state(state)
                return None
        if not _entry_price_in_band(fill_price, floor=floor_ask):
            log_error(
                f"REJECT actual fill {PolymarketPublic.fmt_cents(fill_price)} outside "
                f"{PolymarketPublic.fmt_cents(floor_ask)}-"
                f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)} "
                f"(quoted {PolymarketPublic.fmt_cents(quoted_ask)}) — emergency sell"
            )
            emergency_liquidate_shares(
                trader,
                token_id,
                reason=f"out-of-band fill {PolymarketPublic.fmt_cents(fill_price)}",
            )
            block_entry_for_candle(
                state, prediction["candle_open_ms"], EMERGENCY_ENTRY_COOLDOWN_SEC
            )
            save_state(state)
            return None
        normalize_state(state)
        mark_candle_used(state, prediction["candle_open_ms"])
        if shares <= 0:
            shares = trader._floor_shares(TRADE_SIZE_USDC / float(fill_price))
        if true_fill is None:
            trader.seed_token_balance_cache(token_id, shares)
            log_trade(
                f"Wallet balance lagging — using {shares:.2f} sh from fill for stop-loss"
            )
        else:
            trader.seed_token_balance_cache(token_id, shares)
        _append_open_live_leg(
            state,
            market=market,
            side=side,
            token_id=token_id,
            fill_price=fill_price,
            shares=shares,
            prediction=prediction,
            meta=meta,
            order_id=order_id,
        )
        save_state(state)
        log_trade(
            f"Recorded OPEN {side} {shares} sh @ {PolymarketPublic.fmt_cents(fill_price)} "
            f"token={token_id[:16]}…"
        )
        maybe_auto_redeem(state, trader, paper=False)
        push_live_dashboard_async(state, trader=trader, pm=PolymarketPublic())
    elif order_id:
        true_fill = wait_for_buy_fill(trader, token_id, buy_ts)
        if true_fill is not None:
            fill_price, filled_sh = true_fill
            if not _entry_price_in_band(fill_price, floor=floor_ask):
                log_error(
                    f"BUY {order_id} fill {PolymarketPublic.fmt_cents(fill_price)} outside band "
                    f"— emergency sell"
                )
                emergency_liquidate_shares(
                    trader,
                    token_id,
                    reason=f"late-verified fill {PolymarketPublic.fmt_cents(fill_price)}",
                )
                block_entry_for_candle(
                    state, prediction["candle_open_ms"], EMERGENCY_ENTRY_COOLDOWN_SEC
                )
                save_state(state)
            else:
                shares = trader._floor_shares(filled_sh)
                trader.seed_token_balance_cache(token_id, shares)
                normalize_state(state)
                mark_candle_used(state, prediction["candle_open_ms"])
                _append_open_live_leg(
                    state,
                    market=market,
                    side=side,
                    token_id=token_id,
                    fill_price=fill_price,
                    shares=shares,
                    prediction=prediction,
                    meta=meta,
                    order_id=order_id,
                )
                save_state(state)
                log_trade(
                    f"Recorded OPEN {side} {shares} sh @ "
                    f"{PolymarketPublic.fmt_cents(fill_price)} (late verify)"
                )
                push_live_dashboard_async(state, trader=trader, pm=PolymarketPublic())
        else:
            sh = trader.token_balance_shares(token_id, force=True)
            if sh >= 0.01:
                log_error(
                    f"BUY {order_id} — wallet holds {sh:.2f} sh but no CLOB fill; "
                    f"emergency liquidate"
                )
                emergency_liquidate_shares(
                    trader, token_id, reason="buy fill never verified"
                )
            else:
                log_error(f"BUY order {order_id} but no fill price — not tracked")
        block_entry_for_candle(state, prediction["candle_open_ms"], EMERGENCY_ENTRY_COOLDOWN_SEC)
        save_state(state)
    if order_id and token_id:
        state = normalize_state(load_state())
        has_open = any(
            t.get("status") == "OPEN" and str(t.get("token_id")) == str(token_id)
            for t in state.get("trades", [])
        )
        if not has_open:
            sh = trader.token_balance_shares(token_id, force=True)
            if sh >= 0.01:
                log_error(
                    f"BUY {order_id[:16]}… filled ({sh:.2f} sh) but OPEN leg missing — "
                    f"adopting for Rule-A stop monitoring"
                )
                if adopt_wallet_stop_legs(
                    state, trader, PolymarketPublic(), force=True
                ):
                    save_state(state)
    if order_id:
        cid = int(prediction.get("candle_open_ms") or 0)
        final = normalize_state(load_state())
        if not _open_leg_on_candle(final, cid):
            log_error(
                f"BUY {str(order_id)[:16]}… filled on CLOB but no OPEN leg on "
                f"{candle_slug(cid)} — not counting entry (wallet/adopt pending)"
            )
            return None
    return order_id


_LIVE_CLOSED_STATUSES = frozenset(
    {"STOPPED", "EXPIRED", "WON", "LOST", "CLOSED", "RESOLVED"}
)


def _record_live_leg_pnl(state: dict, pnl: float) -> None:
    won = 1 if float(pnl) >= 0 else 0
    state["wins"] = int(state.get("wins", 0)) + won
    state["losses"] = int(state.get("losses", 0)) + (1 - won)
    state["total_pnl"] = round(float(state.get("total_pnl", 0)) + float(pnl), 4)


def _try_close_wallet_flat_leg(
    state: dict,
    trade: dict,
    trader: PolymarketTrader,
    *,
    token_id: str,
) -> bool:
    """Wallet empty + CLOB SELL fill → book sold-wallet-flat and arm retrade immediately."""
    sell_since = float(trade.get("opened_at") or 0)
    last_sell_at = float(trade.get("last_sell_attempt_at") or 0)
    if last_sell_at > 0:
        sell_since = max(sell_since, last_sell_at - 15.0)
    sold = realized_sell_avg(
        trader, token_id, since_ts=sell_since
    )
    if sold is None:
        return False
    avg_px, sold_sh = sold
    trade["shares"] = sold_sh
    _close_live_leg_stopped(
        state, trade, exit_price=avg_px, reason="sold-wallet-flat"
    )
    log_trade(
        f"LIVE leg {trade.get('side')} closed from fills — "
        f"sold {sold_sh:.2f} sh @ {PolymarketPublic.fmt_cents(avg_px)}, "
        f"pnl=${trade.get('pnl_usdc', 0):+.2f}"
    )
    return True


def _close_live_leg_stopped(
    state: dict,
    trade: dict,
    *,
    exit_price: float,
    exit_bid: float | None = None,
    exit_order_id: str | None = None,
    reason: str = "stop-loss",
) -> None:
    """Mark leg STOPPED, update PnL, arm same-candle re-entry."""
    shares = float(trade.get("shares") or 0)
    est_pnl = shares * float(exit_price) - float(trade.get("size_usdc", 0))
    trade["status"] = "STOPPED"
    trade["exit_price"] = exit_price
    if exit_bid is not None:
        trade["exit_bid"] = exit_bid
    if exit_order_id:
        trade["exit_order_id"] = exit_order_id
    trade["closed_at"] = datetime.now(timezone.utc).isoformat()
    trade["pnl_usdc"] = round(est_pnl, 4)
    trade["exit_reason"] = reason
    _record_live_leg_pnl(state, est_pnl)
    cid = int(trade.get("candle_open_ms") or 0)
    if cid:
        _finalize_candle_unless_retrade_pending(
            state,
            cid,
            int(trade.get("pred_dir", 1 if trade.get("side") == "UP" else 0)),
            trade=trade,
        )


def _trip_row_from_leg(t: dict) -> dict:
    """One dashboard round-trip row (paper or live leg)."""
    c5 = t.get("candle_5m_edge") or {}
    emin = (c5.get("min") or {}) if isinstance(c5, dict) else {}
    emax = (c5.get("max") or {}) if isinstance(c5, dict) else {}
    cid = t.get("candle_open_ms")
    pred_dir = t.get("pred_dir")
    if pred_dir is None and t.get("side"):
        pred_dir = 1 if t.get("side") == "UP" else 0
    actual_dir = t.get("actual_dir")
    if actual_dir is None and cid and t.get("status") == "OPEN":
        pred_row = get_prediction(int(cid))
        if pred_row and pred_row.get("actual_dir") is not None:
            actual_dir = int(pred_row["actual_dir"])
    pred_correct = None
    if actual_dir is not None and pred_dir is not None:
        pred_correct = int(pred_dir) == int(actual_dir)
    entry = t.get("entry_price")
    if entry is None:
        entry = t.get("price")
    exit_px = t.get("exit_price")
    if exit_px is None:
        exit_px = entry
    reason = t.get("exit_reason") or t.get("status", "CLOSED")
    return {
        "candle_open_ms": cid,
        "side": t.get("side"),
        "pred_dir": pred_dir,
        "actual_dir": actual_dir,
        "pred_correct": pred_correct,
        "entry_price": entry,
        "exit_price": exit_px,
        "exit_reason": reason,
        "pnl_usdc": t.get("pnl_usdc"),
        "closed_at": t.get("closed_at") or t.get("resolved_at"),
        "timestamp": t.get("timestamp"),
        "edge_min_cents": emin.get("edge_cents"),
        "edge_min_sec": emin.get("sec_into"),
        "edge_min_at_utc": emin.get("at_utc"),
        "edge_max_cents": emax.get("edge_cents"),
        "edge_max_sec": emax.get("sec_into"),
        "edge_max_at_utc": emax.get("at_utc"),
        "edge_sample_count": c5.get("sample_count"),
        "edge_scan_from_sec": c5.get("scan_from_sec"),
        "candle_5m_side": c5.get("side"),
    }


def _recent_trip_rows(legs: list[dict]) -> list[dict]:
    return [_trip_row_from_leg(t) for t in reversed(legs[-40:])]


def _live_recent_stats(closed: list[dict]) -> dict:
    """Dashboard stats from recent closed legs (accurate for $1 stake sessions)."""
    recent = closed[-40:]
    pnls = [float(t.get("pnl_usdc") or 0) for t in recent]
    wins = sum(1 for p in pnls if p >= 0)
    return {
        "recent_pnl_usdc": round(sum(pnls), 2),
        "recent_wins": wins,
        "recent_losses": len(recent) - wins,
        "recent_legs": len(recent),
    }


def build_paper_dashboard_payload(
    state: dict,
    *,
    status: dict | None = None,
    pm: PolymarketPublic | None = None,
) -> dict:
    """Dashboard /api/paper-scalp — same filters as live, paper bankroll."""
    state = normalize_state(state)
    starting = PAPER_STARTING_CAPITAL
    pnl = float(state.get("total_pnl", 0))
    locked = sum(
        float(p.get("size_usdc", 0))
        for p in state.get("pending_positions", [])
        if p.get("status") == "OPEN"
    )
    cap = round(starting + pnl - locked, 2)
    open_pos = None
    live_edge = None
    pending = [
        p for p in state.get("pending_positions", []) if p.get("status") == "OPEN"
    ]
    if pending:
        open_pos = pending[0]
        if pm and open_pos.get("token_id"):
            edge, bid, ask = pm.get_position_edge_price(open_pos["token_id"])
            live_edge = {
                "edge": edge,
                "bid": bid,
                "ask": ask,
                "edge_cents": round(edge * 100) if edge is not None else None,
            }
    trips = _recent_trip_rows(list(state.get("paper_trades", [])))
    cid = status.get("current_candle_open_ms") if status else None
    live_watch = None
    if cid:
        live_watch = (state.get("candle_5m_edge") or {}).get(str(cid))
    reentry = get_reentry_ready(state, int(cid)) if cid else None
    return {
        "enabled": True,
        "mode": "paper_live_filters",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "starting_capital": starting,
        "paper_capital": cap,
        "total_pnl": round(pnl, 2),
        "return_pct": round((cap / starting - 1) * 100, 2) if starting else 0,
        "wins": int(state.get("wins", 0)),
        "losses": int(state.get("losses", 0)),
        "total_legs": int(state.get("total_trades", 0)),
        "open_position": open_pos,
        "live_edge": live_edge,
        "reentry_ready": reentry is not None,
        "candle_edge_live": live_watch,
        "candle_5m_edge_live": live_watch,
        "candle_5m_edge_history": list(reversed(state.get("candle_5m_edge_history", [])[-8:])),
        "recent_trips": trips,
        "rules": {
            "min_confidence": MIN_CONFIDENCE,
            "min_entry_price": MIN_ENTRY_EDGE_PRICE,
            "max_buy_price": MAX_EDGE_PRICE,
            "reentry_min_price": REENTRY_MIN_EDGE_PRICE,
            "reentry_max_price": REENTRY_MAX_EDGE_PRICE,
            "stop_loss_price": STOP_LOSS_PRICE,
            "stake_usdc": TRADE_SIZE_USDC,
            "price_hunt_until_sec": PRICE_HUNT_UNTIL_SEC,
            "signal_sec": f"{SIGNAL_SEC_MIN}-{SIGNAL_SEC_MAX}",
            "buy_band": (
                f"{PolymarketPublic.fmt_cents(MIN_ENTRY_EDGE_PRICE)}-"
                f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)}"
            ),
        },
        "candle": {
            "open_ms": status.get("current_candle_open_ms") if status else None,
            "sec_into": status.get("seconds_into_candle") if status else None,
            "predicted": status.get("predicted_this_candle") if status else None,
        },
    }


def build_live_dashboard_payload(
    state: dict,
    *,
    status: dict | None = None,
    pm: PolymarketPublic | None = None,
    trader: PolymarketTrader | None = None,
) -> dict:
    """Dashboard /api/live-trader — same round-trip table as paper."""
    state = normalize_state(state)
    pnl = float(state.get("total_pnl", 0))
    collateral = None
    if trader is not None:
        try:
            collateral = round(trader.collateral_balance_usdc(), 2)
        except Exception:
            collateral = None
    locked = sum(
        float(t.get("size_usdc", 0))
        for t in open_live_trades(state)
    )
    cap = collateral if collateral is not None else None
    open_pos = None
    live_edge = None
    opens = open_live_trades(state)
    if opens:
        t = opens[0]
        open_pos = {
            "side": t.get("side"),
            "entry_price": t.get("price"),
            "token_id": t.get("token_id"),
            "candle_open_ms": t.get("candle_open_ms"),
            "confidence": t.get("confidence"),
            "shares": t.get("shares"),
            "size_usdc": t.get("size_usdc"),
        }
        if pm and t.get("token_id"):
            edge, bid, ask = pm.get_position_edge_price(t["token_id"])
            live_edge = {
                "edge": edge,
                "bid": bid,
                "ask": ask,
                "edge_cents": round(edge * 100) if edge is not None else None,
            }
    closed = [
        t
        for t in state.get("trades", [])
        if str(t.get("status", "")).upper() in _LIVE_CLOSED_STATUSES
    ]
    trips = _recent_trip_rows(closed)
    recent_stats = _live_recent_stats(closed)
    allows_trade = True
    cap_halt = None
    if trader is not None:
        try:
            allows_trade, cap_halt = capital_allows_trading(
                trader=trader, state=state, paper=False
            )
        except Exception:
            pass
    cid = status.get("current_candle_open_ms") if status else None
    live_watch = None
    if cid:
        live_watch = (state.get("candle_5m_edge") or {}).get(str(cid))
    reentry = get_reentry_ready(state, int(cid)) if cid else None
    open_rows = []
    for t in opens:
        open_rows.append(
            {
                "side": t.get("side"),
                "price": t.get("price"),
                "shares": t.get("shares"),
                "candle_open_ms": t.get("candle_open_ms"),
                "confidence": t.get("confidence"),
                "status": t.get("status"),
            }
        )
    trades = state.get("trades") or []
    return {
        "enabled": True,
        "mode": "live",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "collateral_usdc": collateral,
        "paper_capital": cap,
        "locked_usdc": round(locked, 2),
        "total_pnl": round(pnl, 2),
        "return_pct": None,
        "wins": int(state.get("wins", 0)),
        "losses": int(state.get("losses", 0)),
        "total_legs": int(state.get("total_trades", 0)),
        "open_position": open_pos,
        "live_edge": live_edge,
        "reentry_ready": reentry is not None,
        "candle_edge_live": live_watch,
        "candle_5m_edge_live": live_watch,
        "candle_5m_edge_history": list(
            reversed(state.get("candle_5m_edge_history", [])[-8:])
        ),
        "recent_trips": trips,
        "hunt_outcomes": list(
            reversed(list((state.get("hunt_outcomes") or {}).values())[-12:])
        ),
        "open_trades": open_rows,
        "last_trade": trades[-1] if trades else None,
        "recent_stats": recent_stats,
        "trading_halted": not allows_trade,
        "capital_usdc": cap_halt,
        "rules": {
            "min_confidence": MIN_CONFIDENCE,
            "min_entry_price": MIN_ENTRY_EDGE_PRICE,
            "max_buy_price": MAX_EDGE_PRICE,
            "reentry_min_price": REENTRY_MIN_EDGE_PRICE,
            "reentry_max_price": REENTRY_MAX_EDGE_PRICE,
            "stop_loss_price": STOP_LOSS_PRICE,
            "stake_usdc": TRADE_SIZE_USDC,
            "price_hunt_until_sec": PRICE_HUNT_UNTIL_SEC,
            "signal_sec": f"{SIGNAL_SEC_MIN}-{SIGNAL_SEC_MAX}",
            "buy_band": (
                f"{PolymarketPublic.fmt_cents(MIN_ENTRY_EDGE_PRICE)}-"
                f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)}"
            ),
        },
        "candle": {
            "open_ms": status.get("current_candle_open_ms") if status else None,
            "sec_into": status.get("seconds_into_candle") if status else None,
            "predicted": status.get("predicted_this_candle") if status else None,
        },
    }


def push_paper_dashboard(
    state: dict,
    *,
    status: dict | None = None,
    pm: PolymarketPublic | None = None,
) -> None:
    url = PAPER_SCALP_PUSH_URL
    if not url:
        return
    headers = {"Content-Type": "application/json"}
    if PAPER_SCALP_PUSH_SECRET:
        headers["X-Paper-Scalp-Secret"] = PAPER_SCALP_PUSH_SECRET
    try:
        requests.post(
            url,
            json=build_paper_dashboard_payload(state, status=status, pm=pm),
            headers=headers,
            timeout=10,
        )
    except Exception as e:
        log_error(f"Paper dashboard push failed: {e}")


def push_live_dashboard(
    state: dict,
    *,
    status: dict | None = None,
    pm: PolymarketPublic | None = None,
    trader: PolymarketTrader | None = None,
) -> None:
    """POST full live dashboard (round-trips + CLOB cash) to predictor."""
    url = os.environ.get("TRADER_SNAPSHOT_PUSH_URL", "").strip()
    if not url:
        return
    if status is None:
        status = get_predictor_status()
    if pm is None:
        pm = PolymarketPublic()
    headers = {"Content-Type": "application/json"}
    secret = os.environ.get("TRADER_SNAPSHOT_SECRET", "").strip()
    if secret:
        headers["X-Trader-Snapshot-Secret"] = secret
    try:
        payload = build_live_dashboard_payload(
            state, status=status, pm=pm, trader=trader
        )
        requests.post(
            url, json=payload, headers=headers, timeout=TRADER_DASHBOARD_TIMEOUT
        )
    except Exception as e:
        log_error(f"Live dashboard push failed: {e}")


_STOP_DASH_PUSH_AT = 0.0
_DASH_PUSH_IN_FLIGHT = False


def push_live_dashboard_async(
    state: dict,
    *,
    status: dict | None = None,
    pm: PolymarketPublic | None = None,
    trader: PolymarketTrader | None = None,
) -> None:
    """Non-blocking dashboard push — max one in flight (never DDoS the predictor)."""
    global _DASH_PUSH_IN_FLIGHT

    if _DASH_PUSH_IN_FLIGHT:
        return
    snap = dict(state)

    def _run() -> None:
        global _DASH_PUSH_IN_FLIGHT
        try:
            push_live_dashboard(
                snap, status=status, pm=pm, trader=trader
            )
        finally:
            _DASH_PUSH_IN_FLIGHT = False

    _DASH_PUSH_IN_FLIGHT = True
    threading.Thread(
        target=_run,
        daemon=True,
        name="dash-push",
    ).start()


def stop_loss_loop(trader: PolymarketTrader) -> None:
    """Dedicated cash-out loop (reloads state from disk every poll)."""
    global _STOP_DASH_PUSH_AT
    watch_at: dict[str, float] = {}
    last_sync = 0.0
    pm = PolymarketPublic()
    log_trade(
        f"Stop-loss thread started (poll={STOP_LOSS_POLL}s, "
        f"trigger≤{PolymarketPublic.fmt_cents(STOP_LOSS_PRICE + STOP_LOSS_ANTICIPATE)}, "
        f"bid={'on' if STOP_LOSS_USE_BID else 'off'})"
    )
    while True:
        try:
            state = load_state()
            now = time.time()
            if now - last_sync >= WALLET_SYNC_INTERVAL_SEC:
                sync_wallet_open_positions(state, trader)
                last_sync = now
            fired = monitor_stop_losses(state, trader, pm, watch_log_at=watch_at)
            now_push = time.time()
            if fired or now_push - _STOP_DASH_PUSH_AT >= STOP_DASHBOARD_PUSH_SEC:
                state = load_state()
                push_live_dashboard_async(state, trader=trader, pm=pm)
                _STOP_DASH_PUSH_AT = now_push
            # 10ms fast-path: first-entry + retrade buys (disk-backed entry_hunt / reentry_ready).
            state = load_state()
            status = _cached_predictor_status()
            if status:
                cid = int(status.get("current_candle_open_ms", 0) or 0)
                sec = int(status.get("seconds_into_candle", 0) or 0)
                hunt_sec = hunt_sec_into(cid, sec)
                if cid:
                    if ensure_entry_hunt_for_candle(state, cid, hunt_sec):
                        save_state(state)
                blocked, _why = blocks_live_entry(state, cid)
                if (
                    cid
                    and not blocked
                    and (
                        get_reentry_ready(state, cid)
                        or get_entry_hunt(state, cid)
                    )
                    and try_live_buy_tick(
                        state,
                        trader,
                        pm,
                        candle_id=cid,
                        hunt_sec=hunt_sec,
                    )
                ):
                    save_state(state)
        except Exception as e:
            log_error(f"Stop-loss thread error: {e}")
        time.sleep(STOP_LOSS_POLL)


def run_bot(*, paper: bool, live: bool) -> None:
    if live and paper:
        raise SystemExit("Use either --paper or --live, not both")

    if live and os.environ.get("LIVE_TRADING_ENABLED", "0").strip() not in (
        "1",
        "true",
        "yes",
    ):
        raise SystemExit(
            "Live trading is armed but disabled. Set LIVE_TRADING_ENABLED=1 "
            "(e.g. bash scripts/start_live_trader.sh) when you are ready."
        )

    mode = "LIVE" if live else "PAPER"
    log("=" * 60)
    log("BTC AI AUTO-TRADER")
    log(f"  Mode: {mode}")
    log(f"  Predictor: {PREDICTOR_URL}")
    log(f"  Min confidence: {MIN_CONFIDENCE:.0%}")
    log(
        f"  Max buy price (edge): {PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)} "
        f"(${MAX_EDGE_PRICE:.2f}) — same cents as Polymarket Up/Down buttons"
    )
    log(
        f"  Buy band (1st entry): "
        f"{PolymarketPublic.fmt_cents(MIN_ENTRY_EDGE_PRICE)}-"
        f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)} ask"
    )
    log(f"  Trade size: ${TRADE_SIZE_USDC:.2f}")
    log(f"  Min capital to trade: ${MIN_TRADING_CAPITAL_USDC:.2f} (halt new buys below)")
    log(
        f"  Quick exec: FOK buy/sell, {QUICK_EXEC_RETRIES} retries, "
        f"slip {QUICK_EXEC_SLIP_TICKS}, {QUICK_EXEC_RETRY_DELAY}s between"
    )
    log(
        f"  Retrade cycle: up to {MAX_TRADES_PER_CANDLE} entries/candle — "
        f"cash out on stop, re-buy when ask "
        f"{PolymarketPublic.fmt_cents(REENTRY_MIN_EDGE_PRICE)}-"
        f"{PolymarketPublic.fmt_cents(REENTRY_MAX_EDGE_PRICE)}"
    )
    if STOP_LOSS_ENABLED:
        log(
            f"  Cash-out: bid/ui ≤ trigger "
            f"(stop {PolymarketPublic.fmt_cents(STOP_LOSS_PRICE)} + "
            f"{PolymarketPublic.fmt_cents(STOP_LOSS_ANTICIPATE)} anticipate) "
            f"or mandatory last {FORCE_EXIT_LAST_SEC}s (sec ≥ {PAPER_FORCE_EXIT_SEC})"
        )
    log(
        f"  Signal window: {SIGNAL_SEC_MIN}-{SIGNAL_SEC_MAX}s "
        f"(arm/hunt until {ENTRY_ARM_UNTIL_SEC}s once conf ≥ {MIN_CONFIDENCE:.0%})"
    )
    log(f"  Auto-redeem: every {REDEEM_EVERY_N} trade(s), interval {REDEEM_INTERVAL_SEC}s")
    log("=" * 60)

    state = normalize_state(load_state())
    pm_public = PolymarketPublic()
    if paper:
        push_paper_dashboard(state, pm=pm_public)
    trader: PolymarketTrader | None = None
    if live:
        trader = PolymarketTrader()
        sync_wallet_open_positions(state, trader)
        save_state(state)
        import threading

        from snapshot_server import start_snapshot_server, update_snapshot

        start_snapshot_server()

        threading.Thread(
            target=stop_loss_loop, args=(trader,), daemon=True, name="stop-loss"
        ).start()
        if REDEEM_ON_STARTUP:
            threading.Thread(
                target=run_auto_redeem,
                args=(state, trader),
                kwargs={"paper": False, "reason": "startup", "force": True},
                daemon=True,
            ).start()

    last_signal_log_candle: int | None = None
    last_periodic_redeem = 0.0
    last_snapshot_publish = 0.0
    last_paper_dashboard_push = 0.0
    # candle_open_ms → {prediction, conf, min_ask, blocked_logged, traded}
    armed: dict[int, dict] = {}

    while True:
        try:
            state = normalize_state(load_state())
            resolve_paper_trades(state)

            if live and trader is not None and time.time() - last_snapshot_publish >= 15:
                try:
                    from snapshot_server import start_snapshot_server, update_snapshot

                    status_snap = _cached_predictor_status()
                    snap = build_live_dashboard_payload(
                        state,
                        status=status_snap,
                        pm=pm_public,
                        trader=trader,
                    )
                    update_snapshot(snap)
                    push_live_dashboard_async(
                        state,
                        status=status_snap,
                        pm=pm_public,
                        trader=trader,
                    )
                    last_snapshot_publish = time.time()
                except Exception as e:
                    log_error(f"Live dashboard publish failed: {e}")

            # Tick edge scan every loop (even while OPEN) so post-stop band windows are visible.
            status_edge = _cached_predictor_status()
            if status_edge:
                cid_edge = int(status_edge.get("current_candle_open_ms", 0) or 0)
                sec_edge = int(status_edge.get("seconds_into_candle", 0) or 0)
                hunt_edge = hunt_sec_into(cid_edge, sec_edge)
                run_paper_candle_edge_scans(state, pm_public, cid_edge, hunt_edge)

            # Stop-loss thread owns cash-out; keep hunting new candles while older legs exit.
            if paper:
                status_pre = _cached_predictor_status()
                sec_pre = (
                    int(status_pre.get("seconds_into_candle", 0)) if status_pre else None
                )
                cid_pre = (
                    int(status_pre.get("current_candle_open_ms", 0)) if status_pre else 0
                )
                run_paper_candle_edge_scans(state, pm_public, cid_pre, sec_pre)
                stop_fired = monitor_paper_stop_losses(state, pm_public)
                if stop_fired:
                    run_paper_candle_edge_scans(state, pm_public, cid_pre, sec_pre)
                has_open = paper_has_open_positions(state)
                push_every = 3.0 if (state.get("candle_5m_edge") or {}).get(str(cid_pre)) else 8.0
                if time.time() - last_paper_dashboard_push >= push_every:
                    push_paper_dashboard(state, status=status_pre, pm=pm_public)
                    last_paper_dashboard_push = time.time()
                if has_open or stop_fired:
                    time.sleep(STOP_LOSS_POLL)
                    continue

            if (
                live
                and trader is not None
                and time.time() - last_periodic_redeem >= REDEEM_INTERVAL_SEC
            ):
                run_auto_redeem(
                    state, trader, paper=False, reason="periodic", force=True
                )
                last_periodic_redeem = time.time()

            global _CAPITAL_HALT_LOG_AT
            allows, cap_usdc = capital_allows_trading(
                trader=trader, state=state, paper=paper
            )
            if not allows:
                now_cap = time.time()
                if now_cap - _CAPITAL_HALT_LOG_AT >= 60:
                    _CAPITAL_HALT_LOG_AT = now_cap
                    log_error(
                        f"TRADING HALTED — capital ${cap_usdc:.2f} < "
                        f"${MIN_TRADING_CAPITAL_USDC:.2f} (no new buys; "
                        f"stop-loss still manages open legs)"
                    )
                time.sleep(POLL_INTERVAL)
                continue

            status = _cached_predictor_status()
            if not status:
                log_error("Predictor offline")
                time.sleep(5)
                continue

            if not status.get("ws_healthy") or not status.get("model_ready"):
                log("Predictor not ready (ws/model)")
                time.sleep(2)
                continue

            candle_id = int(status.get("current_candle_open_ms", 0))
            sec_into = int(status.get("seconds_into_candle", 0))
            hunt_sec = hunt_sec_into(candle_id, sec_into)

            # Fast-path LIVE buy (first entry + retrade) — also polled every 10ms in stop thread.
            blocked_entry, _why_entry = blocks_live_entry(state, candle_id)
            if (
                live
                and trader is not None
                and not blocked_entry
                and (
                    get_reentry_ready(state, candle_id)
                    or get_entry_hunt(state, candle_id)
                )
                and try_live_buy_tick(
                    state,
                    trader,
                    pm_public,
                    candle_id=candle_id,
                    hunt_sec=hunt_sec,
                )
            ):
                time.sleep(REENTRY_POLL_INTERVAL)
                continue

            predicted = bool(status.get("predicted_this_candle"))

            for old_key in list((state.get("candle_5m_edge") or {}).keys()):
                if int(old_key) != candle_id:
                    finalize_candle_5m_edge_scan(state, int(old_key))

            # Drop armed state from finished candles (no trade placed).
            for old_cid in list(armed.keys()):
                if old_cid != candle_id:
                    finalize_armed_candle(state, old_cid, armed.pop(old_cid))
                    save_state(state)

            # Keep only current-candle re-entry / entry-hunt markers.
            cleaned = False
            for old_cid in list((state.get("reentry_ready") or {}).keys()):
                if int(old_cid) != candle_id:
                    state.get("reentry_ready", {}).pop(old_cid, None)
                    cleaned = True
            for old_cid in list((state.get("entry_hunt") or {}).keys()):
                if int(old_cid) != candle_id:
                    state.get("entry_hunt", {}).pop(old_cid, None)
                    cleaned = True
            if cleaned:
                save_state(state)

            entries = trade_count_for_candle(state, candle_id)
            reentry = get_reentry_ready(state, candle_id)
            hunt_until = (
                reentry_hunt_until_sec()
                if reentry is not None
                else PRICE_HUNT_UNTIL_SEC
            )
            can_reenter = (
                reentry is not None
                and REENTRY_AFTER_STOP_ENABLED
                and entries < MAX_TRADES_PER_CANDLE
                and hunt_sec >= 0
                and hunt_sec <= hunt_until
            )
            if candle_id in state.get("traded_candles", []) and not can_reenter:
                armed.pop(candle_id, None)
                time.sleep(POLL_INTERVAL)
                continue

            in_signal_window = SIGNAL_SEC_MIN <= hunt_sec <= SIGNAL_SEC_MAX
            in_entry_phase = SIGNAL_SEC_MIN <= hunt_sec <= ENTRY_ARM_UNTIL_SEC
            # After a stop-loss, allow continued hunt (re-entry) until REENTRY_HUNT_UNTIL_SEC.
            in_price_hunt = (
                hunt_sec <= hunt_until
                and (
                    candle_id in armed
                    or can_reenter
                    or get_entry_hunt(state, candle_id) is not None
                )
            )

            if not in_entry_phase and not in_price_hunt:
                if candle_id in armed and hunt_sec > PRICE_HUNT_UNTIL_SEC:
                    finalize_armed_candle(state, candle_id, armed.pop(candle_id))
                    save_state(state)
                time.sleep(POLL_INTERVAL)
                continue

            prediction = get_prediction(candle_id)
            if not prediction and candle_id in armed:
                prediction = armed[candle_id].get("prediction")
            if not prediction:
                if predicted and in_entry_phase:
                    log_error(f"No prediction for candle {candle_id}")
                time.sleep(POLL_INTERVAL)
                continue

            conf = prediction_confidence(prediction)
            pred_dir = int(prediction.get("pred_dir", 0))
            direction = "UP" if pred_dir == 1 else "DOWN"

            reentry_now = get_reentry_ready(state, candle_id)
            if can_reenter and reentry_now is not None:
                arm_retrade_hunt(
                    state,
                    armed,
                    candle_id,
                    prediction,
                    hunt_until=hunt_until,
                    entries=entries,
                )
            elif conf >= MIN_CONFIDENCE and candle_id not in armed:
                floor_ask, cap_ask = buy_edge_bounds(None)
                armed[candle_id] = {
                    "prediction": prediction,
                    "conf": conf,
                    "min_ask": None,
                    "blocked_logged": False,
                    "traded": False,
                    "edge_cap": cap_ask,
                    "edge_floor": floor_ask,
                    "is_reentry": False,
                }
                if persist_entry_hunt(state, candle_id, prediction):
                    save_state(state)
                late = hunt_sec > SIGNAL_SEC_MAX
                log_trade(
                    f"Armed {direction} conf={conf:.1%}"
                    f"{' (late arm)' if late else ''} — hunting buy "
                    f"{PolymarketPublic.fmt_cents(floor_ask)}-"
                    f"{PolymarketPublic.fmt_cents(cap_ask)} until {hunt_until}s"
                )

            sync_armed_from_entry_hunt(state, armed, candle_id, prediction)

            if candle_id != last_signal_log_candle:
                log_signal(
                    f"Signal {direction} conf={conf:.1%} p_up={float(prediction.get('pred_proba', 0)):.3f} "
                    f"sec={sec_into} model={prediction.get('model_version', '')}"
                )
                last_signal_log_candle = candle_id

            if candle_id not in armed and not get_entry_hunt(state, candle_id):
                if (
                    not can_reenter
                    and in_signal_window
                    and conf < MIN_CONFIDENCE
                ):
                    skip_logged = state.setdefault("_conf_skip_logged", set())
                    if candle_id not in skip_logged:
                        log(
                            f"Skip: Confidence {conf:.1%} < {MIN_CONFIDENCE:.0%} "
                            f"(sec={sec_into})"
                        )
                        skip_logged.add(candle_id)
                elif ensure_entry_hunt_for_candle(state, candle_id, hunt_sec):
                    sync_armed_from_entry_hunt(state, armed, candle_id, prediction)
                    save_state(state)
                time.sleep(
                    REENTRY_POLL_INTERVAL if can_reenter else POLL_INTERVAL
                )
                continue

            if hunt_sec > hunt_until:
                if can_reenter and hunt_sec > hunt_until:
                    log_trade(
                        f"Re-entry window ended for {candle_slug(candle_id)} "
                        f"(sec {hunt_sec} > {hunt_until})"
                    )
                    pop_reentry_ready(state, candle_id)
                finalize_armed_candle(state, candle_id, armed.pop(candle_id, {}))
                save_state(state)
                time.sleep(ARMED_POLL_INTERVAL)
                continue

            market = pm_public.get_market_for_candle(candle_id)
            if not market:
                log_error(
                    f"No Polymarket market for {candle_slug(candle_id)} (sec={sec_into}, will retry)"
                )
                time.sleep(ARMED_POLL_INTERVAL)
                continue

            reentry = get_reentry_ready(state, candle_id)
            if conf >= MIN_CONFIDENCE or reentry is not None:
                pred_for_scan = dict(prediction) if prediction else {"candle_open_ms": candle_id}
                if reentry is not None:
                    pred_for_scan["pred_dir"] = int(reentry.get("pred_dir", pred_dir))
                ensure_candle_5m_edge_scan(
                    state, pm_public, market, pred_for_scan, hunt_sec
                )
            run_paper_candle_edge_scans(state, pm_public, candle_id, hunt_sec)

            hunt_pred_dir = int(
                prediction.get("pred_dir", 1 if prediction.get("pred_proba", 0.5) >= 0.5 else 0)
            )
            if reentry is not None:
                hunt_pred_dir = int(reentry.get("pred_dir", hunt_pred_dir))
            up_token, down_token = pm_public.get_token_ids(market)
            hunt_token = up_token if hunt_pred_dir == 1 else down_token
            if live and ENTRY_REST_ONLY and hunt_token:
                trade_bid, trade_ask = pm_public.get_rest_best_quotes(hunt_token)
            else:
                trade_bid, trade_ask = (
                    pm_public.get_best_quotes(hunt_token) if hunt_token else (None, None)
                )
            trade_display = (
                (trade_bid + trade_ask) / 2
                if trade_bid is not None and trade_ask is not None
                else (trade_ask or trade_bid)
            )

            track_armed_min_ask(armed, candle_id, pm_public, market, prediction, ask=trade_ask)

            floor_ask, cap_ask = buy_edge_bounds(reentry)
            if reentry is not None:
                reentry_pred = int(reentry.get("pred_dir", hunt_pred_dir))
                if hunt_pred_dir != reentry_pred:
                    time.sleep(REENTRY_POLL_INTERVAL)
                    continue
            side, price, reason = should_trade(
                prediction,
                market,
                state,
                pm_public,
                max_edge_price=cap_ask,
                min_edge_price=floor_ask,
                display_mid=trade_display,
                ask=trade_ask,
                is_reentry=reentry is not None,
            )
            hunt_sleep = (
                REENTRY_POLL_INTERVAL
                if reentry is not None
                else (ARMED_POLL_INTERVAL if candle_id in armed else POLL_INTERVAL)
            )
            if live and reentry is not None and not _open_leg_on_candle(state, candle_id):
                hunt_sleep = min(hunt_sleep, REENTRY_POLL_INTERVAL)
            if (state.get("candle_5m_edge") or {}).get(str(candle_id)) and sec_into >= 275:
                hunt_sleep = min(hunt_sleep, 0.35)
            if reason:
                info = armed.get(candle_id, {})
                if conf >= MIN_CONFIDENCE and "buy ask" in reason and not info.get(
                    "blocked_logged"
                ):
                    log_trade(
                        f"Blocked: {reason} — conf {conf:.1%} OK, waiting for ask in "
                        f"{PolymarketPublic.fmt_cents(floor_ask)}-"
                        f"{PolymarketPublic.fmt_cents(cap_ask)} "
                        f"(sec={sec_into}, hunt until {hunt_until}s)"
                    )
                    info["blocked_logged"] = True
                elif "Confidence" in reason:
                    log(f"Skip: {reason} (sec={sec_into})")
                time.sleep(hunt_sleep)
                continue

            if live and entry_blocked(state, candle_id):
                time.sleep(hunt_sleep)
                continue

            entry_num = trade_count_for_candle(state, candle_id) + 1
            leg_kind = "retrade" if reentry is not None else "entry"
            log_trade(
                f"Execute {mode} {leg_kind} {entry_num}/{MAX_TRADES_PER_CANDLE}: "
                f"{side} @ ${price:.3f} (conf {conf:.1%}, "
                f"band {PolymarketPublic.fmt_cents(floor_ask)}-"
                f"{PolymarketPublic.fmt_cents(cap_ask)})"
            )

            if paper:
                record_paper_trade(
                    state, prediction, market, side, price, sec_into=sec_into
                )
                mark_candle_used(state, candle_id)
                bump_trade_count(state, candle_id)
                pop_reentry_ready(state, candle_id)
                armed.pop(candle_id, None)
                state["trades_since_redeem"] = int(state.get("trades_since_redeem", 0)) + 1
                save_state(state)
                push_paper_dashboard(state, status=status, pm=pm_public)
                maybe_auto_redeem(state, None, paper=True)
            else:
                assert trader is not None
                bought = try_live_buy_tick(
                    state,
                    trader,
                    pm_public,
                    candle_id=candle_id,
                    hunt_sec=hunt_sec,
                )
                if bought:
                    armed.pop(candle_id, None)
                    state["trades_since_redeem"] = int(
                        state.get("trades_since_redeem", 0)
                    ) + 1
                time.sleep(hunt_sleep)
                continue

        except KeyboardInterrupt:
            log("Stopped by user")
            break
        except Exception as e:
            log_error(f"Loop error: {e}")
            time.sleep(5)

        time.sleep(POLL_INTERVAL)


def _shield_set_predictor_status(
    sec_into: int,
    candle_ms: int = 1,
    latest_price: float | None = None,
) -> None:
    global _PREDICTOR_STATUS_CACHE
    st = {
        "seconds_into_candle": sec_into,
        "current_candle_open_ms": candle_ms,
        "ws_healthy": True,
        "model_ready": True,
    }
    if latest_price is not None:
        st["latest_price"] = latest_price
        st["latest_price_age_ms"] = 100
    _PREDICTOR_STATUS_CACHE = (time.time(), st)


def run_shield_self_test() -> None:
    """Paper-style checks for stop-loss logic (no orders)."""
    log("=" * 60)
    log("SHIELD SELF-TEST (paper logic, no live orders)")
    errors: list[str] = []

    cases = [
        (0.54, 0.60, True),
        (0.55, 0.60, True),
        (0.59, 0.60, False),
        (0.60, 0.54, True),
        (None, None, False),
    ]
    old = STOP_LOSS_PRICE
    try:
        for ui, bid, expect in cases:
            got = should_trigger_stop_loss(ui_mid=ui, bid=bid)
            if got != expect:
                errors.append(f"trigger ui={ui} bid={bid}: got {got} want {expect}")
        if not any("trigger ui" in e for e in errors):
            log(f"  Stop trigger ≤ {PolymarketPublic.fmt_cents(old)}: OK")

        th_72 = stop_trigger_threshold(0.72)
        if th_72 > 0.58 + 1e-6 or th_72 < 0.58 - 1e-6:
            errors.append(f"72¢ entry trigger: got {th_72:.2f} want 0.58")
        elif not should_trigger_stop_loss(ui_mid=None, bid=0.58, entry_price=0.72):
            errors.append("72¢ entry: bid 58¢ should trigger")
        elif should_trigger_stop_loss(ui_mid=None, bid=0.59, entry_price=0.72):
            errors.append("72¢ entry: bid 59¢ should not trigger")
        else:
            log("  72¢ entry → cash-out at bid≤58¢: OK")

        if in_mandatory_cashout_window(296, 1, 1):
            errors.append("sec 296 should not be mandatory exit")
        if not in_mandatory_cashout_window(PAPER_FORCE_EXIT_SEC, 1, 1):
            errors.append(f"sec {PAPER_FORCE_EXIT_SEC} should be mandatory")
        else:
            log(f"  Mandatory last {FORCE_EXIT_LAST_SEC}s (sec≥{PAPER_FORCE_EXIT_SEC}): OK")

        latch_px = _fallback_cashout_fill_px(
            {"price": 0.72}, bid=0.29, ui_mid=0.29, edge=0.29
        )
        if latch_px != STOP_LOSS_MIN_SELL_PRICE:
            errors.append(
                f"collapsed bid 29¢ must latch at floor {STOP_LOSS_MIN_SELL_PRICE}, got {latch_px}"
            )
        else:
            log(f"  Collapsed bid latches at floor {PolymarketPublic.fmt_cents(latch_px)}: OK")
        if _stop_cashout_limit_price(0.54) != 0.54:
            errors.append("bid 54¢ stop limit must be 54¢")
        elif _stop_cashout_limit_price(0.26) != STOP_LOSS_MIN_SELL_PRICE:
            errors.append("bid 26¢ stop limit must be floor not 26¢")
        elif _stop_cashout_limit_price(0.21) != STOP_LOSS_MIN_SELL_PRICE:
            errors.append("bid 21¢ stop limit must latch at floor not 21¢")
        else:
            log("  Stop sell limit 50¢-55¢ band (never below floor): OK")

        st_re = normalize_state(None)
        st_re["candle_trade_counts"] = {str(1): MAX_TRADES_PER_CANDLE}
        set_reentry_ready(st_re, 1, 0)
        if st_re.get("reentry_ready"):
            errors.append("reentry should block at MAX_TRADES_PER_CANDLE")
        else:
            log(f"  Max {MAX_TRADES_PER_CANDLE} entries/candle (not sell retries): OK")

        fake_pred = {"pred_dir": 0, "pred_proba": 0.1, "confidence": 0.95}
        fake_market = {
            "markets": [{"clobTokenIds": '["tok_up","tok_down"]'}],
        }
        re_floor, re_cap = buy_edge_bounds({"pred_dir": 0})
        side, px, blk = should_trade(
            fake_pred,
            fake_market,
            st_re,
            PolymarketPublic(),
            max_edge_price=re_cap,
            min_edge_price=re_floor,
            display_mid=0.65,
            ask=0.37,
            is_reentry=True,
        )
        if side is not None:
            errors.append("reentry must block ask 37¢ even if UI 65¢")
        else:
            log("  Block buy ask 37¢ (UI 65¢ re-entry trap): OK")

        side2, px2, blk2 = should_trade(
            {"pred_dir": 1, "confidence": 0.42, "pred_proba": 0.71},
            fake_market,
            st_re,
            PolymarketPublic(),
            max_edge_price=re_cap,
            min_edge_price=re_floor,
            ask=0.68,
            is_reentry=True,
        )
        if side2 != "UP" or px2 is None:
            errors.append(f"retrade must buy at 68¢ when conf 42% (got {side2}, {blk2})")
        else:
            log("  Retrade buys at 68¢ without live 90% re-check: OK")

        side3, px3, blk3 = should_trade(
            {"pred_dir": 1, "confidence": 0.91, "pred_proba": 0.91},
            fake_market,
            st_re,
            PolymarketPublic(),
            max_edge_price=re_cap,
            min_edge_price=re_floor,
            ask=0.58,
            is_reentry=True,
        )
        if side3 is not None:
            errors.append("retrade must block ask 58¢ (below 65¢ floor)")
        else:
            log("  Retrade blocks ask 58¢ (need ≥65¢): OK")

        if not _entry_price_in_band(0.37):
            log("  Entry band rejects 37¢: OK")
        elif True:
            errors.append("entry band should reject 37¢")

        # OUT-OF-BAND FILL GUARD: a FOK market buy can sweep cheap asks and fill at 31¢
        # even when the quoted/stale ask looked in-band (72¢), and the post-buy balance
        # read can lag. The authoritative CLOB trade-history fill must catch the real 31¢
        # entry and emergency-sell it — never track a sub-65¢ position. (Root cause of the
        # "bought DOWN at 31¢/43¢" trades the user reported.)
        class _BadFillClob:
            def get_trades(self, params=None, only_first_page=False, next_cursor=None):
                return [
                    {"side": "BUY", "price": "0.31", "size": "3.23", "timestamp": time.time()}
                ]

        class BadFillTrader(PolymarketPublic):
            _floor_shares = staticmethod(PolymarketTrader._floor_shares)

            def __init__(self) -> None:
                super().__init__()
                self._clob = _BadFillClob()
                self.sold: list[tuple] = []

            def get_token_ids(self, market: dict):
                return "up_tok", "down_tok"

            def get_market_meta(self, market: dict) -> dict:
                return {"condition_id": "c1", "neg_risk": False}

            def collateral_balance_usdc(self, force: bool = False) -> float:
                return 100.0

            def buy_market(self, token_id, usdc_amount, min_ask=None, validated_ask=None):
                return "ord-1", 0.72  # quoted/stale ask looked in-band

            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return 3.23

            def seed_token_balance_cache(self, token_id: str, shares: float) -> None:
                pass

            def sell_market(
                self,
                token_id,
                shares,
                *,
                urgent=False,
                min_price=None,
                stop_target=None,
                allow_sub_floor=False,
                mode="mandatory",
                **kwargs,
            ):
                self.sold.append((token_id, shares))
                return "emergency-sell-1"

        bf = BadFillTrader()
        bf_market = {"slug": "btc-updown", "markets": [{"clobTokenIds": '["up_tok","down_tok"]'}]}
        bf_state = normalize_state(None)
        save_state(bf_state)
        bf_pred = {"candle_open_ms": int(time.time() * 1000) // 300_000 * 300_000, "pred_dir": 0, "pred_proba": 0.9}
        res = execute_live_trade(bf, bf_market, "DOWN", bf_state, bf_pred)  # type: ignore[arg-type]
        tracked_open = [t for t in bf_state.get("trades", []) if t.get("status") == "OPEN"]
        if res is not None or not bf.sold:
            errors.append(
                f"out-of-band fill 31¢ must emergency-sell, got res={res} sold={bf.sold}"
            )
        elif tracked_open:
            errors.append("out-of-band fill must NOT be tracked as OPEN")
        else:
            log("  Out-of-band fill 31¢ (quoted 72¢) → emergency sold, not tracked: OK")

        class _SweepBookPM(PolymarketPublic):
            def rest_ask_levels(self, token_id: str, *, timeout: float | None = None):
                return [(0.35, 5.0), (0.72, 10.0)]

            def get_rest_best_quotes(
                self, token_id: str, *, timeout: float | None = None
            ) -> tuple[float | None, float | None]:
                return 0.60, 0.72

        sb = _SweepBookPM()
        if not sb.entry_book_blocks_sweep("t", floor_ask=0.65, cap_ask=0.75):
            errors.append("book with 35¢ ask must block FOK sweep")
        else:
            log("  Book sweep trap (35¢ hidden ask, 72¢ top): blocked: OK")

        class _AdoptClob:
            def get_trades(self, params=None, only_first_page=False, next_cursor=None):
                return [
                    {"side": "BUY", "price": "0.35", "size": "2.86", "timestamp": time.time()}
                ]

        class _AdoptTrader(PolymarketPublic):
            _floor_shares = staticmethod(PolymarketTrader._floor_shares)

            def __init__(self) -> None:
                super().__init__()
                self._clob = _AdoptClob()
                self.liquidated = 0

            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return 2.86 if self.liquidated == 0 else 0.0

            def sell_market(self, token_id, shares, **kwargs):
                self.liquidated += 1
                return "liq-1"

        class _AdoptPM(PolymarketPublic):
            def get_market_for_candle(self, candle_ms: int):
                return {
                    "slug": f"btc-updown-5m-{candle_ms // 1000}",
                    "markets": [{"clobTokenIds": '["up_tok","down_tok"]'}],
                }

            def get_token_ids(self, market: dict):
                return "up_tok", "down_tok"

        adopt_tr = _AdoptTrader()
        adopt_state = normalize_state(None)
        adopt_pm = _AdoptPM()
        adopt_candle = int(time.time() * 1000) // 300_000 * 300_000
        adopt_status = {
            "current_candle_open_ms": adopt_candle,
            "seconds_into_candle": 120,
        }
        global _WALLET_ADOPT_AT
        _WALLET_ADOPT_AT = 0.0
        adopt_wallet_stop_legs(
            adopt_state, adopt_tr, adopt_pm, status=adopt_status  # type: ignore[arg-type]
        )
        adopted_open = [t for t in adopt_state.get("trades", []) if t.get("status") == "OPEN"]
        if adopted_open or adopt_tr.liquidated < 1:
            errors.append(
                f"adopt_wallet must liquidate 35¢ fill, open={adopted_open} liq={adopt_tr.liquidated}"
            )
        else:
            log("  adopt_wallet rejects 35¢ fill → emergency liquidate: OK")

        class FakePM(PolymarketPublic):
            def __init__(self, mid: float | None, bid: float | None) -> None:
                super().__init__()
                self._mid, self._bid = mid, bid

            def get_display_mid(self, token_id: str) -> float | None:
                return self._mid

            def get_best_bid(self, token_id: str) -> float | None:
                return self._bid

            def get_best_ask(self, token_id: str) -> float | None:
                return None

            def get_best_quotes(
                self, token_id: str, *, timeout: float | None = None
            ) -> tuple[float | None, float | None]:
                return self._bid, None

        pm = FakePM(0.58, 0.52)
        edge, bid, _ = pm.get_position_edge_price("x")
        if edge != 0.52:
            errors.append(f"edge min(mid,bid): got {edge} want 0.52")
        else:
            log("  Edge = min(mid,bid): OK")

        state = {
            "trades": [
                {
                    "status": "OPEN",
                    "side": "UP",
                    "token_id": "t1",
                    "price": 0.67,
                    "shares": 3.51,
                    "size_usdc": 2.0,
                    "candle_open_ms": 1,
                }
            ],
            "paper_trades": [],
            "pending_positions": [],
        }

        class FakeTrader(PolymarketPublic):
            _floor_shares = staticmethod(PolymarketTrader._floor_shares)

            def __init__(self) -> None:
                super().__init__()

                class _Clob:
                    def get_trades(self, _params):
                        return []

                self._clob = _Clob()

            def _invalidate_balance_cache(self) -> None:
                pass

            def seed_token_balance_cache(self, token_id: str, shares: float) -> None:
                pass

            def clob_book_closed(self, token_id: str, *, timeout: float | None = None) -> bool:
                return False

            def get_stop_quotes(self, token_id: str) -> tuple[float | None, float | None]:
                return 0.53, 0.55

            def get_rest_best_quotes(
                self, token_id: str, *, timeout: float | None = None
            ) -> tuple[float | None, float | None]:
                return self.get_stop_quotes(token_id)

            def get_position_edge_price(self, token_id: str):
                return 0.54, 0.53, 0.55

            def get_display_mid(self, token_id: str) -> float | None:
                return 0.54

            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return 3.51

            def sell_market(
                self,
                token_id: str,
                shares: float,
                *,
                urgent: bool = False,
                min_price: float | None = None,
                stop_target: float | None = None,
                allow_sub_floor: bool = False,
                mode: str = "stop",
            ) -> str | None:
                self._last_sell_mode = mode
                return "paper-sell-1"

        _shield_set_predictor_status(120, candle_ms=1)
        fake_trader = FakeTrader()
        monitor_stop_losses(state, fake_trader)  # type: ignore[arg-type]
        t = state["trades"][0]
        if t.get("status") != "STOPPED":
            errors.append(f"sim stop status={t.get('status')}")
        elif getattr(fake_trader, "_last_sell_mode", None) != "stop":
            errors.append(
                f"sim stop must use mode=stop, got {getattr(fake_trader, '_last_sell_mode', None)}"
            )
        else:
            log("  Simulated live stop-loss (REST FOK market, mode=stop): OK")

        # Balance grace: wallet reads 0 but stop must still fire (no blind 60s gap).
        grace_state = {
            "trades": [
                {
                    "status": "OPEN",
                    "side": "DOWN",
                    "token_id": "t2",
                    "price": 0.66,
                    "shares": 0.0,
                    "size_usdc": 20.0,
                    "candle_open_ms": 1,
                    "opened_at": time.time(),
                    "balance_grace_until": time.time() + 60,
                }
            ],
            "paper_trades": [],
        }

        class GraceTrader(FakeTrader):
            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return 0.0

        gt = GraceTrader()
        gt._last_sell_mode = None
        monitor_stop_losses(grace_state, gt)  # type: ignore[arg-type]
        g = grace_state["trades"][0]
        if g.get("status") == "LOST" and g.get("exit_reason") == "resolved-wallet-flat":
            errors.append("grace: false wallet-flat during grace")
        elif g.get("status") != "STOPPED" or gt._last_sell_mode != "stop":
            errors.append(f"grace stop: status={g.get('status')} mode={gt._last_sell_mode}")
        else:
            log("  Post-buy grace still cash-out (wallet 0): OK")

        # True-fill entry guard: a FOK buy that sweeps cheap liquidity (35¢ avg) must be
        # REJECTED on the ACTUAL fill, not the quoted ask, then emergency-sold.
        class EntryFillTrader(FakeTrader):
            def __init__(self) -> None:
                super().__init__()
                self._emergency_sold = False

            def collateral_balance_usdc(self, *, force: bool = False) -> float:
                return 100.0

            def refresh_collateral_allowance(self) -> None:
                pass

            def buy_market(self, token_id, usdc_amount, *, min_ask=None, validated_ask=None):
                return "oid-cheap", 0.73  # quoted ask in band

            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return TRADE_SIZE_USDC / 0.35  # actual avg fill = 35¢ (out of band)

            def sell_market(
                self,
                token_id,
                shares,
                *,
                urgent=False,
                min_price=None,
                stop_target=None,
                allow_sub_floor=False,
                mode="mandatory",
            ):
                self._emergency_sold = True
                return "emergency-sell"

        ef_state = normalize_state(None)
        ef_trader = EntryFillTrader()
        res = execute_live_trade(
            ef_trader,  # type: ignore[arg-type]
            {"slug": "s", "markets": [{"clobTokenIds": '["tok_up","tok_down"]'}]},
            "UP",
            ef_state,
            {"candle_open_ms": 1, "pred_dir": 1, "pred_proba": 0.96},
        )
        if res is not None or not ef_trader._emergency_sold:
            errors.append(
                f"true-fill 35¢ entry must reject+emergency-sell (res={res}, sold={ef_trader._emergency_sold})"
            )
        elif ef_state.get("trades"):
            errors.append("true-fill 35¢ entry must not be recorded as OPEN")
        else:
            log("  Reject true 35¢ fill (quoted 73¢) + emergency sell: OK")

        # Realized-exit: flat wallet after a SELL must book real proceeds, not -stake.
        class _SoldClob:
            def get_trades(self, params=None, only_first_page=False, next_cursor=None):
                return [
                    {"side": "SELL", "price": "0.57", "size": "2.85", "asset_id": "t3"},
                    {"side": "BUY", "price": "0.35", "size": "2.86", "asset_id": "t3"},
                ]

        class SoldFlatTrader(FakeTrader):
            def __init__(self) -> None:
                super().__init__()
                self._clob = _SoldClob()

            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return 0.0

        sold_state = {
            "trades": [
                {
                    "status": "OPEN",
                    "side": "UP",
                    "token_id": "t3",
                    "price": 0.70,
                    "shares": 2.86,
                    "size_usdc": 1.0,
                    "candle_open_ms": 1,
                    "opened_at": time.time() - 400,
                    "balance_grace_until": time.time() - 300,
                    "wallet_flat_misses": WALLET_FLAT_CONFIRM_POLLS,
                }
            ],
            "paper_trades": [],
        }
        _shield_set_predictor_status(120, candle_ms=1)
        monitor_stop_losses(sold_state, SoldFlatTrader())  # type: ignore[arg-type]
        st3 = sold_state["trades"][0]
        avg = realized_sell_avg(SoldFlatTrader(), "t3")  # type: ignore[arg-type]
        if avg is None or abs(avg[0] - 0.57) > 1e-6 or abs(avg[1] - 2.85) > 1e-6:
            errors.append(f"realized_sell_avg wrong: {avg}")
        elif st3.get("exit_reason") != "sold-wallet-flat":
            errors.append(
                f"flat wallet w/ SELL fill must book sold-wallet-flat, got {st3.get('exit_reason')} pnl={st3.get('pnl_usdc')}"
            )
        elif float(st3.get("pnl_usdc", -99)) <= 0:
            errors.append(f"sold @57¢ vs $1 stake must be profit, got {st3.get('pnl_usdc')}")
        else:
            log(
                f"  Flat wallet books real SELL fill 57¢ pnl=${st3.get('pnl_usdc'):+.2f} (not -stake): OK"
            )

        # Retrade must arm when wallet is flat after SELL fill, even inside grace_until+120
        # (old code fell through to stop monitor and stalled re-entry until ~sec 280).
        live_cid = int(time.time() * 1000) - 150_000
        opened_grace = time.time() - 100

        class _SoldClobRe:
            def get_trades(self, params=None, only_first_page=False, next_cursor=None):
                return [
                    {
                        "side": "SELL",
                        "price": "0.52",
                        "size": "1.51",
                        "asset_id": "t_re",
                    }
                ]

        class SoldFlatReTrader(SoldFlatTrader):
            def __init__(self) -> None:
                super().__init__()
                self._clob = _SoldClobRe()

        grace_state = {
            "trades": [
                {
                    "status": "OPEN",
                    "side": "DOWN",
                    "token_id": "t_re",
                    "price": 0.66,
                    "shares": 1.51,
                    "size_usdc": 1.0,
                    "candle_open_ms": live_cid,
                    "pred_dir": 0,
                    "opened_at": opened_grace,
                    "balance_grace_until": opened_grace + POST_BUY_BALANCE_GRACE_SEC,
                    "wallet_flat_misses": WALLET_FLAT_CONFIRM_POLLS,
                }
            ],
            "candle_trade_counts": {str(live_cid): 1},
            "traded_candles": [live_cid],
            "reentry_ready": {},
        }
        _shield_set_predictor_status(150, candle_ms=live_cid)
        monitor_stop_losses(grace_state, SoldFlatReTrader())  # type: ignore[arg-type]
        gt = grace_state["trades"][0]
        re_arm = get_reentry_ready(grace_state, live_cid)
        if gt.get("status") != "STOPPED" or gt.get("exit_reason") != "sold-wallet-flat":
            errors.append(
                f"grace+SELL fill must close sold-wallet-flat for retrade, got "
                f"{gt.get('status')}/{gt.get('exit_reason')}"
            )
        elif re_arm is None:
            errors.append("sold-wallet-flat inside grace must arm reentry_ready")
        else:
            log("  Sold-wallet-flat inside grace arms retrade (no 3min stall): OK")

        st_arm = normalize_state(None)
        st_arm["candle_trade_counts"] = {str(99): 1}
        st_arm["traded_candles"] = [99]
        set_reentry_ready(st_arm, 99, 1)
        armed_t: dict[int, dict] = {}
        ok = arm_retrade_hunt(
            st_arm,
            armed_t,
            99,
            {"pred_dir": 0, "confidence": 0.42, "candle_open_ms": 99},
            hunt_until=297,
            entries=1,
        )
        if not ok or 99 not in armed_t or not armed_t[99].get("is_reentry"):
            errors.append("arm_retrade_hunt must arm without live 90% conf")
        else:
            log("  Retrade hunt arms on locked direction (no live 90% re-check): OK")

        class RetradeTickTrader(FakeTrader):
            def __init__(self) -> None:
                super().__init__()
                self._creds_dict = {}
                self._wallet_dict = {}
                self.signature_type = 0

            def collateral_balance_usdc(self, *, force: bool = False) -> float:
                return 5.0

        class RetradeTickPM:
            def get_market_for_candle(self, candle_id: int) -> dict:
                return {"slug": "btc-updown-5m-test", "condition_id": "c1"}

            def get_token_ids(self, market: dict) -> tuple[str | None, str | None]:
                return "up_t", "down_t"

            def get_rest_best_quotes(
                self, token_id: str, *, timeout: float | None = None
            ) -> tuple[float | None, float | None]:
                return 0.66, 0.68

            def get_validated_entry_ask(
                self, token_id: str, *, floor_ask: float, cap_ask: float
            ) -> float | None:
                return 0.68

            @staticmethod
            def fmt_cents(price: float | None) -> str:
                return PolymarketPublic.fmt_cents(price)

        rt_state = normalize_state(None)
        rt_state["candle_trade_counts"] = {str(99): 1}
        rt_state["traded_candles"] = [99]
        set_reentry_ready(
            rt_state,
            99,
            1,
            trade={"confidence": 0.91, "pred_proba": 0.91},
        )
        rt_tr = RetradeTickTrader()
        rt_pm = RetradeTickPM()
        buy_calls: list[str] = []

        def _fake_exec(*_a, **_k) -> str:
            buy_calls.append("ok")
            return "ord-retrade-tick"

        old_exec = execute_live_trade
        try:
            globals()["execute_live_trade"] = _fake_exec
            bought = try_live_buy_tick(
                rt_state,
                rt_tr,  # type: ignore[arg-type]
                rt_pm,  # type: ignore[arg-type]
                candle_id=99,
                hunt_sec=200,
            )
        finally:
            globals()["execute_live_trade"] = old_exec
        if not bought or len(buy_calls) != 1:
            errors.append("try_live_buy_tick must buy at validated 68¢ (retrade)")
        elif get_reentry_ready(rt_state, 99) is not None:
            errors.append("try_live_buy_tick must pop reentry_ready after buy")
        else:
            log("  try_live_buy_tick retrade (validated REST, 10ms path): OK")

        ent_state = normalize_state(None)
        persist_entry_hunt(
            ent_state,
            100,
            {"pred_dir": 1, "confidence": 0.95, "pred_proba": 0.95, "candle_open_ms": 100},
        )
        buy_calls.clear()
        try:
            globals()["execute_live_trade"] = _fake_exec
            bought_entry = try_live_buy_tick(
                ent_state,
                rt_tr,  # type: ignore[arg-type]
                rt_pm,  # type: ignore[arg-type]
                candle_id=100,
                hunt_sec=100,
            )
        finally:
            globals()["execute_live_trade"] = old_exec
        if not bought_entry or len(buy_calls) != 1:
            errors.append("try_live_buy_tick must buy first entry from disk entry_hunt")
        elif get_entry_hunt(ent_state, 100) is not None:
            errors.append("try_live_buy_tick must pop entry_hunt after first entry buy")
        else:
            log("  try_live_buy_tick first entry (disk entry_hunt): OK")

        class DoubleBuyTrader(FakeTrader):
            def __init__(self) -> None:
                super().__init__()
                self._creds_dict = {}
                self._wallet_dict = {}
                self.signature_type = 0

            def collateral_balance_usdc(self, *, force: bool = False) -> float:
                return 5.0

        dup_calls: list[str] = []

        def _dup_exec(_tr, _mk, _side, st, pred, **_) -> str | None:
            if _claim_live_buy_slot(int(pred["candle_open_ms"])) is None:
                return None
            try:
                dup_calls.append("buy")
                st.setdefault("trades", []).append(
                    {
                        "status": "OPEN",
                        "candle_open_ms": pred["candle_open_ms"],
                        "side": _side,
                        "shares": 1.4,
                        "size_usdc": 1.0,
                        "price": 0.70,
                    }
                )
                save_state(st)
                return "ord-dup"
            finally:
                _release_live_buy_slot()

        dup_state = normalize_state(None)
        persist_entry_hunt(
            dup_state,
            50,
            {"pred_dir": 0, "confidence": 0.95, "pred_proba": 0.05, "candle_open_ms": 50},
        )
        save_state(dup_state)
        dup_tr = DoubleBuyTrader()
        dup_pm = RetradeTickPM()
        old_exec = execute_live_trade
        try:
            globals()["execute_live_trade"] = _dup_exec
            ok1 = try_live_buy_tick(
                dup_state,
                dup_tr,  # type: ignore[arg-type]
                dup_pm,  # type: ignore[arg-type]
                candle_id=50,
                hunt_sec=100,
            )
            dup_state = normalize_state(load_state())
            ok2 = try_live_buy_tick(
                dup_state,
                dup_tr,  # type: ignore[arg-type]
                dup_pm,  # type: ignore[arg-type]
                candle_id=50,
                hunt_sec=100,
            )
        finally:
            globals()["execute_live_trade"] = old_exec
        if len(dup_calls) != 1 or not ok1 or ok2:
            errors.append(
                f"double-buy race must allow only 1 buy, calls={len(dup_calls)} ok1={ok1} ok2={ok2}"
            )
        else:
            log("  Single buy per candle (main+stop thread mutex): OK")

        cross_st = normalize_state(
            {
                "trades": [
                    {
                        "status": "OPEN",
                        "candle_open_ms": 1,
                        "side": "UP",
                        "price": 0.70,
                    }
                ],
            }
        )
        cross_blocked, cross_why = blocks_live_entry(cross_st, 2)
        if cross_blocked:
            errors.append(
                f"OPEN on candle 1 must not block hunt on candle 2 (got: {cross_why})"
            )
        else:
            log("  Cross-candle hunt while older OPEN exits: OK")
        cross_st2 = normalize_state(
            {
                "trades": [
                    {"status": "OPEN", "candle_open_ms": 1, "side": "UP"},
                    {"status": "OPEN", "candle_open_ms": 3, "side": "DOWN"},
                ],
            }
        )
        cap_blocked, _ = blocks_live_entry(cross_st2, 4)
        if not cap_blocked:
            errors.append(
                f"must block at MAX_CONCURRENT_OPEN_LEGS={MAX_CONCURRENT_OPEN_LEGS}"
            )
        else:
            log("  Concurrent OPEN cap respected: OK")

        # Rule A must run before book-closed settle (sec 298: mandatory path, not early LOST).
        rule_candle_ms = 1
        rule_st = normalize_state(
            {
                "trades": [
                    {
                        "status": "OPEN",
                        "side": "DOWN",
                        "token_id": "t_rule_a",
                        "candle_open_ms": rule_candle_ms,
                        "price": 0.70,
                        "shares": 1.4,
                        "size_usdc": 1.0,
                        "pred_dir": 0,
                    }
                ],
            }
        )
        ra_calls: list[str] = []

        class _RuleAPM(PolymarketPublic):
            def clob_book_closed(self, token_id: str, *, timeout: float | None = None) -> bool:
                return True

            def get_market_for_candle(self, candle_open_ms: int):
                return None

        class _RuleATrader(FakeTrader):
            def sell_market(
                self,
                token_id: str,
                shares: float,
                *,
                urgent: bool = False,
                min_price: float | None = None,
                stop_target: float | None = None,
                allow_sub_floor: bool = False,
                mode: str = "stop",
            ) -> str | None:
                ra_calls.append(mode)
                return "BOOK_CLOSED"

        _shield_set_predictor_status(
            PAPER_FORCE_EXIT_SEC + 1,
            candle_ms=rule_candle_ms,
        )
        monitor_stop_losses(
            rule_st,
            _RuleATrader(),  # type: ignore[arg-type]
            _RuleAPM(),
        )
        if not ra_calls or ra_calls[0] != "mandatory":
            errors.append(
                f"Rule A window must attempt mandatory sell before book-closed settle, "
                f"got calls={ra_calls}"
            )
        else:
            log("  Rule A before book-closed settle: OK")

        if hunt_sec_into(live_cid, 298) <= REENTRY_HUNT_UNTIL_SEC:
            log("  hunt_sec_into wall-clock for re-entry window: OK")
        elif hunt_sec_into(1, 120) != 120:
            errors.append("hunt_sec_into test candle should use predictor sec")

        # Rule A: healthy leg HELD mid-candle, mandatory market cash-out in last 3s.
        # Hard 55¢ stop always sells (REST hold skip disabled at hard floor).
        class HoldTrader(FakeTrader):
            def __init__(self) -> None:
                super().__init__()
                self._creds_dict = {}
                self._wallet_dict = {}
                self.signature_type = 0

            def get_stop_quotes(self, token_id: str) -> tuple[float | None, float | None]:
                return 0.92, 0.93  # winning side near candle end (healthy, well above 58¢)

            def get_rest_best_quotes(
                self, token_id: str, *, timeout: float | None = None
            ) -> tuple[float | None, float | None]:
                return self.get_stop_quotes(token_id)

            def sell_market(
                self,
                token_id: str,
                shares: float,
                *,
                urgent: bool = False,
                min_price: float | None = None,
                stop_target: float | None = None,
                allow_sub_floor: bool = False,
                mode: str = "stop",
            ) -> str | None:
                self._last_sell_mode = mode
                return "paper-sell-mandatory"

            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return 1.33

            def collateral_balance_usdc(self, *, force: bool = False) -> float:
                return 100.0

        def _hold_state() -> dict:
            return {
                "trades": [
                    {
                        "status": "OPEN",
                        "side": "UP",
                        "token_id": "t4",
                        "price": 0.75,
                        "shares": 1.33,
                        "size_usdc": 1.0,
                        "candle_open_ms": 1,
                        "pred_dir": 1,
                        "opened_at": time.time(),
                        "balance_grace_until": time.time() - 5,
                    }
                ],
                "paper_trades": [],
            }

        # Mid-candle (before the last 3s): a healthy winner is HELD (not sold early).
        _RESOLVED_DIR_CACHE.pop(1, None)
        _shield_set_predictor_status(200, candle_ms=1)  # same candle, not yet last-3s
        mid_hold = _hold_state()
        monitor_stop_losses(mid_hold, HoldTrader())  # type: ignore[arg-type]
        if mid_hold["trades"][0].get("status") != "OPEN":
            errors.append(
                f"healthy winner mid-candle must HOLD, got {mid_hold['trades'][0].get('status')}"
            )
        else:
            log("  Healthy winner mid-candle → HELD (not sold early): OK")

        # Last 3s: mandatory market cash-out at whatever bid (Rule A).
        _shield_set_predictor_status(298, candle_ms=1)  # same candle, last-3s window
        last3 = _hold_state()
        monitor_stop_losses(last3, HoldTrader())  # type: ignore[arg-type]
        if last3["trades"][0].get("status") not in ("STOPPED", "WON", "EXPIRED"):
            errors.append(
                f"winner in last 3s must mandatory cash out, got "
                f"{last3['trades'][0].get('status')}/{last3['trades'][0].get('exit_reason')}"
            )
        else:
            log("  Winner mandatory cash-out in last 3s (Rule A): OK")

        # Stale cached wallet 0 must not skip mandatory cash-out when recorded shares exist.
        class CachedZeroTrader(FakeTrader):
            def get_stop_quotes(self, token_id: str) -> tuple[float | None, float | None]:
                return 0.70, 0.71

            def get_rest_best_quotes(
                self, token_id: str, *, timeout: float | None = None
            ) -> tuple[float | None, float | None]:
                return self.get_stop_quotes(token_id)

            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return 1.35 if force else 0.0

            def sell_market(
                self,
                token_id: str,
                shares: float,
                *,
                urgent: bool = False,
                min_price: float | None = None,
                stop_target: float | None = None,
                allow_sub_floor: bool = False,
                mode: str = "stop",
            ) -> str | None:
                self._last_sell_mode = mode
                return "paper-sell-mandatory"

        _shield_set_predictor_status(298, candle_ms=1)
        cz_state = {
            "trades": [
                {
                    "status": "OPEN",
                    "side": "DOWN",
                    "token_id": "t5",
                    "price": 0.71,
                    "shares": 1.35,
                    "size_usdc": 1.0,
                    "candle_open_ms": 1,
                    "pred_dir": 0,
                    "opened_at": time.time() - 200,
                    "balance_grace_until": time.time() - 100,
                }
            ],
            "paper_trades": [],
        }
        cz_tr = CachedZeroTrader()
        monitor_stop_losses(cz_state, cz_tr)  # type: ignore[arg-type]
        if cz_state["trades"][0].get("status") == "OPEN":
            errors.append("cached wallet 0 must still mandatory cash-out recorded shares")
        elif getattr(cz_tr, "_last_sell_mode", "") != "mandatory":
            errors.append(
                f"cached wallet 0 mandatory sell mode={getattr(cz_tr, '_last_sell_mode', None)}"
            )
        else:
            log("  Stale cached wallet 0 → mandatory cash-out on recorded shares: OK")

        adopted_state = {
            "trades": [
                {
                    "status": "OPEN",
                    "side": "DOWN",
                    "token_id": "t-adopt",
                    "price": 0.68,
                    "shares": 1.47,
                    "size_usdc": 1.0,
                    "candle_open_ms": 1,
                    "pred_dir": 0,
                    "opened_at": time.time() - 200,
                    "balance_grace_until": time.time() - 100,
                    "adopted_from_wallet": True,
                }
            ],
            "paper_trades": [],
        }
        ad_tr = CachedZeroTrader()
        monitor_stop_losses(adopted_state, ad_tr)  # type: ignore[arg-type]
        if adopted_state["trades"][0].get("status") == "OPEN":
            errors.append("wallet-adopted leg must RULE-A cash out (23:45 EXPIRED class bug)")
        elif not adopted_state["trades"][0].get("last_sell_attempt_at"):
            errors.append("wallet-adopted RULE-A must set last_sell_attempt_at")
        else:
            log("  Wallet-adopted leg RULE-A cash-out (stale balance 0): OK")

        # Last 3s: losing edge must mandatory cash-out.
        class LoserTrader(HoldTrader):
            def get_stop_quotes(self, token_id: str) -> tuple[float | None, float | None]:
                return 0.42, 0.44

            def get_rest_best_quotes(
                self, token_id: str, *, timeout: float | None = None
            ) -> tuple[float | None, float | None]:
                return self.get_stop_quotes(token_id)

        _shield_set_predictor_status(298, candle_ms=1)
        last3_loser = _hold_state()
        last3_loser["trades"][0]["side"] = "DOWN"
        last3_loser["trades"][0]["pred_dir"] = 0
        monitor_stop_losses(last3_loser, LoserTrader())  # type: ignore[arg-type]
        if last3_loser["trades"][0].get("status") not in ("STOPPED", "LOST", "EXPIRED"):
            errors.append(
                f"loser in last 3s must mandatory cash out, got "
                f"{last3_loser['trades'][0].get('status')}"
            )
        else:
            log("  Loser mandatory cash-out in last 3s: OK")

        # Fallback: live window missed (candle already closed) + outcome posted → settle WON.
        _RESOLVED_DIR_CACHE[1] = 1  # UP won
        _shield_set_predictor_status(298, candle_ms=999)  # past candle (cid=1 != 999)
        past = _hold_state()
        monitor_stop_losses(past, HoldTrader())  # type: ignore[arg-type]
        if past["trades"][0].get("status") != "WON":
            errors.append(
                f"past-candle winner with posted outcome must settle WON, got "
                f"{past['trades'][0].get('status')}"
            )
        else:
            log("  Past-candle winner (outcome posted) settles WON via redeem: OK")
        _RESOLVED_DIR_CACHE.pop(1, None)

        win_leg = {"side": "UP", "pred_dir": 1, "shares": 1.33, "size_usdc": 1.0, "candle_open_ms": 1}
        settle_resolved_leg({"trades": [], "wins": 0, "losses": 0, "total_pnl": 0.0}, win_leg, HoldTrader(), actual_dir=1)  # type: ignore[arg-type]
        if win_leg.get("status") != "WON" or float(win_leg.get("pnl_usdc", -9)) <= 0:
            errors.append(f"resolved win must book WON profit, got {win_leg.get('status')} pnl={win_leg.get('pnl_usdc')}")
        else:
            log(f"  Resolved correct call pays $1/share: WON pnl=${win_leg['pnl_usdc']:+.2f}: OK")

        loss_leg = {"side": "UP", "pred_dir": 1, "shares": 1.33, "size_usdc": 1.0, "candle_open_ms": 1}
        settle_resolved_leg({"trades": [], "wins": 0, "losses": 0, "total_pnl": 0.0}, loss_leg, HoldTrader(), actual_dir=0)  # type: ignore[arg-type]
        if loss_leg.get("status") != "LOST" or abs(float(loss_leg.get("pnl_usdc", 0)) + 1.0) > 1e-6:
            errors.append(f"resolved loss must book -stake, got {loss_leg.get('status')} pnl={loss_leg.get('pnl_usdc')}")
        else:
            log(f"  Resolved wrong call books -stake: LOST pnl=${loss_leg['pnl_usdc']:+.2f}: OK")

        # ANTI-WHIPSAW: a one-tick wick into the 55¢–58¢ anticipate zone that recovers must
        # NOT stop out a winner; a sustained drop (or a touch of the real 55¢) still sells.
        class WickTrader(FakeTrader):
            def __init__(self, bid: float) -> None:
                super().__init__()
                self._bid = bid

            def get_stop_quotes(self, token_id: str) -> tuple[float | None, float | None]:
                return self._bid, round(self._bid + 0.02, 2)

            def get_display_mid(self, token_id: str) -> float | None:
                return round(self._bid + 0.01, 2)

            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return 1.41

        def _wick_state() -> dict:
            return {
                "trades": [
                    {
                        "status": "OPEN",
                        "side": "UP",
                        "token_id": "tw",
                        "price": 0.71,
                        "shares": 1.41,
                        "size_usdc": 1.0,
                        "candle_open_ms": 1,
                        "pred_dir": 1,
                        "opened_at": time.time(),
                        "balance_grace_until": time.time() - 5,
                    }
                ],
                "paper_trades": [],
            }

        _shield_set_predictor_status(120, candle_ms=1)  # mid-candle, same candle
        _STOP_CONFIRM_AT.clear()
        ws = _wick_state()
        monitor_stop_losses(ws, WickTrader(0.57))  # first touch of 57¢ → arm, don't sell
        monitor_stop_losses(ws, WickTrader(0.70))  # recovered → must stay held
        if ws["trades"][0].get("status") != "OPEN":
            errors.append(
                f"wick to 57¢ + recovery must HOLD, got {ws['trades'][0].get('status')}"
            )
        else:
            log("  Wick to 57¢ that recovers does NOT stop out winner: OK")

        _STOP_CONFIRM_AT.clear()
        ws2 = _wick_state()
        monitor_stop_losses(ws2, WickTrader(0.57))  # arm
        time.sleep(STOP_LOSS_CONFIRM_SEC + 0.1)
        monitor_stop_losses(ws2, WickTrader(0.57))  # persisted past confirm → sell
        if ws2["trades"][0].get("status") != "STOPPED":
            errors.append(
                f"sustained 57¢ past confirm must STOP, got {ws2['trades'][0].get('status')}"
            )
        else:
            log("  Sustained 57¢ past confirm window cashes out: OK")

        _STOP_CONFIRM_AT.clear()
        ws3 = _wick_state()
        monitor_stop_losses(ws3, WickTrader(0.54))  # touches real 55¢ stop → immediate
        if ws3["trades"][0].get("status") != "STOPPED":
            errors.append(
                f"touch of 54¢ hard stop must sell immediately, got {ws3['trades'][0].get('status')}"
            )
        else:
            log("  Hard 55¢ touch sells immediately (no debounce delay): OK")

        class HardStopRestTrader(FakeTrader):
            def get_stop_quotes(self, token_id: str) -> tuple[float | None, float | None]:
                return 0.54, 0.56

            def get_rest_best_quotes(
                self, token_id: str, *, timeout: float | None = None
            ) -> tuple[float | None, float | None]:
                return 0.62, 0.64

            def token_balance_shares(self, token_id: str, force: bool = False) -> float:
                return 1.41

        _STOP_CONFIRM_AT.clear()
        hs = _wick_state()
        monitor_stop_losses(hs, HardStopRestTrader())  # type: ignore[arg-type]
        if hs["trades"][0].get("status") != "STOPPED":
            errors.append(
                f"hard 55¢ stop must not REST-hold skip, got {hs['trades'][0].get('status')}"
            )
        else:
            log("  Hard 55¢ stop sells even when REST recovery read is higher: OK")

        # TRUTH GATE: edge dips to the stop zone, but BTC is on our side → must HOLD
        # (noise), not cash out. When BTC flips against us → cash out at the stop.
        _CANDLE_OPEN_PX[1] = 63000.0
        _STOP_CONFIRM_AT.clear()
        # UP bet, edge dipped to 57¢, but BTC 63100 > open 63000 → winning → hold
        _shield_set_predictor_status(120, candle_ms=1, latest_price=63100.0)
        tg = _wick_state()
        monitor_stop_losses(tg, WickTrader(0.57))
        if tg["trades"][0].get("status") != "OPEN":
            errors.append(
                f"BTC winning + edge dip must HOLD, got {tg['trades'][0].get('status')}"
            )
        else:
            log("  Edge dip to 57¢ while BTC winning → HELD (not cut): OK")

        # Same edge, but BTC 62900 < open 63000 → UP bet losing → cash out
        _STOP_CONFIRM_AT.clear()
        _shield_set_predictor_status(120, candle_ms=1, latest_price=62900.0)
        tl = _wick_state()
        monitor_stop_losses(tl, WickTrader(0.55))  # at hard stop, losing → sell now
        if tl["trades"][0].get("status") != "STOPPED":
            errors.append(
                f"BTC losing + edge at stop must cash out, got {tl['trades'][0].get('status')}"
            )
        else:
            log("  Edge at 55¢ while BTC losing → cashed out: OK")

        # LOSS CAP: edge still high (65¢, no stop trigger) but BTC has turned against us
        # late in the candle → must cash out at market to cap the loss (never ride to $0).
        _CANDLE_OPEN_PX[1] = 63000.0
        _STOP_CONFIRM_AT.clear()
        _shield_set_predictor_status(
            int(STOP_LOSS_LOSER_EXIT_SEC) + 10, candle_ms=1, latest_price=62900.0
        )
        lc = _wick_state()
        monitor_stop_losses(lc, WickTrader(0.65))  # edge 65¢ (no trigger) but BTC losing late
        if lc["trades"][0].get("status") != "STOPPED":
            errors.append(
                f"BTC losing late must cash out even at 65¢ edge, got {lc['trades'][0].get('status')}"
            )
        else:
            log("  BTC losing late (edge 65¢) → cashed out to cap loss: OK")

        # COUNTER-CASE: same late timing, but BTC still winning → must HOLD (ride to profit).
        _STOP_CONFIRM_AT.clear()
        _shield_set_predictor_status(
            int(STOP_LOSS_LOSER_EXIT_SEC) + 10, candle_ms=1, latest_price=63100.0
        )
        lw = _wick_state()
        monitor_stop_losses(lw, WickTrader(0.65))
        if lw["trades"][0].get("status") != "OPEN":
            errors.append(
                f"BTC winning late must HOLD, got {lw['trades'][0].get('status')}"
            )
        else:
            log("  BTC winning late → still HELD to resolution: OK")

        _shield_set_predictor_status(120, candle_ms=1)  # reset (no latest_price)
        _CANDLE_OPEN_PX.pop(1, None)

        # RE-ENTRY CYCLE: each cash-out re-arms the next buy (ask back in 65¢-75¢), up to
        # MAX_TRADES_PER_CANDLE entries/candle, then stops arming.
        cyc = {"trades": [], "candle_trade_counts": {}, "reentry_ready": {}, "traded_candles": []}
        cid_c = 5
        armed_nums: list[int | None] = []
        for _ in range(MAX_TRADES_PER_CANDLE + 1):
            bump_trade_count(cyc, cid_c)        # a buy fills (initial / re-entry)
            pop_reentry_ready(cyc, cid_c)       # buy consumes the armed marker
            set_reentry_ready(cyc, cid_c, 1)    # cash-out re-arms the next buy
            r = get_reentry_ready(cyc, cid_c)
            armed_nums.append(int(r["next_entry_num"]) if r else None)
        expected = [n for n in range(2, MAX_TRADES_PER_CANDLE + 1)] + [None] * 2
        if armed_nums != expected:
            errors.append(f"re-entry cycle arming wrong: got {armed_nums} want {expected}")
        else:
            log(
                f"  Re-entry cycle: cash-out→re-arm→rebuy up to {MAX_TRADES_PER_CANDLE} "
                f"entries/candle then stops: OK"
            )

        paper_state = {
            "pending_positions": [
                {
                    "status": "OPEN",
                    "side": "UP",
                    "token_id": "t1",
                    "entry_price": 0.57,
                    "size_usdc": 2.0,
                    "candle_open_ms": 1,
                }
            ],
            "paper_trades": [],
            "total_pnl": 0.0,
        }
        _shield_set_predictor_status(120, candle_ms=1)
        monitor_paper_stop_losses(paper_state, FakePM(0.54, 0.53))
        if not paper_state["paper_trades"]:
            errors.append("paper stop did not settle")
        else:
            pt = paper_state["paper_trades"][0]
            if float(pt.get("exit_price") or 0) < STOP_LOSS_MIN_SELL_PRICE:
                errors.append(
                    f"paper exit {pt.get('exit_price')} < floor {STOP_LOSS_MIN_SELL_PRICE}"
                )
            else:
                log(
                    f"  Paper stop-loss exit {PolymarketPublic.fmt_cents(pt.get('exit_price'))}: OK"
                )

        tmp_state = normalize_state(None)
        try:
            save_state(tmp_state)
            loaded = load_state()
            if loaded.get("schema_version") != tmp_state.get("schema_version"):
                errors.append("atomic save/load schema mismatch")
            else:
                log("  Atomic state save/load: OK")
        except Exception as e:
            errors.append(f"state save: {e}")

        pm_live = PolymarketPublic()
        status = get_predictor_status()
        if status:
            cid = int(status.get("current_candle_open_ms", 0))
            market = pm_live.get_market_for_candle(cid)
            if market:
                up, down = pm_live.get_token_ids(market)
                for label, tid in [("UP", up), ("DOWN", down)]:
                    if tid:
                        e, b, a = pm_live.get_position_edge_price(tid)
                        log(
                            f"  Live book {label}: edge={PolymarketPublic.fmt_cents(e)} "
                            f"bid={PolymarketPublic.fmt_cents(b)} ask={PolymarketPublic.fmt_cents(a)}"
                        )

        hunt_ok = (
            classify_hunt_no_fill_reason(0.15) == "ask_below_floor"
            and classify_hunt_no_fill_reason(0.88) == "ask_above_max"
            and classify_hunt_no_fill_reason(0.75) == "in_band_no_fill"
        )
        if not hunt_ok:
            errors.append("hunt no-fill reason classifier failed")
        else:
            log("  Hunt no-fill reason classifier: OK")
    finally:
        pass

    if errors:
        for e in errors:
            log_error(f"SELF-TEST FAIL: {e}")
        raise SystemExit(1)

    log("ALL SHIELD SELF-TESTS PASSED")
    log("=" * 60)


def run_connection_test() -> None:
    log("Testing connections…")
    status = get_predictor_status()
    if status:
        log(f"  Predictor OK model={status.get('model_version')} ws={status.get('ws_healthy')}")
        log(f"  candle_ms={status.get('current_candle_open_ms')} sec={status.get('seconds_into_candle')}")
    else:
        log("  Predictor FAILED")

    pm = PolymarketPublic()
    cid = int(status.get("current_candle_open_ms", 0)) if status else 0
    if cid:
        market = pm.get_market_for_candle(cid)
        if market:
            up, down = pm.get_market_prices(market)
            log(f"  Polymarket OK slug={candle_slug(cid)} UP=${up:.3f} DOWN=${down:.3f}")
        else:
            log("  Polymarket: no market for current candle")
    log("Done.")


def run_live_connection_test() -> None:
    """Public APIs + CLOB wallet (no orders)."""
    log("=" * 60)
    log("LIVE CONNECTIVITY TEST (no orders)")
    run_connection_test()
    try:
        trader = PolymarketTrader()
    except Exception as e:
        log_error(f"  Wallet/CLOB init FAILED: {e}")
        raise SystemExit(1) from e
    bal = trader.collateral_balance_usdc()
    log(f"  Wallet {trader.wallet_address[:10]}…{trader.wallet_address[-6:]}")
    log(f"  signature_type={trader.signature_type}")
    log(f"  CLOB collateral=${bal:.2f} (trade size ${TRADE_SIZE_USDC:.2f})")
    if bal < TRADE_SIZE_USDC:
        log_error(
            f"  Deposit more USDC on Polymarket before live — need ≥ ${TRADE_SIZE_USDC:.2f}"
        )
    else:
        log("  Wallet balance OK for configured trade size")
    log("=" * 60)


def _reexec_if_volume_override() -> None:
    """Fly hot-patch: /app/data/btc_ai_autotrader.py survives machine restarts."""
    import os
    import sys
    from pathlib import Path

    vol = Path("/app/data/btc_ai_autotrader.py")
    if not vol.is_file():
        return
    here = Path(__file__).resolve()
    if here == vol.resolve():
        return
    try:
        if vol.read_bytes() == here.read_bytes():
            return
    except OSError:
        return
    import shutil

    shutil.copy2(vol, here)
    os.execv(sys.executable, [sys.executable, "-u", str(here), *sys.argv[1:]])


def main() -> None:
    global STATE_FILE
    _reexec_if_volume_override()
    parser = argparse.ArgumentParser(description="BTC AI Polymarket auto-trader")
    parser.add_argument("--paper", action="store_true", help="Paper trade (default)")
    parser.add_argument("--live", action="store_true", help="Real CLOB orders")
    parser.add_argument("--test", action="store_true", help="Test APIs and exit")
    parser.add_argument(
        "--test-live",
        action="store_true",
        help="Test predictor + Gamma/CLOB + wallet (no orders)",
    )
    parser.add_argument(
        "--test-shields",
        action="store_true",
        help="Run stop-loss / shield self-test and exit",
    )
    parser.add_argument(
        "--paper-scalp",
        action="store_true",
        help="Paper scalp-loop ($100 bankroll, multi buy/sell per candle)",
    )
    args = parser.parse_args()

    if args.test_shields:
        global STATE_FILE
        os.environ["TRADER_STATE_FILE"] = os.environ.get(
            "TRADER_STATE_FILE", "/tmp/btc_trader_shield_test_state.json"
        )
        STATE_FILE = Path(os.environ["TRADER_STATE_FILE"])
        save_state(normalize_state(None))
        run_shield_self_test()
        return

    if args.test_live:
        run_live_connection_test()
        return

    if args.test:
        run_connection_test()
        return

    if args.paper_scalp:
        from scalp_loop_strategy import run_scalp_paper_bot

        run_scalp_paper_bot()
        return

    paper = not args.live
    if args.paper:
        paper = True
    run_bot(paper=paper, live=args.live)


if __name__ == "__main__":
    main()
