#!/usr/bin/env python3
"""Quick retrade simulation — mirrors Jun-12 failure cases (low conf after stop)."""
from __future__ import annotations

import sys
import time
from pathlib import Path

TRADING = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TRADING))

import btc_ai_autotrader as bot  # noqa: E402


def _status(sec: int, candle_ms: int) -> None:
    bot._shield_set_predictor_status(sec, candle_ms=candle_ms)


class SimPM(bot.PolymarketPublic):
    def __init__(self, up: float = 0.70) -> None:
        super().__init__()
        self._up = up

    def get_token_ids(self, market: dict):
        return "tok_up", "tok_down"

    def get_rest_best_quotes(self, token_id: str, *, timeout=None):
        p = self._up if token_id == "tok_up" else round(1 - self._up, 2)
        return p, p

    def get_best_quotes(self, token_id: str, *, timeout=None):
        return self.get_rest_best_quotes(token_id)

    def get_market_for_candle(self, candle_open_ms: int):
        return {"slug": "sim", "markets": [{"clobTokenIds": '["tok_up","tok_down"]'}]}


def scenario_low_conf_retrade() -> tuple[bool, str]:
    """After stop: conf=42% but ask=68¢ in band → must arm + pass should_trade."""
    candle_ms = int(time.time() * 1000) - 200_000
    state = bot.normalize_state(
        {
            "trades": [
                {
                    "status": "OPEN",
                    "side": "UP",
                    "token_id": "tok_up",
                    "price": 0.74,
                    "shares": 1.35,
                    "size_usdc": 1.0,
                    "candle_open_ms": candle_ms,
                    "pred_dir": 1,
                    "opened_at": time.time() - 120,
                }
            ],
            "candle_trade_counts": {str(candle_ms): 1},
            "traded_candles": [candle_ms],
            "reentry_ready": {},
        }
    )
    bot._close_live_leg_stopped(state, state["trades"][0], exit_price=0.52, reason="stop-loss")
    if not bot.get_reentry_ready(state, candle_ms):
        return False, "reentry_ready missing after stop"

    armed: dict = {}
    pred = {"pred_dir": 1, "confidence": 0.42, "pred_proba": 0.71, "candle_open_ms": candle_ms}
    if not bot.arm_retrade_hunt(state, armed, candle_ms, pred, hunt_until=297, entries=1):
        return False, "arm_retrade_hunt failed at 42% conf"

    pm = SimPM(up=0.68)
    re_floor, re_cap = bot.buy_edge_bounds({"pred_dir": 1})
    side, px, reason = bot.should_trade(
        pred,
        pm.get_market_for_candle(candle_ms),
        state,
        pm,
        max_edge_price=re_cap,
        min_edge_price=re_floor,
        ask=0.68,
        is_reentry=True,
    )
    if side != "UP" or px is None:
        return False, f"should_trade blocked: {reason}"
    return True, "arms at 42% conf + accepts 68¢ ask (Jun-12 fix)"


def scenario_live_stop_then_hunt() -> tuple[bool, str]:
    """Full stop monitor path: bid hits 54¢ → STOPPED + reentry + hunt arms."""
    candle_ms = int(time.time() * 1000) - 200_000
    state = bot.normalize_state(
        {
            "trades": [
                {
                    "status": "OPEN",
                    "side": "UP",
                    "token_id": "t1",
                    "price": 0.74,
                    "shares": 1.35,
                    "size_usdc": 1.0,
                    "candle_open_ms": candle_ms,
                    "pred_dir": 1,
                    "opened_at": time.time() - 120,
                    "balance_grace_until": time.time() - 60,
                }
            ],
            "candle_trade_counts": {str(candle_ms): 1},
            "traded_candles": [candle_ms],
            "reentry_ready": {},
        }
    )

    class StopTrader(bot.PolymarketPublic):
        _floor_shares = staticmethod(bot.PolymarketTrader._floor_shares)

        def get_stop_quotes(self, token_id: str):
            return 0.54, 0.55

        def get_rest_best_quotes(self, token_id: str, *, timeout=None):
            return self.get_stop_quotes(token_id)

        def get_position_edge_price(self, token_id: str):
            return 0.54, 0.54, 0.55

        def token_balance_shares(self, token_id: str, force: bool = False) -> float:
            return 1.35

        def sell_market(self, token_id, shares, **kw):
            return "sim-sell-1"

    _status(200, candle_ms)
    bot.monitor_stop_losses(state, StopTrader())  # type: ignore[arg-type]
    t = state["trades"][0]
    if t.get("status") != "STOPPED":
        return False, f"expected STOPPED got {t.get('status')}"
    if not bot.get_reentry_ready(state, candle_ms):
        return False, "reentry not armed after monitor stop"

    armed: dict = {}
    pred = {"pred_dir": 1, "confidence": 0.38, "candle_open_ms": candle_ms}
    if not bot.arm_retrade_hunt(state, armed, candle_ms, pred, hunt_until=297, entries=1):
        return False, "hunt did not arm after monitor stop at low conf"
    return True, "stop monitor → reentry → hunt at 38% conf"


def scenario_grace_wallet_flat() -> tuple[bool, str]:
    candle_ms = int(time.time() * 1000) - 150_000
    opened = time.time() - 100
    state = bot.normalize_state(
        {
            "trades": [
                {
                    "status": "OPEN",
                    "side": "DOWN",
                    "token_id": "t_re",
                    "price": 0.75,
                    "shares": 1.33,
                    "size_usdc": 1.0,
                    "candle_open_ms": candle_ms,
                    "pred_dir": 0,
                    "opened_at": opened,
                    "balance_grace_until": opened + bot.POST_BUY_BALANCE_GRACE_SEC,
                    "wallet_flat_misses": bot.WALLET_FLAT_CONFIRM_POLLS,
                }
            ],
            "candle_trade_counts": {str(candle_ms): 1},
            "traded_candles": [candle_ms],
            "reentry_ready": {},
        }
    )

    class SoldClob:
        def get_trades(self, params=None, only_first_page=False, next_cursor=None):
            return [{"side": "SELL", "price": "0.51", "size": "1.33", "asset_id": "t_re"}]

    class T(bot.PolymarketPublic):
        _floor_shares = staticmethod(bot.PolymarketTrader._floor_shares)

        def __init__(self):
            super().__init__()
            self._clob = SoldClob()

        def token_balance_shares(self, token_id: str, force: bool = False) -> float:
            return 0.0

    _status(150, candle_ms)
    bot.monitor_stop_losses(state, T())  # type: ignore[arg-type]
    t = state["trades"][0]
    if t.get("exit_reason") != "sold-wallet-flat":
        return False, f"expected sold-wallet-flat got {t.get('exit_reason')}"
    if not bot.get_reentry_ready(state, candle_ms):
        return False, "reentry not armed in grace window"
    return True, "sold-wallet-flat in grace → immediate retrade arm"


def scenario_three_leg_cycle() -> tuple[bool, str]:
    candle_ms = 99
    state = bot.normalize_state(
        {"trades": [], "candle_trade_counts": {}, "reentry_ready": {}, "traded_candles": []}
    )
    for _ in range(3):
        bot.bump_trade_count(state, candle_ms)
        bot.pop_reentry_ready(state, candle_ms)
        bot.set_reentry_ready(state, candle_ms, 1)
    bot.set_reentry_ready(state, candle_ms, 1)
    if bot.get_reentry_ready(state, candle_ms) is not None:
        return False, "4th retrade should be blocked"
    return True, "3-leg limit enforced"


def main() -> int:
    print("=" * 60)
    print("RETRADE QUICK SIMULATION")
    print("=" * 60)
    scenarios = [
        ("Low conf after stop (Jun-12 root bug)", scenario_low_conf_retrade),
        ("Stop monitor → hunt at 38% conf", scenario_live_stop_then_hunt),
        ("Sold-wallet-flat inside grace", scenario_grace_wallet_flat),
        ("3-leg cycle limit", scenario_three_leg_cycle),
    ]
    passed = 0
    for name, fn in scenarios:
        try:
            ok, msg = fn()
        except Exception as e:
            ok, msg = False, str(e)
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}: {msg}")
        if ok:
            passed += 1

    print("-" * 60)
    try:
        bot.run_shield_self_test()
        shields_ok = True
    except SystemExit as e:
        shields_ok = int(e.code or 1) == 0
    print("=" * 60)
    print(f"Simulation: {passed}/{len(scenarios)} passed")
    print(f"Shields: {'ALL PASSED' if shields_ok else 'FAILED'}")
    print("=" * 60)
    return 0 if passed == len(scenarios) and shields_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
