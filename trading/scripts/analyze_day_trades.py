#!/usr/bin/env python3
"""Analyze Polymarket CLOB trades for a calendar day vs predictor outcomes."""
from __future__ import annotations

import os
import sys
from collections import defaultdict
from datetime import datetime, timezone

TRADING = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TRADING)
os.chdir(TRADING)

from btc_ai_autotrader import PolymarketTrader, get_prediction  # noqa: E402
from py_clob_client_v2.clob_types import TradeParams  # noqa: E402


def candle_ms(ts: float) -> int:
    return int(ts // 300) * 300 * 1000


def main() -> None:
    y, m, d = 2026, 6, 22
    if len(sys.argv) >= 4:
        y, m, d = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])

    tr = PolymarketTrader()
    all_trades = tr._clob.get_trades(TradeParams()) or []
    start = datetime(y, m, d, 0, 0, tzinfo=timezone.utc).timestamp()
    end = start + 86400
    day = [
        t
        for t in all_trades
        if isinstance(t, dict)
        and start <= float(t.get("match_time") or t.get("matchTime") or 0) < end
    ]
    day.sort(key=lambda x: float(x.get("match_time") or x.get("matchTime") or 0))

    by_candle: dict[int, list] = defaultdict(list)
    for t in day:
        mt = float(t.get("match_time") or t.get("matchTime"))
        by_candle[candle_ms(mt)].append(t)

    total_pnl = 0.0
    problems: list[str] = []
    print(f"{'=' * 72}")
    print(f"POLYMARKET CLOB — {y}-{m:02d}-{d:02d} UTC ({len(day)} fills, {len(by_candle)} candles)")
    print(f"{'=' * 72}")

    for cid in sorted(by_candle.keys()):
        ts = datetime.fromtimestamp(cid / 1000, tz=timezone.utc).strftime("%H:%M UTC")
        legs = by_candle[cid]
        buys = [t for t in legs if str(t.get("side")).upper() == "BUY"]
        sells = [t for t in legs if str(t.get("side")).upper() == "SELL"]
        buy_cost = sum(float(t["price"]) * float(t["size"]) for t in buys)
        sell_recv = sum(float(t["price"]) * float(t["size"]) for t in sells)
        buy_sh = sum(float(t["size"]) for t in buys)
        sell_sh = sum(float(t["size"]) for t in sells)
        if sells:
            pnl = sell_recv - buy_cost
        elif buys:
            pnl = -buy_cost
        else:
            pnl = 0.0
        total_pnl += pnl

        pred = get_prediction(cid)
        actual = pred.get("actual_dir") if pred else None
        pdir = pred.get("pred_dir") if pred else None
        conf = float(pred.get("confidence") or 0) if pred else 0
        correct = (
            "?"
            if actual is None or pdir is None
            else ("Y" if int(pdir) == int(actual) else "N")
        )
        direction = "UP" if pdir == 1 else "DOWN" if pdir == 0 else "?"

        flags: list[str] = []
        if len(buys) > 1:
            flags.append("DOUBLE-BUY")
        if buys and not sells:
            flags.append("BOUGHT-NO-SELL")
        if sells and buys:
            avg_buy = buy_cost / buy_sh if buy_sh else 0
            avg_sell = sell_recv / sell_sh if sell_sh else 0
            if avg_sell < 0.55:
                flags.append(f"DEEP-STOP({avg_sell:.0%})")
            if avg_sell < 0.55 and correct == "Y":
                flags.append("STOP-WHILE-CORRECT")
            if avg_buy < 0.65 or avg_buy > 0.75:
                flags.append(f"ENTRY-OOB({avg_buy:.0%})")
        if pnl < -0.5:
            flags.append("BIG-LOSS")

        flag_s = " | ".join(flags) if flags else "ok"
        print(
            f"\n{ts}  pred={direction} conf={conf:.1%} correct={correct}  "
            f"PnL=${pnl:+.2f}  [{flag_s}]"
        )
        for t in legs:
            mt = datetime.fromtimestamp(
                float(t.get("match_time") or t.get("matchTime")), tz=timezone.utc
            ).strftime("%H:%M:%S")
            print(
                f"  {mt} {str(t.get('side')).upper():4s} "
                f"{float(t.get('price')):.2f} x {float(t.get('size')):.2f} sh"
            )
        if flags and flags != ["ok"]:
            problems.append(f"{ts}: {flag_s} (${pnl:+.2f})")

    print(f"\n{'=' * 72}")
    print(f"TOTAL CLOB PnL: ${total_pnl:+.2f}")
    print(f"Wallet now: ${tr.collateral_balance_usdc(force=True):.2f}")
    print(f"\nPROBLEM CANDLES ({len(problems)}):")
    for p in problems:
        print(f"  - {p}")


if __name__ == "__main__":
    main()
