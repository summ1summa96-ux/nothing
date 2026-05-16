"""Retrain LightGBM using only the strongest signals from a prior full train.

``feature_importance.json`` (gain-ranked) defines which columns behaved like
"patterns" for the previous model. This script takes the top-K of those names
that exist in ``dataset.parquet``, then runs the same walk-forward + final fit
as ``scripts.train``. The live predictor still loads ``config.MODEL_NAME`` and
``feature_cols.json``; missing keys in the feature dict are filled with 0.0.

Prerequisite: run ``python -m scripts.train`` (or any run that wrote
``storage/models/feature_importance.json``) on the same dataset schema first.

Usage:
    python -m scripts.train_on_patterns --top-k 120
    python -m scripts.train_on_patterns --top-k 80 --importance path/to/importance.json
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

import pandas as pd

import config
from models.trainer import train_with_walkforward


def _pick_features(
    importance_path: Path,
    df_columns: set[str],
    top_k: int,
) -> list[str]:
    rows = json.loads(importance_path.read_text())
    picked: list[str] = []
    for row in rows:
        name = row["feature"]
        if name == config.TARGET:
            continue
        if name not in df_columns:
            continue
        picked.append(name)
        if len(picked) >= top_k:
            break
    return picked


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--top-k", type=int, default=120,
                    help="Number of highest-gain features to keep (default: 120)")
    ap.add_argument("--importance", type=Path, default=config.MODELS_DIR / "feature_importance.json",
                    help="Gain-ranked importance JSON from a full train")
    ap.add_argument("--min-features", type=int, default=32,
                    help="Abort if fewer than this many columns match (default: 32)")
    args = ap.parse_args()

    imp_path: Path = args.importance
    if not imp_path.is_file():
        raise SystemExit(
            f"Missing {imp_path}. Run `python -m scripts.train` on this dataset first."
        )

    dataset_path = config.PROCESSED_DIR / "dataset.parquet"
    if not dataset_path.exists():
        raise SystemExit("Run `python -m scripts.build_dataset` (or build_dataset_from_pattern_db) first")

    df = pd.read_parquet(dataset_path)
    cols = set(df.columns)
    feats = _pick_features(imp_path, cols, args.top_k)
    if len(feats) < args.min_features:
        raise SystemExit(
            f"Only {len(feats)} features matched the dataset (need >= {args.min_features}). "
            "Check that importance file matches this parquet schema."
        )

    meta = {
        "top_k_requested": args.top_k,
        "n_selected": len(feats),
        "importance_source": str(imp_path.resolve()),
        "features": feats,
    }
    out_meta = config.MODELS_DIR / "pattern_train_features.json"
    out_meta.write_text(json.dumps(meta, indent=2))
    logging.info("Wrote %s (%d features)", out_meta, len(feats))

    print(f"Training on {len(feats)} pattern-ranked features (see {out_meta.name})")
    report = train_with_walkforward(df, feats, model_name=config.MODEL_NAME)
    print("\n=== Pattern-subset training complete ===")
    print(f"Avg walk-forward accuracy : {report['avg_fold_accuracy']:.4f}")
    print(f"OOF accuracy              : {report['oof_accuracy']:.4f}")
    print(f"Majority baseline         : {report['baseline_majority']:.4f}")
    print(f"Edge over baseline        : {report['oof_accuracy'] - report['baseline_majority']:+.4f}")
    print(f"\nModel saved → {report['model_path']}")
    print(f"Backtest report → {config.MODELS_DIR / 'backtest_report.json'}")


if __name__ == "__main__":
    main()
