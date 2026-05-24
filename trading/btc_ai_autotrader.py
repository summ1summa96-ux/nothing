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
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

# --- configuration (env overrides) ---
PREDICTOR_URL = os.environ.get(
    "PREDICTOR_URL", "https://btc-predictor-dharanidharan.fly.dev"
).rstrip("/")
MIN_CONFIDENCE = float(os.environ.get("MIN_CONFIDENCE", "0.90"))
MAX_EDGE_PRICE = float(os.environ.get("MAX_EDGE_PRICE", "0.76"))
TRADE_SIZE_USDC = float(os.environ.get("TRADE_SIZE_USDC", "1.00"))
STOP_LOSS_PRICE = float(os.environ.get("STOP_LOSS_PRICE", "0.55"))
STOP_LOSS_ENABLED = os.environ.get("STOP_LOSS_ENABLED", "1").strip() not in (
    "0",
    "false",
    "no",
)
STOP_LOSS_POLL = float(os.environ.get("STOP_LOSS_POLL", "0.25"))
# Cash out when Polymarket UI mid OR sellable bid is at/below STOP_LOSS_PRICE (55¢).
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
QUICK_EXEC_RETRY_DELAY = float(os.environ.get("QUICK_EXEC_RETRY_DELAY", "0.15"))
QUICK_EXEC_SLIP_TICKS = (0.02, 0.05, 0.08)
POSITION_WATCH_LOG_SEC = int(os.environ.get("POSITION_WATCH_LOG_SEC", "15"))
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
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "1.0"))
SIGNAL_SEC_MIN = int(os.environ.get("SIGNAL_SEC_MIN", "90"))
SIGNAL_SEC_MAX = int(os.environ.get("SIGNAL_SEC_MAX", "120"))
# After conf ≥ MIN_CONFIDENCE, keep polling CLOB ask until this second (full candle hunt).
PRICE_HUNT_UNTIL_SEC = int(os.environ.get("PRICE_HUNT_UNTIL_SEC", "285"))
ARMED_POLL_INTERVAL = float(os.environ.get("ARMED_POLL_INTERVAL", "2.0"))
CANDLE_LENGTH_SEC = 300

TRADING_DIR = Path(__file__).resolve().parent
import sys

if str(TRADING_DIR) not in sys.path:
    sys.path.insert(0, str(TRADING_DIR))
API_CREDS_PATH = Path(os.environ.get("POLY_API_CREDS_PATH", TRADING_DIR / "polymarket_api.json"))
WALLET_PATH = Path(os.environ.get("POLY_WALLET_PATH", TRADING_DIR / "trading_wallet.json"))
STATE_FILE = Path(os.environ.get("TRADER_STATE_FILE", TRADING_DIR / "ai_trader_state.json"))

GAMMA_API = "https://gamma-api.polymarket.com"
CLOB_API = "https://clob.polymarket.com"

# Set POLY_WALLET_ADDRESS in paper mode to preview redeemable positions
POLY_WALLET_ADDRESS = os.environ.get("POLY_WALLET_ADDRESS", "")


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
}


def normalize_state(state: dict | None) -> dict:
    """Repair partial/corrupt state files so live trades and stop-loss always work."""
    out = dict(DEFAULT_STATE)
    if state:
        for key, val in state.items():
            if key in DEFAULT_STATE:
                out[key] = val
    if not isinstance(out.get("trades"), list):
        out["trades"] = []
    if not isinstance(out.get("traded_candles"), list):
        out["traded_candles"] = []
    for field in ("total_trades", "wins", "losses"):
        if out.get(field) is None:
            out[field] = 0
    if out.get("total_pnl") is None:
        out["total_pnl"] = 0.0
    return out


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            with STATE_FILE.open() as f:
                return normalize_state(json.load(f))
        except (json.JSONDecodeError, OSError) as e:
            log_error(f"State file corrupt, resetting schema: {e}")
    return normalize_state(None)


def save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    clean = normalize_state(state)
    with STATE_FILE.open("w") as f:
        json.dump(clean, f, indent=2, default=str)


def get_predictor_status() -> dict | None:
    try:
        r = requests.get(f"{PREDICTOR_URL}/api/status", timeout=5)
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        log_error(f"Predictor status failed: {e}")
    return None


def get_prediction(candle_open_ms: int) -> dict | None:
    try:
        r = requests.get(
            f"{PREDICTOR_URL}/api/prediction/{candle_open_ms}", timeout=5
        )
        if r.status_code == 200:
            data = r.json()
            return data if data else None
    except Exception as e:
        log_error(f"Prediction fetch failed: {e}")
    return None


def candle_slug(candle_open_ms: int) -> str:
    """Align Polymarket slug with predictor candle bucket (seconds)."""
    return f"btc-updown-5m-{candle_open_ms // 1000}"


class PolymarketPublic:
    """Read-only Gamma + CLOB (no wallet)."""

    def __init__(self) -> None:
        self.session = requests.Session()

    def get_market_for_candle(self, candle_open_ms: int) -> dict | None:
        slug = candle_slug(candle_open_ms)
        try:
            r = self.session.get(
                f"{GAMMA_API}/events", params={"slug": slug}, timeout=8
            )
            if r.status_code == 200:
                events = r.json()
                if events:
                    return events[0]
        except Exception as e:
            log_error(f"Market fetch failed ({slug}): {e}")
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
        try:
            r = self.session.get(
                f"{CLOB_API}/midpoint", params={"token_id": token_id}, timeout=5
            )
            if r.status_code == 200:
                m = r.json().get("mid")
                if m is not None:
                    return float(m)
        except Exception:
            pass
        return None

    def get_position_edge_price(self, token_id: str) -> tuple[float | None, float | None, float | None]:
        """UI edge (midpoint), best bid (cash-out), best ask — for stop-loss vs Polymarket UI."""
        mid = self.get_display_mid(token_id)
        bid = self.get_best_bid(token_id)
        ask = self.get_best_ask(token_id)
        # Polymarket buttons track midpoint; stop triggers on that, not a wide-spread bid alone.
        edge = mid
        if edge is None:
            edge = bid
        elif bid is not None:
            edge = min(edge, bid)
        return edge, bid, ask

    def get_best_bid(self, token_id: str) -> float | None:
        """Highest bid — price you receive when selling (cash out)."""
        try:
            r = self.session.get(
                f"{CLOB_API}/book", params={"token_id": token_id}, timeout=5
            )
            if r.status_code == 200:
                book = r.json()
                bids = book.get("bids") or []
                if bids:
                    return max(float(b["price"]) for b in bids)
        except Exception:
            pass
        return None

    def get_best_ask(self, token_id: str) -> float | None:
        """Price you pay to buy now (lowest ask). Used for the max-edge filter."""
        try:
            r = self.session.get(
                f"{CLOB_API}/book", params={"token_id": token_id}, timeout=5
            )
            if r.status_code == 200:
                book = r.json()
                asks = book.get("asks") or []
                if asks:
                    return min(float(a["price"]) for a in asks)
            return self.get_display_mid(token_id)
        except Exception:
            pass
        return None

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

    def collateral_balance_usdc(self) -> float:
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

        try:
            bal = self._clob.get_balance_allowance(
                BalanceAllowanceParams(
                    asset_type=AssetType.COLLATERAL,
                    signature_type=self.signature_type,
                )
            )
            return int(bal.get("balance", 0)) / 1_000_000
        except Exception:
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

    def buy_market(self, token_id: str, usdc_amount: float) -> tuple[str | None, float | None]:
        """Quick FOK buy: collateral refresh, ask slip retries (same path as cash-out sell)."""
        from py_clob_client_v2.clob_types import MarketOrderArgsV2, OrderType
        from py_clob_client_v2.order_builder.constants import BUY

        bal = self.collateral_balance_usdc()
        if bal < usdc_amount:
            log_error(
                f"Insufficient CLOB collateral: ${bal:.2f} < ${usdc_amount:.2f}"
            )
            return None, None

        self.refresh_collateral_allowance()
        best_ask = self.get_best_ask(token_id)
        if best_ask is None:
            log_error("No asks available")
            return None, None
        if best_ask > MAX_EDGE_PRICE:
            log_error(
                f"Buy {PolymarketPublic.fmt_cents(best_ask)} > max "
                f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)} — skip order"
            )
            return None, None

        for attempt in range(QUICK_EXEC_RETRIES):
            slip = QUICK_EXEC_SLIP_TICKS[min(attempt, len(QUICK_EXEC_SLIP_TICKS) - 1)]
            # FOK limit can include slip for fill; cap at MAX_EDGE — entry gate is best_ask only.
            buy_price = min(MAX_EDGE_PRICE, min(0.99, best_ask + slip))
            try:
                resp = self._clob.create_and_post_market_order(
                    MarketOrderArgsV2(
                        token_id=token_id,
                        amount=float(usdc_amount),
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
                        f"Quick BUY: {order_id} ${usdc_amount:.2f} @ ~"
                        f"{PolymarketPublic.fmt_cents(best_ask)} (attempt {attempt + 1})"
                    )
                    self.refresh_conditional_allowance(token_id)
                    return str(order_id), best_ask
                log_error(f"Buy attempt {attempt + 1} no id: {str(resp)[:300]}")
            except Exception as e:
                log_error(f"Buy attempt {attempt + 1} failed: {e}")
            self.refresh_collateral_allowance()
            best_ask = self.get_best_ask(token_id)
            if best_ask is None:
                break
            if best_ask > MAX_EDGE_PRICE:
                log_error(
                    f"Buy {PolymarketPublic.fmt_cents(best_ask)} > max after retry"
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

    def token_balance_shares(self, token_id: str) -> float:
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

        try:
            bal = self._clob.get_balance_allowance(
                BalanceAllowanceParams(
                    asset_type=AssetType.CONDITIONAL,
                    token_id=token_id,
                    signature_type=self.signature_type,
                )
            )
            return int(bal.get("balance", 0)) / 1_000_000
        except Exception:
            return 0.0

    def sell_market(
        self, token_id: str, shares: float, *, urgent: bool = False
    ) -> str | None:
        """Market-sell outcome tokens (cash out before resolution). Retries with allowance refresh."""
        from py_clob_client_v2.clob_types import MarketOrderArgsV2, OrderType
        from py_clob_client_v2.order_builder.constants import SELL

        bal = self.token_balance_shares(token_id)
        if bal > 0:
            shares = min(float(shares), bal)
        shares = round(float(shares), 2)
        if shares < 0.01:
            log_error("Sell skipped: no shares")
            return None

        self.refresh_conditional_allowance(token_id)
        best_bid = self.get_best_bid(token_id)
        if best_bid is None:
            log_error("No bids to cash out — cannot place SELL")
            return None

        slip_ticks = STOP_LOSS_SLIP_TICKS if urgent else QUICK_EXEC_SLIP_TICKS
        attempts = max(QUICK_EXEC_RETRIES, len(slip_ticks)) if urgent else QUICK_EXEC_RETRIES
        for attempt in range(attempts):
            slip = slip_ticks[min(attempt, len(slip_ticks) - 1)]
            sell_price = max(0.01, best_bid - slip)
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
                        f"Cash out SELL: {order_id} {shares} sh @ ~"
                        f"{PolymarketPublic.fmt_cents(best_bid)} (attempt {attempt + 1})"
                    )
                    return str(order_id)
                log_error(f"Sell attempt {attempt + 1} no id: {str(resp)[:300]}")
            except Exception as e:
                log_error(f"Sell attempt {attempt + 1} failed: {e}")
            self.refresh_conditional_allowance(token_id)
            best_bid = self.get_best_bid(token_id)
            if best_bid is None:
                break
            time.sleep(QUICK_EXEC_RETRY_DELAY)
        return None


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
) -> tuple[str | None, float | None, str | None]:
    conf = prediction_confidence(prediction)
    if conf < MIN_CONFIDENCE:
        return None, None, f"Confidence {conf:.1%} < {MIN_CONFIDENCE:.0%}"

    pred_dir = int(prediction.get("pred_dir", 1 if prediction.get("pred_proba", 0.5) >= 0.5 else 0))
    up_token, down_token = pm.get_token_ids(market)
    if pred_dir == 1:
        side, token_id = "UP", up_token
    else:
        side, token_id = "DOWN", down_token
    if not token_id:
        return None, None, "Could not get token ID"

    # UI shows midpoint (e.g. Up 66¢); market buy pays lowest ask — we filter on ask.
    display = pm.get_display_mid(token_id)
    ask = pm.get_best_ask(token_id)
    if ask is None:
        return None, None, f"No CLOB ask for {side}"
    if ask > MAX_EDGE_PRICE:
        ui = pm.fmt_cents(display)
        buy = pm.fmt_cents(ask)
        cap = pm.fmt_cents(MAX_EDGE_PRICE)
        return (
            None,
            None,
            f"{side} buy ask {buy} > max {cap} (UI {ui}; need ask ≤ {cap} to fill)",
        )

    return side, ask, None


def track_armed_min_ask(
    armed: dict[int, dict],
    candle_id: int,
    pm: PolymarketPublic,
    market: dict,
    prediction: dict,
) -> None:
    """Record lowest ask while armed so end-of-candle logs are actionable."""
    info = armed.get(candle_id)
    if not info:
        return
    pred_dir = int(
        prediction.get("pred_dir", 1 if prediction.get("pred_proba", 0.5) >= 0.5 else 0)
    )
    up_token, down_token = pm.get_token_ids(market)
    token_id = up_token if pred_dir == 1 else down_token
    if not token_id:
        return
    ask = pm.get_best_ask(token_id)
    if ask is None:
        return
    prev = info.get("min_ask")
    info["min_ask"] = ask if prev is None else min(prev, ask)


def finalize_armed_candle(candle_id: int, armed_info: dict) -> None:
    """One summary line when conf passed but no buy ≤ MAX_EDGE_PRICE this candle."""
    if armed_info.get("traded"):
        return
    conf = float(armed_info.get("conf", 0))
    min_ask = armed_info.get("min_ask")
    min_s = (
        PolymarketPublic.fmt_cents(min_ask)
        if min_ask is not None
        else "?"
    )
    log_trade(
        f"No fill {candle_slug(candle_id)}: conf {conf:.1%} ≥ {MIN_CONFIDENCE:.0%} "
        f"but buy never ≤ {PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)} "
        f"(lowest ask seen {min_s})"
    )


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
    save_state(state)
    log_trade(f"PAPER BUY {side} @ ${price:.3f} conf={pos['confidence']:.1%} ${TRADE_SIZE_USDC}")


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
    """Shield 1: at most one trade attempt per 5m candle, ever."""
    if candle_open_ms not in state.get("traded_candles", []):
        state.setdefault("traded_candles", []).append(candle_open_ms)
        save_state(state)


def open_live_trades(state: dict) -> list[dict]:
    return [t for t in state.get("trades", []) if t.get("status") == "OPEN"]


def trade_monitor_window_sec() -> int:
    """Monitor stop-loss until this many seconds after candle open (covers full 5m + book)."""
    return int(os.environ.get("TRADE_MONITOR_MAX_AGE_SEC", "1800"))


def sync_wallet_open_positions(state: dict, trader: PolymarketTrader) -> int:
    """Register held shares missing from state — stop-loss cannot run without OPEN rows."""
    normalize_state(state)
    open_token_ids = {
        t.get("token_id")
        for t in state["trades"]
        if t.get("status") == "OPEN" and t.get("token_id")
    }
    added = 0
    for candle_ms in list(state.get("traded_candles", []))[-40:]:
        market = trader.get_market_for_candle(int(candle_ms))
        if not market:
            continue
        meta = trader.get_market_meta(market)
        up_id, down_id = trader.get_token_ids(market)
        for side, token_id in (("UP", up_id), ("DOWN", down_id)):
            if not token_id or token_id in open_token_ids:
                continue
            shares = trader.token_balance_shares(token_id)
            if shares < 0.01:
                continue
            edge, _, _ = trader.get_position_edge_price(token_id)
            est_entry = float(edge or 0.5)
            state["trades"].append(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "candle_open_ms": int(candle_ms),
                    "market": market.get("slug", ""),
                    "condition_id": meta.get("condition_id"),
                    "neg_risk": meta.get("neg_risk", False),
                    "side": side,
                    "token_id": token_id,
                    "price": est_entry,
                    "shares": round(shares, 2),
                    "size_usdc": round(shares * est_entry, 2),
                    "order_id": f"wallet-sync-{token_id[:16]}",
                    "status": "OPEN",
                    "source": "wallet_sync",
                }
            )
            open_token_ids.add(token_id)
            added += 1
            log_trade(
                f"WALLET SYNC: {side} {shares:.2f} sh @ ~{PolymarketPublic.fmt_cents(est_entry)} "
                f"({market.get('slug', '')})"
            )
    if added:
        save_state(state)
    return added


def expire_stale_open_trades(
    state: dict, trader: PolymarketTrader | None = None
) -> None:
    """After monitor window: last-chance sell if edge < stop, else mark EXPIRED."""
    now_ms = int(time.time() * 1000)
    max_age_ms = trade_monitor_window_sec() * 1000
    changed = False
    for trade in list(state.get("trades", [])):
        if trade.get("status") != "OPEN":
            continue
        ms = trade.get("candle_open_ms")
        if not ms or now_ms - int(ms) <= max_age_ms:
            continue
        token_id = trade.get("token_id")
        if trader and token_id:
            edge, bid, _ = trader.get_position_edge_price(token_id)
            ui_mid = trader.get_display_mid(token_id) or edge
            if should_trigger_stop_loss(ui_mid=ui_mid, bid=bid):
                shares = float(trade.get("shares") or 0) or trader.token_balance_shares(
                    token_id
                )
                if shares > 0:
                    log_trade(
                        f"EXPIRE GUARD sell {trade.get('side')} edge="
                        f"{PolymarketPublic.fmt_cents(edge)}"
                    )
                    if trader.sell_market(token_id, shares, urgent=True):
                        trade["status"] = "STOPPED"
                        trade["exit_price"] = bid or ui_mid or edge
                        trade["closed_at"] = datetime.now(timezone.utc).isoformat()
                        trade["pnl_usdc"] = round(
                            shares * (bid or edge) - float(trade.get("size_usdc", 0)), 4
                        )
                        changed = True
                        continue
        trade["status"] = "EXPIRED"
        trade["closed_at"] = datetime.now(timezone.utc).isoformat()
        trade["pnl_usdc"] = round(-float(trade.get("size_usdc", 0)), 4)
        changed = True
        log_trade(f"Expired OPEN {trade.get('side')} candle={ms}")
    if changed:
        save_state(state)


def should_trigger_stop_loss(
    *,
    ui_mid: float | None,
    bid: float | None,
) -> bool:
    """Cash out when Polymarket UI mid and/or sellable bid is at or below STOP (55¢)."""
    hit = False
    if STOP_LOSS_USE_UI_MID and ui_mid is not None and ui_mid <= STOP_LOSS_PRICE:
        hit = True
    if STOP_LOSS_USE_BID and bid is not None and bid <= STOP_LOSS_PRICE:
        hit = True
    return hit


def _position_watch_key(trade: dict) -> str:
    return str(trade.get("order_id") or trade.get("candle_open_ms"))


def monitor_stop_losses(
    state: dict,
    trader: PolymarketTrader,
    *,
    watch_log_at: dict[str, float] | None = None,
) -> bool:
    """Shield 2: cash out when held side edge < STOP_LOSS_PRICE. Returns True if any OPEN left."""
    if not STOP_LOSS_ENABLED:
        return False
    normalize_state(state)
    sync_wallet_open_positions(state, trader)
    expire_stale_open_trades(state, trader)
    if watch_log_at is None:
        watch_log_at = {}
    now = time.time()
    now_ms = int(now * 1000)
    max_age_ms = trade_monitor_window_sec() * 1000
    any_open = False

    for trade in list(state.get("trades", [])):
        if trade.get("status") != "OPEN":
            continue
        ms = trade.get("candle_open_ms")
        if not ms or now_ms - int(ms) > max_age_ms:
            continue
        any_open = True
        token_id = backfill_open_trade_token(trade, trader)
        if token_id and not trade.get("token_id"):
            trade["token_id"] = token_id
            save_state(state)
        if not token_id:
            log_error(
                f"Stop-loss: missing token_id for {trade.get('side')} "
                f"candle={trade.get('candle_open_ms')}"
            )
            continue

        edge, bid, ask = trader.get_position_edge_price(token_id)
        ui_mid = trader.get_display_mid(token_id) or edge
        wkey = _position_watch_key(trade)
        if now - watch_log_at.get(wkey, 0) >= POSITION_WATCH_LOG_SEC:
            watch_log_at[wkey] = now
            log_trade(
                f"POSITION {trade.get('side')} ui={PolymarketPublic.fmt_cents(ui_mid)} "
                f"bid={PolymarketPublic.fmt_cents(bid)} ask={PolymarketPublic.fmt_cents(ask)} "
                f"stop≤{PolymarketPublic.fmt_cents(STOP_LOSS_PRICE)} "
                f"entry={PolymarketPublic.fmt_cents(float(trade.get('price') or 0))}"
            )

        if ui_mid is None and bid is None:
            log_error(f"Stop-loss: no CLOB price for {trade.get('side')} token")
            continue
        if not should_trigger_stop_loss(ui_mid=ui_mid, bid=bid):
            continue

        entry = float(trade.get("price") or 0)
        log_trade(
            f"STOP-LOSS TRIGGER: {trade.get('side')} ui={PolymarketPublic.fmt_cents(ui_mid)} "
            f"bid={PolymarketPublic.fmt_cents(bid)} ≤ "
            f"{PolymarketPublic.fmt_cents(STOP_LOSS_PRICE)} (entry {PolymarketPublic.fmt_cents(entry)})"
        )
        shares = float(trade.get("shares") or 0)
        if shares <= 0:
            shares = trader.token_balance_shares(token_id)
        if shares <= 0 and entry > 0:
            shares = round(float(trade.get("size_usdc", TRADE_SIZE_USDC)) / entry, 2)

        sell_id = trader.sell_market(token_id, shares, urgent=True)
        if sell_id:
            trade["status"] = "STOPPED"
            trade["exit_price"] = bid or ui_mid or edge
            trade["exit_bid"] = bid
            trade["exit_order_id"] = sell_id
            trade["closed_at"] = datetime.now(timezone.utc).isoformat()
            est_pnl = shares * (bid or edge) - float(trade.get("size_usdc", 0))
            trade["pnl_usdc"] = round(est_pnl, 4)
            save_state(state)
            log_trade(f"Stop-loss closed {trade.get('market', '')} est pnl ${est_pnl:+.2f}")
        else:
            trade["stop_loss_attempts"] = int(trade.get("stop_loss_attempts", 0)) + 1
            save_state(state)
            log_error(
                f"Stop-loss SELL failed ({trade.get('stop_loss_attempts')} tries) — will retry"
            )
    return any_open


def monitor_paper_stop_losses(state: dict, pm: PolymarketPublic) -> bool:
    """Paper mode: same edge rule on pending_positions using live CLOB prices."""
    if not STOP_LOSS_ENABLED:
        return False
    any_open = False
    still_open = []
    for pos in list(state.get("pending_positions", [])):
        if pos.get("status") != "OPEN":
            still_open.append(pos)
            continue
        any_open = True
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
        ui_mid = pm.get_display_mid(token_id) or edge
        if ui_mid is None and bid is None:
            still_open.append(pos)
            continue
        if not should_trigger_stop_loss(ui_mid=ui_mid, bid=bid):
            still_open.append(pos)
            continue
        stake = float(pos.get("size_usdc", TRADE_SIZE_USDC))
        entry = float(pos.get("entry_price", 0.5))
        shares = stake / entry if entry > 0 else 0
        pnl = shares * (bid or edge) - stake
        pos["status"] = "STOPPED"
        pos["exit_price"] = edge
        pos["pnl_usdc"] = round(pnl, 4)
        pos["closed_at"] = datetime.now(timezone.utc).isoformat()
        state["paper_trades"].append(pos)
        state["total_pnl"] = round(state.get("total_pnl", 0) + pnl, 4)
        log_trade(f"PAPER stop-loss {pos['side']} edge={PolymarketPublic.fmt_cents(edge)} pnl=${pnl:+.2f}")
    state["pending_positions"] = still_open
    if any_open or still_open:
        save_state(state)
    return any_open


def backfill_open_trade_token(trade: dict, pm: PolymarketPublic) -> str | None:
    """Older state rows may lack token_id — resolve from candle + side."""
    if trade.get("token_id"):
        return trade["token_id"]
    ms = trade.get("candle_open_ms")
    side = trade.get("side")
    if not ms or not side:
        return None
    market = pm.get_market_for_candle(int(ms))
    if not market:
        return None
    up, down = pm.get_token_ids(market)
    return up if side == "UP" else down


def execute_live_trade(
    trader: PolymarketTrader,
    market: dict,
    side: str,
    state: dict,
    prediction: dict,
) -> str | None:
    up_token, down_token = trader.get_token_ids(market)
    token_id = up_token if side == "UP" else down_token
    if not token_id:
        log_error("Could not get token ID")
        return None

    if REDEEM_WHEN_LOW_BALANCE and trader.collateral_balance_usdc() < TRADE_SIZE_USDC:
        run_auto_redeem(
            state, trader, paper=False, reason="low collateral before trade", force=True
        )

    log_trade(f"LIVE BUY {side} for ${TRADE_SIZE_USDC}")
    meta = trader.get_market_meta(market)
    order_id, fill_price = trader.buy_market(token_id, TRADE_SIZE_USDC)
    if order_id and fill_price:
        normalize_state(state)
        mark_candle_used(state, prediction["candle_open_ms"])
        shares = round(TRADE_SIZE_USDC / float(fill_price), 2)
        state["trades"].append(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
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
                "status": "OPEN",
            }
        )
        state["total_trades"] = int(state.get("total_trades") or 0) + 1
        state["trades_since_redeem"] = int(state.get("trades_since_redeem", 0)) + 1
        save_state(state)
        log_trade(
            f"Recorded OPEN {side} {shares} sh @ {PolymarketPublic.fmt_cents(fill_price)} "
            f"token={token_id[:16]}…"
        )
        maybe_auto_redeem(state, trader, paper=False)
    elif order_id:
        est = trader.get_best_ask(token_id) or trader.get_display_mid(token_id)
        if est:
            log_error(
                f"BUY order {order_id} fill unknown — tracking OPEN @ ~"
                f"{PolymarketPublic.fmt_cents(est)} for stop-loss"
            )
            normalize_state(state)
            mark_candle_used(state, prediction["candle_open_ms"])
            shares = round(TRADE_SIZE_USDC / float(est), 2)
            state["trades"].append(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "candle_open_ms": prediction["candle_open_ms"],
                    "market": market.get("slug", ""),
                    "condition_id": meta.get("condition_id"),
                    "neg_risk": meta.get("neg_risk", False),
                    "side": side,
                    "token_id": token_id,
                    "price": est,
                    "shares": shares,
                    "size_usdc": TRADE_SIZE_USDC,
                    "order_id": order_id,
                    "confidence": prediction_confidence(prediction),
                    "status": "OPEN",
                    "fill_estimated": True,
                }
            )
            save_state(state)
        else:
            log_error(f"BUY order {order_id} but no fill price — not tracked for stop-loss")
    return order_id


def stop_loss_loop(trader: PolymarketTrader) -> None:
    """Dedicated cash-out loop (reloads state from disk every poll)."""
    watch_at: dict[str, float] = {}
    log_trade("Stop-loss thread started")
    while True:
        try:
            state = load_state()
            sync_wallet_open_positions(state, trader)
            monitor_stop_losses(state, trader, watch_log_at=watch_at)
        except Exception as e:
            log_error(f"Stop-loss thread error: {e}")
        time.sleep(STOP_LOSS_POLL)


def run_bot(*, paper: bool, live: bool) -> None:
    if live and paper:
        raise SystemExit("Use either --paper or --live, not both")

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
    log(f"  Trade size: ${TRADE_SIZE_USDC:.2f}")
    log(
        f"  Quick exec: FOK buy/sell, {QUICK_EXEC_RETRIES} retries, "
        f"slip {QUICK_EXEC_SLIP_TICKS}, {QUICK_EXEC_RETRY_DELAY}s between"
    )
    log(f"  Shield 1: one trade max per 5m candle (no retries)")
    if STOP_LOSS_ENABLED:
        log(
            f"  Shield 2: cash out if UI mid or bid ≤ {PolymarketPublic.fmt_cents(STOP_LOSS_PRICE)} "
            f"(poll {STOP_LOSS_POLL}s when OPEN + dedicated thread)"
        )
    log(
        f"  Signal window: {SIGNAL_SEC_MIN}-{SIGNAL_SEC_MAX}s "
        f"(price hunt until {PRICE_HUNT_UNTIL_SEC}s once conf ≥ {MIN_CONFIDENCE:.0%})"
    )
    log(f"  Auto-redeem: every {REDEEM_EVERY_N} trade(s), interval {REDEEM_INTERVAL_SEC}s")
    log("=" * 60)

    state = normalize_state(load_state())
    pm_public = PolymarketPublic()
    trader: PolymarketTrader | None = None
    if live:
        trader = PolymarketTrader()
        sync_wallet_open_positions(state, trader)
        save_state(state)
        import threading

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
    stop_watch_at: dict[str, float] = {}
    # candle_open_ms → {prediction, conf, min_ask, blocked_logged, traded}
    armed: dict[int, dict] = {}

    while True:
        try:
            state = normalize_state(load_state())
            resolve_paper_trades(state)

            # Live: stop-loss runs in a thread AND here so cash-out is never starved by the buy loop.
            if live and trader is not None:
                sync_wallet_open_positions(state, trader)
                monitor_stop_losses(state, trader, watch_log_at=stop_watch_at)
                if open_live_trades(state):
                    time.sleep(STOP_LOSS_POLL)
                    continue

            if paper:
                if monitor_paper_stop_losses(state, pm_public):
                    save_state(state)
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

            status = get_predictor_status()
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
            predicted = bool(status.get("predicted_this_candle"))

            # Drop armed state from finished candles (no trade placed).
            for old_cid in list(armed.keys()):
                if old_cid != candle_id:
                    finalize_armed_candle(old_cid, armed.pop(old_cid))

            if candle_id in state.get("traded_candles", []):
                armed.pop(candle_id, None)
                time.sleep(POLL_INTERVAL)
                continue

            in_signal_window = SIGNAL_SEC_MIN <= sec_into <= SIGNAL_SEC_MAX
            in_price_hunt = candle_id in armed and sec_into <= PRICE_HUNT_UNTIL_SEC

            if not in_signal_window and not in_price_hunt:
                if candle_id in armed and sec_into > PRICE_HUNT_UNTIL_SEC:
                    finalize_armed_candle(candle_id, armed.pop(candle_id))
                time.sleep(POLL_INTERVAL)
                continue

            prediction = get_prediction(candle_id)
            if not prediction and candle_id in armed:
                prediction = armed[candle_id].get("prediction")
            if not prediction:
                if predicted and in_signal_window:
                    log_error(f"No prediction for candle {candle_id}")
                time.sleep(POLL_INTERVAL)
                continue

            conf = prediction_confidence(prediction)
            direction = "UP" if int(prediction.get("pred_dir", 0)) == 1 else "DOWN"

            if conf >= MIN_CONFIDENCE and candle_id not in armed:
                armed[candle_id] = {
                    "prediction": prediction,
                    "conf": conf,
                    "min_ask": None,
                    "blocked_logged": False,
                    "traded": False,
                }
                log_trade(
                    f"Armed {direction} conf={conf:.1%} — hunting buy ≤ "
                    f"{PolymarketPublic.fmt_cents(MAX_EDGE_PRICE)} until {PRICE_HUNT_UNTIL_SEC}s"
                )

            if candle_id != last_signal_log_candle:
                log_signal(
                    f"Signal {direction} conf={conf:.1%} p_up={float(prediction.get('pred_proba', 0)):.3f} "
                    f"sec={sec_into} model={prediction.get('model_version', '')}"
                )
                last_signal_log_candle = candle_id

            if candle_id not in armed:
                if in_signal_window and conf < MIN_CONFIDENCE:
                    log(f"Skip: Confidence {conf:.1%} < {MIN_CONFIDENCE:.0%} (sec={sec_into})")
                time.sleep(POLL_INTERVAL)
                continue

            if sec_into > PRICE_HUNT_UNTIL_SEC:
                finalize_armed_candle(candle_id, armed.pop(candle_id, {}))
                time.sleep(ARMED_POLL_INTERVAL)
                continue

            market = pm_public.get_market_for_candle(candle_id)
            if not market:
                log_error(
                    f"No Polymarket market for {candle_slug(candle_id)} (sec={sec_into}, will retry)"
                )
                time.sleep(ARMED_POLL_INTERVAL)
                continue

            track_armed_min_ask(armed, candle_id, pm_public, market, prediction)

            side, price, reason = should_trade(prediction, market, state, pm_public)
            if reason:
                info = armed.get(candle_id, {})
                if conf >= MIN_CONFIDENCE and "buy ask" in reason and not info.get(
                    "blocked_logged"
                ):
                    log_trade(
                        f"Blocked: {reason} — conf {conf:.1%} OK, waiting for cheaper ask "
                        f"(sec={sec_into}, hunt until {PRICE_HUNT_UNTIL_SEC}s)"
                    )
                    info["blocked_logged"] = True
                elif "Confidence" in reason:
                    log(f"Skip: {reason} (sec={sec_into})")
                time.sleep(ARMED_POLL_INTERVAL if candle_id in armed else POLL_INTERVAL)
                continue

            log_trade(f"Execute {mode}: {side} @ ${price:.3f} (conf {conf:.1%})")

            if paper:
                record_paper_trade(state, prediction, market, side, price)
                mark_candle_used(state, candle_id)
                armed.pop(candle_id, None)
                state["trades_since_redeem"] = int(state.get("trades_since_redeem", 0)) + 1
                save_state(state)
                maybe_auto_redeem(state, None, paper=True)
            else:
                assert trader is not None
                order_id = execute_live_trade(trader, market, side, state, prediction)
                if order_id:
                    if candle_id in armed:
                        armed[candle_id]["traded"] = True
                    armed.pop(candle_id, None)

        except KeyboardInterrupt:
            log("Stopped by user")
            break
        except Exception as e:
            log_error(f"Loop error: {e}")
            time.sleep(5)

        time.sleep(POLL_INTERVAL)


def run_shield_self_test() -> None:
    """Paper-style checks for stop-loss logic (no orders)."""
    log("=" * 60)
    log("SHIELD SELF-TEST (paper logic, no live orders)")
    errors: list[str] = []

    cases = [
        (0.54, 0.60, True),
        (0.55, 0.60, True),
        (0.56, 0.60, False),
        (0.60, 0.54, True),
        (None, None, False),
    ]
    old = STOP_LOSS_PRICE
    try:
        for ui, bid, expect in cases:
            got = should_trigger_stop_loss(ui_mid=ui, bid=bid)
            if got != expect:
                errors.append(f"trigger ui={ui} bid={bid}: got {got} want {expect}")
        log(f"  Stop trigger ≤ {PolymarketPublic.fmt_cents(old)}: OK" if not errors else "")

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
                    "price": 0.57,
                    "shares": 3.51,
                    "size_usdc": 2.0,
                    "candle_open_ms": 1,
                }
            ],
            "paper_trades": [],
            "pending_positions": [],
        }

        class FakeTrader(PolymarketPublic):
            def get_position_edge_price(self, token_id: str):
                return 0.54, 0.53, 0.55

            def get_display_mid(self, token_id: str) -> float | None:
                return 0.54

            def token_balance_shares(self, token_id: str) -> float:
                return 3.51

            def sell_market(self, token_id: str, shares: float, *, urgent: bool = False) -> str | None:
                return "paper-sell-1"

        monitor_stop_losses(state, FakeTrader())  # type: ignore[arg-type]
        t = state["trades"][0]
        if t.get("status") != "STOPPED":
            errors.append(f"sim stop status={t.get('status')}")
        else:
            log("  Simulated live stop-loss: OK")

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
        monitor_paper_stop_losses(paper_state, FakePM(0.54, 0.53))
        if not paper_state["paper_trades"]:
            errors.append("paper stop did not settle")
        else:
            log("  Paper stop-loss: OK")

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


def main() -> None:
    global STATE_FILE
    parser = argparse.ArgumentParser(description="BTC AI Polymarket auto-trader")
    parser.add_argument("--paper", action="store_true", help="Paper trade (default)")
    parser.add_argument("--live", action="store_true", help="Real CLOB orders")
    parser.add_argument("--test", action="store_true", help="Test APIs and exit")
    parser.add_argument(
        "--test-shields",
        action="store_true",
        help="Run stop-loss / shield self-test and exit",
    )
    args = parser.parse_args()

    if args.test_shields:
        os.environ["TRADER_STATE_FILE"] = os.environ.get(
            "TRADER_STATE_FILE", "/tmp/btc_trader_shield_test_state.json"
        )
        STATE_FILE = Path(os.environ["TRADER_STATE_FILE"])
        run_shield_self_test()
        return

    if args.test:
        run_connection_test()
        return

    paper = not args.live
    if args.paper:
        paper = True
    run_bot(paper=paper, live=args.live)


if __name__ == "__main__":
    main()
