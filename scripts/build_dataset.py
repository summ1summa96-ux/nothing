"""Build the training dataset by aggregating 1s → 5m candles with intra-candle
features, then adding cross-candle features and the target.

Outputs:
    storage/processed/dataset.parquet
    storage/processed/feature_cols.json

Optional ``--max-candles`` keeps only the last N merged rows (chronological tail)
before ``build_features`` to reduce RAM on large histories (~90 days).
"""
from __future__ import annotations

import argparse
import json
import logging

import config
from data.aggregator import aggregate_all
from features.engineer import build_features


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--max-candles",
        type=int,
        default=0,
        help="If >0, keep only the last N candles after aggregation (default: 0 = all)",
    )
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")

    max_files = None
    if config.FAST_RETRAIN:
        max_files = max(2, int(config.RETRAIN_HISTORY_DAYS))
    logging.info("Aggregating 1s → 5m candles…")
    raw = aggregate_all(max_files=max_files)
    logging.info("Aggregated shape: %s", raw.shape)

    if args.max_candles and args.max_candles > 0:
        raw = raw.sort_values("candle_open_ms").tail(int(args.max_candles)).reset_index(drop=True)
        logging.info("Capped to last %d candles → shape %s", int(args.max_candles), raw.shape)

    logging.info("Building features…")
    df, feats = build_features(raw)
    df = df.copy()
    logging.info("Final dataset shape: %s   #features: %d", df.shape, len(feats))

    out_parquet = config.PROCESSED_DIR / "dataset.parquet"
    out_fcols = config.PROCESSED_DIR / "feature_cols.json"
    df.to_parquet(out_parquet, index=False)
    out_fcols.write_text(json.dumps(feats, indent=2))

    print(f"Saved: {out_parquet}")
    print(f"Saved: {out_fcols}")
    print(f"Rows: {len(df):,}   Features: {len(feats)}")
    print(f"Target balance: up={df[config.TARGET].mean():.4f}  down={1 - df[config.TARGET].mean():.4f}")


if __name__ == "__main__":
    main()
