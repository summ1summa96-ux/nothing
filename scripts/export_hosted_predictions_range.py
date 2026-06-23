#!/usr/bin/env python3
"""Export hosted predictions for a UTC date range (detailed CSV + optional features JSONL).

Examples:
  python -m scripts.export_hosted_predictions_range --from 2026-05-22 --to 2026-05-29
  flyctl ssh console -a btc-predictor-dharanidharan -C \\
    "cd /app && python -m scripts.export_hosted_predictions_range --from 2026-05-22 --to 2026-05-29"
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from scripts.export_row_format import confidence_fields

EXPORT_DIR = config.STORAGE / "exports"


def parse_utc_date(s: str) -> datetime:
    return datetime.strptime(s.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)


def ms_to_utc(ms: int | None) -> str:
    if ms is None:
        return ""
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def dir_label(d: int | None) -> str:
    if d is None:
        return ""
    return "UP" if d == 1 else "DOWN"


def result_label(correct: int | None) -> str:
    if correct is None:
        return "PENDING"
    return "CORRECT" if correct == 1 else "WRONG"


def enrich_row(r: dict) -> dict:
    op = float(r.get("open_price") or 0)
    pap = float(r.get("price_at_pred") or 0)
    cp = r.get("close_price")
    cp_f = float(cp) if cp is not None else None
    out = {
        "id": r["id"],
        "candle_open_ms": r["candle_open_ms"],
        "candle_open_utc": ms_to_utc(r["candle_open_ms"]),
        "predicted_at_ms": r["predicted_at_ms"],
        "predicted_at_utc": ms_to_utc(r["predicted_at_ms"]),
        "seconds_into": r["seconds_into"],
        "pred_dir": r["pred_dir"],
        "pred_label": dir_label(r["pred_dir"]),
        "pred_proba": r["pred_proba"],
        "confidence": r["confidence"],
        **confidence_fields(r["pred_proba"], r["confidence"]),
        "open_price": op,
        "price_at_pred": pap,
        "delta_at_pred_usd": round(pap - op, 2) if op and pap else "",
        "delta_at_pred_pct": round(100 * (pap - op) / op, 4) if op else "",
        "close_price": cp_f if cp_f is not None else "",
        "actual_dir": r.get("actual_dir"),
        "actual_label": dir_label(r.get("actual_dir")),
        "correct": r.get("correct"),
        "result_label": result_label(r.get("correct")),
        "candle_move_usd": round(cp_f - op, 2) if cp_f is not None and op else "",
        "candle_move_pct": round(100 * (cp_f - op) / op, 4) if cp_f is not None and op else "",
        "closed_at_ms": r.get("closed_at_ms"),
        "closed_at_utc": ms_to_utc(r.get("closed_at_ms")),
        "model_version": r["model_version"],
        "features_json_bytes": len(r.get("features_json") or ""),
    }
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="from_date", required=True, help="UTC start date YYYY-MM-DD")
    ap.add_argument("--to", dest="to_date", required=True, help="UTC end date YYYY-MM-DD (inclusive)")
    ap.add_argument("--include-features", action="store_true", help="Write features JSONL alongside CSV")
    args = ap.parse_args()

    start_ms = int(parse_utc_date(args.from_date).timestamp() * 1000)
    end_ms = int(
        parse_utc_date(args.to_date).replace(hour=23, minute=59, second=59).timestamp() * 1000
    )
    tag = f"{args.from_date}_to_{args.to_date}"
    csv_path = EXPORT_DIR / f"hosted_predictions_{tag}.csv"
    jsonl_path = EXPORT_DIR / f"hosted_predictions_{tag}_features.jsonl"
    summary_path = EXPORT_DIR / f"hosted_predictions_{tag}_summary.json"

    db_path = config.DB_PATH
    if not db_path.exists():
        raise SystemExit(f"No database at {db_path}")

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = [
        dict(r)
        for r in conn.execute(
            """
            SELECT * FROM predictions
             WHERE candle_open_ms >= ? AND candle_open_ms <= ?
             ORDER BY candle_open_ms ASC
            """,
            (start_ms, end_ms),
        )
    ]
    conn.close()

    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    fields = list(enrich_row(rows[0] if rows else {"id": 0, "candle_open_ms": 0}).keys())
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow(enrich_row(r))

    n_feat = 0
    if args.include_features and rows:
        with jsonl_path.open("w", encoding="utf-8") as f:
            for r in rows:
                fj = r.get("features_json")
                if not fj:
                    continue
                try:
                    feats = json.loads(fj)
                except json.JSONDecodeError:
                    feats = {"_raw": fj[:500]}
                f.write(
                    json.dumps(
                        {
                            "candle_open_ms": r["candle_open_ms"],
                            "candle_open_utc": ms_to_utc(r["candle_open_ms"]),
                            "pred_dir": r["pred_dir"],
                            "features": feats,
                        }
                    )
                    + "\n"
                )
                n_feat += 1

    closed = [r for r in rows if r.get("correct") is not None]
    correct_n = sum(1 for r in closed if r.get("correct") == 1)
    by_day: dict[str, dict] = {}
    for r in closed:
        day = ms_to_utc(r["candle_open_ms"])[:10]
        d = by_day.setdefault(day, {"total": 0, "correct": 0})
        d["total"] += 1
        if r.get("correct") == 1:
            d["correct"] += 1
    for day, d in by_day.items():
        d["accuracy"] = d["correct"] / d["total"] if d["total"] else 0.0

    summary = {
        "exported_at_utc": ms_to_utc(int(datetime.now(timezone.utc).timestamp() * 1000)),
        "from_utc": args.from_date,
        "to_utc_inclusive": args.to_date,
        "predictions_total": len(rows),
        "predictions_closed": len(closed),
        "predictions_pending": len(rows) - len(closed),
        "accuracy": correct_n / len(closed) if closed else 0.0,
        "correct": correct_n,
        "wrong": len(closed) - correct_n,
        "by_day_utc": dict(sorted(by_day.items())),
        "csv_path": str(csv_path),
        "features_jsonl": str(jsonl_path) if args.include_features else None,
        "features_rows": n_feat,
    }
    summary_path.write_text(json.dumps(summary, indent=2) + "\n")

    print(f"Wrote {len(rows)} rows → {csv_path}")
    if args.include_features:
        print(f"Wrote {n_feat} feature rows → {jsonl_path}")
    print(f"Wrote summary → {summary_path}")
    if closed:
        print(f"Accuracy {correct_n}/{len(closed)} = {summary['accuracy']:.2%}")


if __name__ == "__main__":
    main()
