#!/usr/bin/env python3
"""Export paper trades to a detailed CSV (default: last 3 days UTC)."""
from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.export_row_format import confidence_fields

DEFAULT_STATE = ROOT / "trading" / "paper_live_state.json"
EXPORT_DIR = ROOT / "storage" / "exports"
PREDICTOR_URL = "https://btc-predictor-dharanidharan.fly.dev"


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    return datetime.fromisoformat(s)


def ms_to_utc(ms: int | None) -> str:
    if ms is None:
        return ""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def cents(p: float | None) -> str:
    if p is None:
        return ""
    return f"{round(float(p) * 100)}¢"


def fetch_prediction(candle_ms: int, cache: dict) -> dict | None:
    if candle_ms in cache:
        return cache[candle_ms]
    try:
        with urllib.request.urlopen(
            f"{PREDICTOR_URL}/api/prediction/{candle_ms}", timeout=12
        ) as r:
            cache[candle_ms] = json.loads(r.read().decode())
    except Exception:
        cache[candle_ms] = None
    return cache[candle_ms]


def enrich_trade(t: dict, leg: int, pred_cache: dict) -> dict:
    cm = int(t.get("candle_open_ms", 0))
    side = t.get("side", "")
    pd = int(t.get("pred_dir", 1 if side == "UP" else 0))
    proba = float(t.get("pred_proba", 0.5))
    conf = float(t.get("confidence", abs(proba - 0.5) * 2))
    cf = confidence_fields(proba, conf)

    ep = float(t.get("entry_price") or 0)
    xp = t.get("exit_price")
    xp_f = float(xp) if xp is not None else None

    pred = fetch_prediction(cm, pred_cache)
    ad = t.get("actual_dir")
    if ad is None and pred:
        ad = pred.get("actual_dir")
    ad_i = int(ad) if ad is not None else None
    actual_label = "UP" if ad_i == 1 else ("DOWN" if ad_i == 0 else "")

    if ad_i is not None:
        pred_result = "CORRECT" if pd == ad_i else "WRONG"
    else:
        pred_result = "PENDING"

    pnl = float(t.get("pnl_usdc") or 0)
    status = str(t.get("status", ""))
    correct_but_loss = (
        pred_result == "CORRECT" and pnl < 0 and status.upper().startswith("STOP")
    )

    entry_ts = parse_ts(t.get("timestamp"))
    closed_ts = parse_ts(t.get("closed_at") or t.get("resolved_at"))

    return {
        "entry_utc": entry_ts.strftime("%Y-%m-%d %H:%M:%S UTC") if entry_ts else "",
        "closed_utc": closed_ts.strftime("%Y-%m-%d %H:%M:%S UTC") if closed_ts else "",
        "candle_open_utc": ms_to_utc(cm),
        "candle_open_ms": cm,
        "market_slug": t.get("market_slug", ""),
        "leg_in_candle": leg,
        "side": side,
        "entry_price": round(ep, 4),
        "entry_cents": cents(ep),
        "exit_price": round(xp_f, 4) if xp_f is not None else "",
        "exit_cents": cents(xp_f) if xp_f is not None else "",
        "size_usdc": float(t.get("size_usdc", 5)),
        "status": status,
        "exit_reason": status,
        "pnl_usdc": round(pnl, 4),
        "pred_dir": pd,
        "pred_label": "UP" if pd == 1 else "DOWN",
        "pred_proba": proba,
        **cf,
        "actual_dir": ad_i if ad_i is not None else "",
        "actual_label": actual_label,
        "prediction_result": pred_result,
        "correct_but_stopped_loss": "YES" if correct_but_loss else "NO",
        "mode": t.get("mode", "paper"),
        "token_id": t.get("token_id", ""),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=3, help="Look back N UTC days (default 3)")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE)
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output CSV path (default: storage/exports/paper_trades_last_Nd.csv)",
    )
    ap.add_argument(
        "--downloads-copy",
        action="store_true",
        default=True,
        help="Also copy to ~/Downloads (default on)",
    )
    args = ap.parse_args()

    if not args.state.exists():
        raise SystemExit(f"State file not found: {args.state}")

    state = json.loads(args.state.read_text())
    trades = state.get("paper_trades", [])
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=args.days)

    filtered = []
    for t in trades:
        ts = parse_ts(t.get("timestamp"))
        if ts and ts >= cutoff:
            filtered.append(t)
    filtered.sort(key=lambda x: x.get("timestamp", ""), reverse=True)

    by_candle: dict[int, list] = defaultdict(list)
    for t in sorted(trades, key=lambda x: x.get("timestamp", "")):
        by_candle[int(t.get("candle_open_ms", 0))].append(t)

    pred_cache: dict = {}
    rows = []
    for t in filtered:
        cm = int(t.get("candle_open_ms", 0))
        legs = sorted(by_candle.get(cm, []), key=lambda x: x.get("timestamp", ""))
        leg = legs.index(t) + 1 if t in legs else 1
        rows.append(enrich_trade(t, leg, pred_cache))

    tag = f"last_{args.days}d"
    out = args.out or (EXPORT_DIR / f"paper_trades_{tag}.csv")
    out.parent.mkdir(parents=True, exist_ok=True)

    fields = list(rows[0].keys()) if rows else []
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)

    dl_path = None
    if args.downloads_copy and rows:
        dl = Path.home() / "Downloads" / f"paper_trades_{tag}_{now.strftime('%Y%m%d')}.csv"
        dl.write_bytes(out.read_bytes())
        dl_path = dl

    total_pnl = sum(float(r["pnl_usdc"]) for r in rows)
    wins = sum(1 for r in rows if float(r["pnl_usdc"]) > 0)
    stops = sum(1 for r in rows if r["status"] == "STOPPED")
    correct = sum(1 for r in rows if r["prediction_result"] == "CORRECT")
    cbl = sum(1 for r in rows if r["correct_but_stopped_loss"] == "YES")

    print(f"Period: last {args.days} days UTC (since {cutoff.strftime('%Y-%m-%d %H:%M UTC')})")
    print(f"Trades: {len(rows)} | wins: {wins} | stopped: {stops}")
    print(f"Prediction correct: {correct}/{len([r for r in rows if r['prediction_result']!='PENDING'])}")
    print(f"Correct pred but stop-loss loss: {cbl}")
    print(f"Total PnL: ${total_pnl:+.2f}")
    print(f"Wrote → {out}")
    if dl_path:
        print(f"Copy → {dl_path}")

    if rows:
        print("\n--- Paper trades (last 3 days) ---")
        print(
            f"{'Entry UTC':<22} {'Side':<5} {'Entry':>6} {'Exit':>6} "
            f"{'Status':<8} {'PnL':>8} {'Conf%':>7} {'Pred':<7} {'Candle':<7}"
        )
        for r in rows[:40]:
            print(
                f"{r['entry_utc'][:19]:<22} {r['side']:<5} {r['entry_cents']:>6} "
                f"{r['exit_cents'] or '—':>6} {r['status']:<8} {r['pnl_usdc']:>+8.2f} "
                f"{r['confidence_percent']:>6.1f}% {r['prediction_result']:<7} "
                f"{r['actual_label'] or '?':<7}"
            )
        if len(rows) > 40:
            print(f"... +{len(rows) - 40} more in CSV")


if __name__ == "__main__":
    main()
