"""Train LightGBM with walk-forward CV. Reads dataset built by build_dataset.

Usage:
    python -m scripts.train
"""
from __future__ import annotations

import json
import logging

import pandas as pd

import config
from models.trainer import train_with_walkforward


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")

    dataset_path = config.PROCESSED_DIR / "dataset.parquet"
    fcols_path = config.PROCESSED_DIR / "feature_cols.json"
    if not dataset_path.exists():
        raise SystemExit("Run `python -m scripts.build_dataset` first")

    df = pd.read_parquet(dataset_path)
    feats = json.loads(fcols_path.read_text())
    print(f"Dataset rows: {len(df):,}  Features: {len(feats)}")

    report = train_with_walkforward(df, feats)
    print("\n=== Training complete ===")
    print(f"Avg walk-forward accuracy : {report['avg_fold_accuracy']:.4f}")
    print(f"OOF accuracy              : {report['oof_accuracy']:.4f}")
    print(f"Majority baseline         : {report['baseline_majority']:.4f}")
    print(f"Edge over baseline        : {report['oof_accuracy'] - report['baseline_majority']:+.4f}")
    print(f"\nModel saved → {report['model_path']}")
    print(f"Backtest report → {config.MODELS_DIR / 'backtest_report.json'}")


if __name__ == "__main__":
    main()
