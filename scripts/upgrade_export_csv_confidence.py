#!/usr/bin/env python3
"""Add confidence_percent columns to an existing hosted predictions CSV."""
from __future__ import annotations

import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.export_row_format import confidence_fields


def upgrade(path: Path) -> None:
    rows = list(csv.DictReader(path.open(encoding="utf-8")))
    if not rows:
        print(f"empty: {path}")
        return
    out_rows = []
    for r in rows:
        proba = float(r.get("pred_proba") or 0.5)
        conf = float(r.get("confidence") or abs(proba - 0.5) * 2)
        r.update(confidence_fields(proba, conf))
        out_rows.append(r)
    fields = list(out_rows[0].keys())
    # Prefer confidence columns after pred_label
    preferred = [
        "id", "candle_open_ms", "candle_open_utc",
        "predicted_at_ms", "predicted_at_utc", "seconds_into",
        "pred_dir", "pred_label",
        "pred_proba", "pred_up_percent", "pred_down_percent",
        "confidence", "confidence_percent", "confidence_display",
        "confidence_tier", "trader_min_confidence_percent", "meets_trader_90pct",
    ]
    ordered = [f for f in preferred if f in fields]
    ordered += [f for f in fields if f not in ordered]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ordered, extrasaction="ignore")
        w.writeheader()
        w.writerows(out_rows)
    print(f"Upgraded {len(out_rows)} rows → {path}")


def main() -> None:
    export_dir = ROOT / "storage" / "exports"
    targets = sys.argv[1:] or [
        str(export_dir / "hosted_predictions_full.csv"),
        str(export_dir / "hosted_predictions_2026-05-22_to_2026-05-29.csv"),
    ]
    for t in targets:
        p = Path(t)
        if p.exists():
            upgrade(p)
        else:
            print(f"skip missing {p}")


if __name__ == "__main__":
    main()
