#!/usr/bin/env python3
"""Offline Jun-22 round-trip analysis from Polymarket CLOB fills."""
from __future__ import annotations

import json
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

# From flyctl CLOB get_trades Jun 22 2026
FILLS = [
    ("06-22 01:36:41", "BUY", 0.74, 1.35135, "8114136122856366"),
    ("06-22 02:01:38", "BUY", 0.65, 1.53846, "8620863571323781"),
    ("06-22 02:01:48", "SELL", 0.51, 1.53, "8620863571323781"),
    ("06-22 03:06:40", "BUY", 0.75, 1.333332, "2266621108862662"),
    ("06-22 03:06:41", "BUY", 0.75, 1.333332, "2266621108862662"),
    ("06-22 03:10:02", "SELL", 0.99, 2.66, "2266621108862662"),
    ("06-22 04:02:33", "BUY", 0.68, 1.470587, "1084850662067382"),
    ("06-22 04:04:00", "SELL", 0.54, 1.47, "1084850662067382"),
    ("06-22 04:06:39", "BUY", 0.72, 1.388885, "4510272652125110"),
    ("06-22 04:06:42", "BUY", 0.74, 1.35135, "4510272652125110"),
    ("06-22 04:09:59", "SELL", 0.99, 2.74, "4510272652125110"),
    ("06-22 05:31:53", "BUY", 0.71, 1.408448, "9655941369522100"),
    ("06-22 05:33:15", "SELL", 0.45, 1.4, "9655941369522100"),
    ("06-22 05:42:41", "BUY", 0.67, 1.492536, "7051356705430921"),
    ("06-22 05:42:57", "SELL", 0.54, 1.49, "7051356705430921"),
    ("06-22 05:43:15", "BUY", 0.66, 1.51515, "7051356705430921"),
    ("06-22 05:43:27", "SELL", 0.67, 1.51, "7051356705430921"),
    ("06-22 05:43:45", "BUY", 0.68, 1.470587, "7051356705430921"),
    ("06-22 05:45:02", "SELL", 0.99, 1.47, "7051356705430921"),
    ("06-22 06:37:58", "BUY", 0.69, 1.449274, "4963481148862457"),
    ("06-22 06:38:20", "SELL", 0.55, 1.44, "4963481148862457"),
    ("06-22 08:23:32", "BUY", 0.71, 1.408449, "1877976114287521"),
    ("06-22 08:23:36", "BUY", 0.65, 1.53846, "1877976114287521"),
    ("06-22 08:24:28", "SELL", 0.43, 2.94, "1877976114287521"),
    ("06-22 09:47:24", "BUY", 0.75, 1.333332, "4899256078450415"),
    ("06-22 09:48:12", "SELL", 0.45, 1.33, "4899256078450415"),
    ("06-22 11:13:32", "BUY", 0.67, 1.492536, "5831765914001297"),
    ("06-22 11:14:13", "SELL", 0.56, 1.49, "5831765914001297"),
    ("06-22 11:14:34", "BUY", 0.71, 1.408449, "5831765914001297"),
    ("06-22 11:15:11", "SELL", 0.99, 1.41, "5831765914001297"),
    ("06-22 12:03:03", "BUY", 0.73, 1.369862, "2035900834673062"),
    ("06-22 12:05:01", "SELL", 0.99, 1.36, "2035900834673062"),
    ("06-22 12:33:26", "BUY", 0.72, 1.388887, "6918359367722649"),
    ("06-22 12:34:42", "SELL", 0.63, 1.38, "6918359367722649"),
    ("06-22 13:16:42", "BUY", 0.74, 1.35135, "1026645874086939"),
    ("06-22 13:20:11", "SELL", 0.99, 1.35, "1026645874086939"),
    ("06-22 13:46:34", "BUY", 0.69, 1.449274, "1687207820833103"),
    ("06-22 13:48:32", "SELL", 0.63, 1.44, "1687207820833103"),
    ("06-22 13:48:51", "BUY", 0.75, 1.333332, "1687207820833103"),
    ("06-22 13:50:00", "SELL", 0.99, 1.34, "1687207820833103"),
    ("06-22 14:31:59", "BUY", 0.69, 1.449274, "9668658930434927"),
    ("06-22 14:32:31", "SELL", 0.48, 1.44, "9668658930434927"),
    ("06-22 14:32:55", "BUY", 0.72, 1.388885, "9668658930434927"),
    ("06-22 14:33:45", "SELL", 0.43, 1.39, "9668658930434927"),
    ("06-22 14:51:54", "BUY", 0.70, 1.42857, "7846382086742438"),
    ("06-22 14:52:32", "SELL", 0.51, 1.42, "7846382086742438"),
    ("06-22 14:53:05", "BUY", 0.74, 1.35135, "7846382086742438"),
    ("06-22 14:55:03", "SELL", 0.99, 1.35, "7846382086742438"),
    ("06-22 15:52:23", "BUY", 0.69, 1.449274, "7982225082429543"),
    ("06-22 15:55:01", "SELL", 0.99, 1.44, "7982225082429543"),
    ("06-22 16:47:03", "BUY", 0.66, 1.51515, "1009246701728961"),
    ("06-22 16:47:26", "SELL", 0.34, 1.51, "1009246701728961"),
    ("06-22 16:52:14", "BUY", 0.71, 1.408448, "8208073869628382"),
    ("06-22 16:55:16", "SELL", 0.99, 1.4, "8208073869628382"),
    ("06-22 18:17:47", "BUY", 0.69, 1.449274, "2336254952777045"),
    ("06-22 18:18:14", "SELL", 0.39, 1.44, "2336254952777045"),
    ("06-22 18:19:34", "BUY", 0.69, 1.449274, "2336254952777045"),
    ("06-22 18:19:43", "SELL", 0.21, 1.44, "2336254952777045"),
]


def parse_ts(s: str) -> float:
    md, hm = s.split()
    m, d = map(int, md.split("-"))
    h, mi, sec = map(int, hm.split(":"))
    return datetime(2026, m, d, h, mi, sec, tzinfo=timezone.utc).timestamp()


def load_preds() -> dict[int, dict]:
    url = "https://btc-predictor-dharanidharan.fly.dev/api/predictions?limit=500"
    with urllib.request.urlopen(url, timeout=30) as r:
        rows = json.load(r)
    out = {}
    for p in rows:
        ms = int(p.get("candle_open_ms") or 0)
        if ms:
            out[ms] = p
    return out


def main() -> None:
    preds = load_preds()
    lots: dict[str, list[dict]] = defaultdict(list)
    trips: list[dict] = []
    orphan_buys: list[dict] = []

    for ts_s, side, px, sz, aid in FILLS:
        mt = parse_ts(ts_s)
        if side == "BUY":
            lots[aid].append({"px": px, "sz": sz, "mt": mt})
        else:
            rem = sz
            cost = 0.0
            recv = px * sz
            buy_times = []
            buy_pxs = []
            while rem > 0.001 and lots[aid]:
                lot = lots[aid][0]
                take = min(rem, lot["sz"])
                cost += take * lot["px"]
                buy_times.append(lot["mt"])
                buy_pxs.append(lot["px"])
                lot["sz"] -= take
                rem -= take
                if lot["sz"] < 0.001:
                    lots[aid].pop(0)
            n_buys = len(buy_pxs)
            avg_buy = cost / sz if sz else 0
            avg_sell = px
            trips.append(
                {
                    "mt": mt,
                    "aid": aid,
                    "cost": cost,
                    "recv": recv,
                    "pnl": recv - cost,
                    "sz": sz,
                    "avg_buy": avg_buy,
                    "avg_sell": avg_sell,
                    "n_buys": n_buys,
                    "buy_mt": min(buy_times) if buy_times else mt,
                }
            )

    for aid, remaining in lots.items():
        for lot in remaining:
            orphan_buys.append({"aid": aid, **lot, "pnl": -lot["px"] * lot["sz"]})

    total = sum(t["pnl"] for t in trips) + sum(o["pnl"] for o in orphan_buys)
    print("JUNE 22, 2026 — POLYMARKET ROUND TRIPS")
    print("=" * 80)
    print(f"Completed exits: {len(trips)} | Orphan buys (no sell): {len(orphan_buys)}")
    print(f"Net PnL (fills): ${total:+.2f}\n")

    problems = {
        "double_buy": 0,
        "deep_stop": 0,
        "correct_stopped": 0,
        "wins": 0,
        "losses": 0,
    }

    for t in sorted(trips, key=lambda x: x["mt"]):
        buy_cid = int(t["buy_mt"] // 300) * 300 * 1000
        p = preds.get(buy_cid, {})
        pdir = p.get("pred_dir")
        actual = p.get("actual_dir")
        conf = float(p.get("confidence") or 0)
        d = "UP" if pdir == 1 else "DOWN" if pdir == 0 else "?"
        ok = (
            "?"
            if actual is None or pdir is None
            else ("Y" if int(pdir) == int(actual) else "N")
        )
        flags = []
        if t["n_buys"] > 1:
            flags.append("DOUBLE-BUY")
            problems["double_buy"] += 1
        if t["avg_sell"] < 0.55:
            flags.append(f"DEEP-STOP@{t['avg_sell']:.0%}")
            problems["deep_stop"] += 1
            if ok == "Y":
                flags.append("CORRECT-BUT-STOPPED")
                problems["correct_stopped"] += 1
        if t["pnl"] >= 0:
            problems["wins"] += 1
        else:
            problems["losses"] += 1

        cts = datetime.fromtimestamp(buy_cid / 1000, tz=timezone.utc).strftime("%H:%M")
        sts = datetime.fromtimestamp(t["mt"], tz=timezone.utc).strftime("%H:%M:%S")
        print(
            f"{cts} UTC | pred {d} conf {conf:.1%} correct={ok} | "
            f"buy~{t['avg_buy']:.0%} sell {t['avg_sell']:.0%} | "
            f"PnL ${t['pnl']:+.2f} | {', '.join(flags) or 'ok'}"
        )

    print("\nORPHAN BUYS (held to resolution / no exit):")
    for o in orphan_buys:
        cid = int(o["mt"] // 300) * 300 * 1000
        ts = datetime.fromtimestamp(o["mt"], tz=timezone.utc).strftime("%H:%M")
        print(f"  {ts} BUY @{o['px']:.0%} {o['sz']:.2f}sh loss ${o['pnl']:+.2f}")

    print("\n" + "=" * 80)
    print("ROOT CAUSE SUMMARY")
    print(f"  Net PnL from fills:     ${total:+.2f}")
    print(f"  Winning exits:          {problems['wins']}")
    print(f"  Losing exits:           {problems['losses']}")
    print(f"  Double-buy before sell: {problems['double_buy']} exits")
    print(f"  Deep stop (<55c sell):  {problems['deep_stop']} exits")
    print(f"  Stopped while correct:  {problems['correct_stopped']} exits")
    print(f"  Orphan buys:            {len(orphan_buys)} (${sum(o['pnl'] for o in orphan_buys):+.2f})")
    print(f"  Bot state lifetime PnL: -$7.84 (includes Jun 21 + unresolved)")


if __name__ == "__main__":
    main()
