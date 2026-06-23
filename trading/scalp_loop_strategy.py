"""Paper scalp-loop strategy: multi entry/exit per 5m candle with live CLOB edges.

Rules (env-tunable):
  - Buy predicted side when ask ≤ 75¢ (first entry) or ≤ 65¢ (re-entry after stop-out).
  - Cash out when UI edge ≤ 54¢.
  - No new buys in last 15s of candle (sec ≥ 285).
  - Mandatory cash-out in last 3s (sec ≥ 297), retried every poll.
  - Paper bankroll with real edge math (ask on buy, bid on sell).
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from btc_ai_autotrader import PolymarketPublic

PAPER_CAPITAL_USDC = float(os.environ.get("PAPER_CAPITAL_USDC", "100.00"))
PAPER_STAKE_USDC = float(os.environ.get("PAPER_STAKE_USDC", "5.00"))
# Max buy legs per 5m candle (1 = exactly $PAPER_STAKE_USDC risk per candle).
PAPER_MAX_BUYS_PER_CANDLE = int(os.environ.get("PAPER_MAX_BUYS_PER_CANDLE", "1"))
SCALP_BUY_MAX = float(os.environ.get("SCALP_BUY_MAX", "0.75"))
SCALP_REENTRY_MAX = float(os.environ.get("SCALP_REENTRY_MAX", "0.65"))
SCALP_EXIT_EDGE = float(os.environ.get("SCALP_EXIT_EDGE", "0.54"))
SCALP_NO_BUY_AFTER_SEC = int(os.environ.get("SCALP_NO_BUY_AFTER_SEC", "285"))
SCALP_MANDATORY_EXIT_SEC = int(os.environ.get("SCALP_MANDATORY_EXIT_SEC", "297"))
CANDLE_LENGTH_SEC = int(os.environ.get("CANDLE_LENGTH_SEC", "300"))
SCALP_POLL_SEC = float(os.environ.get("SCALP_POLL_SEC", "0.35"))
SCALP_MANDATORY_POLL_SEC = float(os.environ.get("SCALP_MANDATORY_POLL_SEC", "0.25"))
PAPER_SCALP_PUSH_URL = os.environ.get("PAPER_SCALP_PUSH_URL", "").strip()
PAPER_SCALP_PUSH_SECRET = os.environ.get(
    "PAPER_SCALP_PUSH_SECRET",
    os.environ.get("TRADER_SNAPSHOT_SECRET", ""),
).strip()
STARTING_CAPITAL = float(os.environ.get("PAPER_CAPITAL_USDC", "100.00"))


def _log(msg: str, level: str = "INFO") -> None:
    from btc_ai_autotrader import log, log_error, log_trade

    if level == "TRADE":
        log_trade(msg)
    elif level == "ERROR":
        log_error(msg)
    else:
        log(msg)


def normalize_scalp_state(state: dict) -> dict:
    state.setdefault("paper_capital", PAPER_CAPITAL_USDC)
    state.setdefault("scalp_open", None)
    state.setdefault("scalp_candle_ms", None)
    state.setdefault("scalp_reentry_ready", False)
    state.setdefault("scalp_buys_this_candle", 0)
    state.setdefault("scalp_round_trips", [])
    state.setdefault("paper_trades", [])
    state.setdefault("total_pnl", 0.0)
    state.setdefault("wins", 0)
    state.setdefault("losses", 0)
    return state


def _stake_usdc(state: dict) -> float:
    cap = float(state.get("paper_capital", PAPER_CAPITAL_USDC))
    stake = min(PAPER_STAKE_USDC, cap * 0.95)
    return max(1.0, round(stake, 2))


def _sell_proceeds(shares: float, exit_bid: float) -> float:
    return round(shares * exit_bid, 4)


def paper_scalp_close(
    state: dict,
    pm: PolymarketPublic,
    pos: dict,
    *,
    reason: str,
    closed_sec: int,
    save_state_fn,
) -> bool:
    """Sell paper position at best bid. Returns True if closed."""
    token_id = pos.get("token_id")
    if not token_id:
        return False
    _, bid, _ = pm.get_position_edge_price(token_id)
    if bid is None:
        _log(f"Scalp sell skipped ({reason}): no bid", "ERROR")
        return False
    shares = float(pos.get("shares", 0))
    stake = float(pos.get("size_usdc", 0))
    proceeds = _sell_proceeds(shares, bid)
    pnl = round(proceeds - stake, 4)
    closed = {
        **pos,
        "status": "CLOSED",
        "exit_price": bid,
        "exit_reason": reason,
        "proceeds_usdc": proceeds,
        "pnl_usdc": pnl,
        "closed_at": datetime.now(timezone.utc).isoformat(),
        "closed_sec": closed_sec,
    }
    state["paper_capital"] = round(float(state.get("paper_capital", 0)) + proceeds, 4)
    state["total_pnl"] = round(float(state.get("total_pnl", 0)) + pnl, 4)
    if pnl >= 0:
        state["wins"] = int(state.get("wins", 0)) + 1
    else:
        state["losses"] = int(state.get("losses", 0)) + 1
    state.setdefault("scalp_round_trips", []).append(closed)
    state["paper_trades"].append(closed)
    state["scalp_open"] = None
    state["scalp_reentry_ready"] = reason == "edge_54"
    save_state_fn(state)
    push_dashboard(state, pm=pm)
    _log(
        f"PAPER SELL {closed['side']} @ {pm.fmt_cents(bid)} ({reason}) "
        f"pnl=${pnl:+.2f} bank=${state['paper_capital']:.2f}",
        "TRADE",
    )
    return True


def paper_scalp_buy(
    state: dict,
    pm: PolymarketPublic,
    market: dict,
    prediction: dict,
    *,
    max_ask: float,
    sec_into: int,
    save_state_fn,
) -> bool:
    from btc_ai_autotrader import (
        MIN_CONFIDENCE,
        candle_slug,
        prediction_confidence,
    )

    conf = prediction_confidence(prediction)
    if conf < MIN_CONFIDENCE:
        return False

    pred_dir = int(
        prediction.get("pred_dir", 1 if prediction.get("pred_proba", 0.5) >= 0.5 else 0)
    )
    side = "UP" if pred_dir == 1 else "DOWN"
    up_t, down_t = pm.get_token_ids(market)
    token_id = up_t if side == "UP" else down_t
    if not token_id:
        return False

    ask = pm.get_best_ask(token_id)
    if ask is None or ask > max_ask:
        return False

    stake = _stake_usdc(state)
    if float(state.get("paper_capital", 0)) < stake:
        _log(f"Scalp buy skipped: bank ${state.get('paper_capital'):.2f} < stake ${stake:.2f}")
        return False

    shares = round(stake / ask, 4)
    state["paper_capital"] = round(float(state["paper_capital"]) - stake, 4)
    state["scalp_open"] = {
        "mode": "paper_scalp",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "candle_open_ms": int(prediction["candle_open_ms"]),
        "market_slug": market.get("slug", candle_slug(int(prediction["candle_open_ms"]))),
        "side": side,
        "token_id": token_id,
        "pred_dir": pred_dir,
        "entry_price": ask,
        "entry_ask": ask,
        "shares": shares,
        "size_usdc": stake,
        "confidence": conf,
        "pred_proba": float(prediction.get("pred_proba", 0.5)),
        "entry_sec": sec_into,
        "status": "OPEN",
    }
    state["total_trades"] = int(state.get("total_trades", 0)) + 1
    state["scalp_buys_this_candle"] = int(state.get("scalp_buys_this_candle", 0)) + 1
    save_state_fn(state)
    push_dashboard(state, pm=pm)
    _log(
        f"PAPER BUY {side} @ {pm.fmt_cents(ask)} (≤{pm.fmt_cents(max_ask)}) "
        f"sec={sec_into} conf={conf:.1%} stake=${stake:.2f} bank=${state['paper_capital']:.2f}",
        "TRADE",
    )
    return True


def scalp_tick(
    state: dict,
    pm: PolymarketPublic,
    *,
    candle_id: int,
    sec_into: int,
    prediction: dict | None,
    market: dict | None,
    save_state_fn,
) -> None:
    """One poll of scalp rules for the active 5m candle."""
    normalize_scalp_state(state)

    if state.get("scalp_candle_ms") != candle_id:
        prev = state.get("scalp_open")
        if prev and market:
            prev["closed_sec"] = sec_into
            paper_scalp_close(
                state,
                pm,
                prev,
                reason="candle_roll",
                closed_sec=sec_into,
                save_state_fn=save_state_fn,
            )
        state["scalp_candle_ms"] = candle_id
        state["scalp_reentry_ready"] = False
        state["scalp_buys_this_candle"] = 0

    pos = state.get("scalp_open")

    if pos and market:
        token_id = pos["token_id"]
        edge, bid, _ = pm.get_position_edge_price(token_id)
        ui = pm.get_display_mid(token_id) or edge

        if sec_into >= SCALP_MANDATORY_EXIT_SEC:
            if bid is not None:
                paper_scalp_close(
                    state,
                    pm,
                    pos,
                    reason="mandatory_3s",
                    closed_sec=sec_into,
                    save_state_fn=save_state_fn,
                )
            else:
                _log(
                    f"MANDATORY exit sec={sec_into}: no bid yet — retrying",
                    "ERROR",
                )
            return

        if edge is not None and edge <= SCALP_EXIT_EDGE:
            paper_scalp_close(
                state,
                pm,
                pos,
                reason="edge_54",
                closed_sec=sec_into,
                save_state_fn=save_state_fn,
            )
            return

        if sec_into % 15 == 0:
            _log(
                f"HOLD {pos['side']} sec={sec_into} edge={pm.fmt_cents(edge)} "
                f"ui={pm.fmt_cents(ui)} entry={pm.fmt_cents(pos.get('entry_price'))}",
            )

    if sec_into >= SCALP_NO_BUY_AFTER_SEC:
        return

    if not prediction or not market:
        return

    if state.get("scalp_open"):
        return

    buys = int(state.get("scalp_buys_this_candle", 0))
    if PAPER_MAX_BUYS_PER_CANDLE > 0 and buys >= PAPER_MAX_BUYS_PER_CANDLE:
        return

    max_ask = SCALP_REENTRY_MAX if state.get("scalp_reentry_ready") else SCALP_BUY_MAX
    paper_scalp_buy(
        state,
        pm,
        market,
        prediction,
        max_ask=max_ask,
        sec_into=sec_into,
        save_state_fn=save_state_fn,
    )


def build_dashboard_payload(
    state: dict,
    *,
    status: dict | None = None,
    pm: Any = None,
) -> dict:
    """JSON for predictor dashboard /api/paper-scalp."""
    normalize_scalp_state(state)
    open_pos = state.get("scalp_open")
    live_edge = None
    if open_pos and pm and open_pos.get("token_id"):
        edge, bid, ask = pm.get_position_edge_price(open_pos["token_id"])
        live_edge = {
            "edge": edge,
            "bid": bid,
            "ask": ask,
            "edge_cents": round(edge * 100) if edge is not None else None,
        }
    trips = list(state.get("scalp_round_trips") or [])[-25:]
    trips.reverse()
    cap = float(state.get("paper_capital", STARTING_CAPITAL))
    pnl = float(state.get("total_pnl", 0))
    return {
        "enabled": True,
        "mode": "paper_scalp",
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "starting_capital": STARTING_CAPITAL,
        "paper_capital": round(cap, 2),
        "total_pnl": round(pnl, 2),
        "return_pct": round((cap / STARTING_CAPITAL - 1) * 100, 2)
        if STARTING_CAPITAL
        else 0,
        "wins": int(state.get("wins", 0)),
        "losses": int(state.get("losses", 0)),
        "total_legs": int(state.get("total_trades", 0)),
        "open_position": open_pos,
        "live_edge": live_edge,
        "scalp_candle_ms": state.get("scalp_candle_ms"),
        "reentry_ready": bool(state.get("scalp_reentry_ready")),
        "recent_trips": trips,
        "rules": {
            "buy_max": SCALP_BUY_MAX,
            "reentry_max": SCALP_REENTRY_MAX,
            "exit_edge": SCALP_EXIT_EDGE,
            "no_buy_after_sec": SCALP_NO_BUY_AFTER_SEC,
            "mandatory_exit_sec": SCALP_MANDATORY_EXIT_SEC,
            "stake_usdc": PAPER_STAKE_USDC,
            "max_buys_per_candle": PAPER_MAX_BUYS_PER_CANDLE,
        },
        "candle": {
            "open_ms": status.get("current_candle_open_ms") if status else None,
            "sec_into": status.get("seconds_into_candle") if status else None,
            "predicted": status.get("predicted_this_candle") if status else None,
        },
    }


def push_dashboard(state: dict, *, status: dict | None = None, pm: Any = None) -> None:
    url = PAPER_SCALP_PUSH_URL
    if not url:
        return
    headers = {"Content-Type": "application/json"}
    if PAPER_SCALP_PUSH_SECRET:
        headers["X-Paper-Scalp-Secret"] = PAPER_SCALP_PUSH_SECRET
    try:
        import requests

        requests.post(
            url,
            json=build_dashboard_payload(state, status=status, pm=pm),
            headers=headers,
            timeout=10,
        )
    except Exception as e:
        _log(f"Dashboard push failed: {e}", "ERROR")


def run_scalp_paper_bot() -> None:
    """Main loop for $100 paper scalp strategy."""
    from btc_ai_autotrader import (
        PREDICTOR_URL,
        PolymarketPublic,
        get_prediction,
        get_predictor_status,
        load_state,
        save_state,
    )

    _log("=" * 60)
    _log("BTC AI SCALP-LOOP PAPER TRADER")
    _log(f"  Predictor: {PREDICTOR_URL}")
    _log(f"  Bankroll: ${PAPER_CAPITAL_USDC:.2f}")
    _log(
        f"  Stake: ${PAPER_STAKE_USDC:.2f} per 5m candle "
        f"(max {PAPER_MAX_BUYS_PER_CANDLE} buy(s)/candle)"
    )
    _log(f"  Buy ≤ {SCALP_BUY_MAX:.2f} (re-entry ≤ {SCALP_REENTRY_MAX:.2f})")
    _log(f"  Cash out edge ≤ {SCALP_EXIT_EDGE:.2f}")
    _log(f"  No buys after sec {SCALP_NO_BUY_AFTER_SEC}")
    _log(f"  Mandatory cash-out sec ≥ {SCALP_MANDATORY_EXIT_SEC}")
    _log("=" * 60)

    pm = PolymarketPublic()
    state = normalize_scalp_state(load_state())
    if state.get("paper_capital") is None:
        state["paper_capital"] = PAPER_CAPITAL_USDC
    save_state(state)
    push_dashboard(state, pm=pm)
    last_push = time.time()

    while True:
        try:
            status = get_predictor_status()
            if not status:
                time.sleep(2)
                continue
            if not status.get("ws_healthy") or not status.get("model_ready"):
                time.sleep(2)
                continue

            candle_id = int(status.get("current_candle_open_ms", 0))
            sec_into = int(status.get("seconds_into_candle", 0))
            market = pm.get_market_for_candle(candle_id)
            prediction = None
            if status.get("predicted_this_candle") or sec_into >= 90:
                prediction = get_prediction(candle_id)

            scalp_tick(
                state,
                pm,
                candle_id=candle_id,
                sec_into=sec_into,
                prediction=prediction,
                market=market,
                save_state_fn=save_state,
            )
            state = load_state()
            if time.time() - last_push >= 8:
                push_dashboard(state, status=status, pm=pm)
                last_push = time.time()

            if sec_into >= SCALP_MANDATORY_EXIT_SEC:
                time.sleep(SCALP_MANDATORY_POLL_SEC)
            elif state.get("scalp_open") or sec_into >= SCALP_NO_BUY_AFTER_SEC - 15:
                time.sleep(SCALP_POLL_SEC)
            else:
                time.sleep(1.0)
        except KeyboardInterrupt:
            _log("Stopped by user")
            break
        except Exception as e:
            _log(f"Scalp loop error: {e}", "ERROR")
            time.sleep(3)
