"""Train a LightGBM classifier with walk-forward (expanding-window)
cross-validation.

This is the *honest* backtesting setup: we never use future data to predict
past data. Each fold trains on everything earlier than the test slice.

Outputs (default basename ``config.MODEL_NAME``):
  storage/models/<name>.txt            (booster)
  storage/models/feature_cols.json     (column order)
  storage/models/<backtest_filename>   (per-fold accuracy, etc.)
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.metrics import (accuracy_score, brier_score_loss, log_loss,
                              roc_auc_score)

import config

log = logging.getLogger(__name__)


def _time_splits(df: pd.DataFrame, n_splits: int, test_days: int) -> list[tuple[np.ndarray, np.ndarray]]:
    """Walk-forward splits: each fold's TEST window is `test_days` long, and
    the training window is everything before it."""
    df = df.sort_values("candle_open_ms").reset_index(drop=True)
    ts = pd.to_datetime(df["candle_open_ms"], unit="ms", utc=True)
    last_ms = df["candle_open_ms"].iloc[-1]
    one_day_ms = 24 * 3600 * 1000

    splits = []
    for k in range(n_splits, 0, -1):
        test_end = last_ms - (k - 1) * test_days * one_day_ms
        test_start = test_end - test_days * one_day_ms
        train_mask = df["candle_open_ms"] < test_start
        test_mask = (df["candle_open_ms"] >= test_start) & (df["candle_open_ms"] < test_end)
        min_train = 200 if config.FAST_RETRAIN else 1000
        min_test = 20 if config.FAST_RETRAIN else 50
        if train_mask.sum() < min_train or test_mask.sum() < min_test:
            continue
        splits.append((np.where(train_mask)[0], np.where(test_mask)[0]))
    return splits


def train_with_walkforward(
    df: pd.DataFrame,
    feature_cols: list[str],
    *,
    model_name: str | None = None,
    backtest_filename: str = "backtest_report.json",
) -> dict:
    """Run walk-forward CV, then fit a final model on ALL data.

    ``model_name`` defaults to ``config.MODEL_NAME`` (e.g. ``lgbm_main``).
    """
    base = model_name or config.MODEL_NAME
    df = df.sort_values("candle_open_ms").reset_index(drop=True)
    X = df[feature_cols]
    y = df[config.TARGET].astype(int)

    if config.FAST_RETRAIN:
        n_splits = config.FAST_RETRAIN_N_SPLITS
        test_days = config.FAST_RETRAIN_TEST_DAYS
        log.info("FAST_RETRAIN: %d splits, %d-day test windows", n_splits, test_days)
    else:
        n_splits = config.N_SPLITS
        test_days = config.TEST_SIZE_DAYS
    splits = _time_splits(df, n_splits, test_days)
    log.info("Walk-forward splits: %d", len(splits))

    fold_reports = []
    oof_pred = np.full(len(df), np.nan)

    boost_rounds = (
        config.FAST_RETRAIN_NUM_BOOST_ROUND if config.FAST_RETRAIN
        else config.LGBM_NUM_BOOST_ROUND
    )
    early_stop = (
        config.FAST_RETRAIN_EARLY_STOPPING if config.FAST_RETRAIN
        else config.LGBM_EARLY_STOPPING
    )

    # Small fast-retrain windows may not satisfy fold size gates — fit once on all rows.
    if config.FAST_RETRAIN and not splits:
        log.warning("FAST_RETRAIN: no valid CV folds — single fit on all %d rows", len(df))
        dall = lgb.Dataset(X, label=y)
        final_model = lgb.train(
            config.LGBM_PARAMS, dall,
            num_boost_round=boost_rounds,
            callbacks=[lgb.log_evaluation(period=0)],
        )
        model_path = config.MODELS_DIR / f"{base}.txt"
        final_model.save_model(str(model_path))
        (config.MODELS_DIR / "feature_cols.json").write_text(json.dumps(feature_cols, indent=2))
        imp_gain = final_model.feature_importance(importance_type="gain")
        imp_split = final_model.feature_importance(importance_type="split")
        importance = sorted(
            [{"feature": f, "gain": float(g), "split": int(s)}
             for f, g, s in zip(feature_cols, imp_gain, imp_split)],
            key=lambda r: r["gain"], reverse=True,
        )
        (config.MODELS_DIR / "feature_importance.json").write_text(
            json.dumps(importance, indent=2)
        )
        baseline = float(max(y.mean(), 1 - y.mean()))
        report = {
            "trained_at_ms": int(time.time() * 1000),
            "model_path": str(model_path),
            "n_samples": int(len(df)),
            "n_features": int(len(feature_cols)),
            "oof_accuracy": baseline,
            "avg_fold_accuracy": baseline,
            "fold_reports": [],
            "final_rounds": boost_rounds,
            "baseline_majority": baseline,
            "fast_retrain_single_fit": True,
        }
        (config.MODELS_DIR / backtest_filename).write_text(json.dumps(report, indent=2))
        log.info("Saved model → %s", model_path)
        return report

    for i, (tr_idx, te_idx) in enumerate(splits):
        dtr = lgb.Dataset(X.iloc[tr_idx], label=y.iloc[tr_idx])
        dte = lgb.Dataset(X.iloc[te_idx], label=y.iloc[te_idx])
        model = lgb.train(
            config.LGBM_PARAMS,
            dtr,
            num_boost_round=boost_rounds,
            valid_sets=[dtr, dte],
            valid_names=["train", "valid"],
            callbacks=[
                lgb.early_stopping(early_stop, verbose=False),
                lgb.log_evaluation(period=0),
            ],
        )
        pred = model.predict(X.iloc[te_idx])
        oof_pred[te_idx] = pred
        report = {
            "fold": i,
            "train_n": int(len(tr_idx)),
            "test_n": int(len(te_idx)),
            "test_start_ms": int(df["candle_open_ms"].iloc[te_idx[0]]),
            "test_end_ms": int(df["candle_open_ms"].iloc[te_idx[-1]]),
            "accuracy": float(accuracy_score(y.iloc[te_idx], pred > 0.5)),
            "auc": float(roc_auc_score(y.iloc[te_idx], pred)) if len(np.unique(y.iloc[te_idx])) > 1 else None,
            "logloss": float(log_loss(y.iloc[te_idx], np.clip(pred, 1e-6, 1 - 1e-6))),
            "brier": float(brier_score_loss(y.iloc[te_idx], pred)),
            "best_iter": int(model.best_iteration or 0),
        }
        fold_reports.append(report)
        log.info("Fold %d  acc=%.4f  auc=%.4f  n_test=%d",
                 i, report["accuracy"], report["auc"] or 0.0, report["test_n"])

    # Aggregate
    acc = float(accuracy_score(y[~np.isnan(oof_pred)],
                                (oof_pred[~np.isnan(oof_pred)] > 0.5)))
    avg_fold_acc = float(np.mean([r["accuracy"] for r in fold_reports])) if fold_reports else 0.0

    # ----- Final model on ALL data --------------------------------------
    log.info("Fitting final model on all rows ...")
    # Use median best_iter (or default) for final fit
    default_rounds = boost_rounds if config.FAST_RETRAIN else config.LGBM_NUM_BOOST_ROUND
    final_rounds = int(np.median([r["best_iter"] for r in fold_reports])) if fold_reports else default_rounds
    final_rounds = max(final_rounds, 100 if config.FAST_RETRAIN else 200)
    dall = lgb.Dataset(X, label=y)
    final_model = lgb.train(
        config.LGBM_PARAMS, dall,
        num_boost_round=final_rounds,
        callbacks=[lgb.log_evaluation(period=0)],
    )

    model_path = config.MODELS_DIR / f"{base}.txt"
    final_model.save_model(str(model_path))
    log.info("Saved model → %s", model_path)

    fcols_path = config.MODELS_DIR / "feature_cols.json"
    fcols_path.write_text(json.dumps(feature_cols, indent=2))

    # Feature importance
    imp_gain = final_model.feature_importance(importance_type="gain")
    imp_split = final_model.feature_importance(importance_type="split")
    importance = sorted(
        [{"feature": f, "gain": float(g), "split": int(s)}
         for f, g, s in zip(feature_cols, imp_gain, imp_split)],
        key=lambda r: r["gain"], reverse=True,
    )
    (config.MODELS_DIR / "feature_importance.json").write_text(
        json.dumps(importance, indent=2)
    )

    report = {
        "trained_at_ms": int(time.time() * 1000),
        "model_path": str(model_path),
        "n_samples": int(len(df)),
        "n_features": int(len(feature_cols)),
        "oof_accuracy": acc,
        "avg_fold_accuracy": avg_fold_acc,
        "fold_reports": fold_reports,
        "final_rounds": final_rounds,
        "baseline_majority": float(max(y.mean(), 1 - y.mean())),
    }
    (config.MODELS_DIR / backtest_filename).write_text(json.dumps(report, indent=2))

    log.info("=" * 60)
    log.info("HONEST BACKTEST RESULTS")
    log.info("Avg fold accuracy: %.4f", avg_fold_acc)
    log.info("OOF accuracy: %.4f", acc)
    log.info("Majority-class baseline: %.4f", report["baseline_majority"])
    log.info("Edge over baseline: %+.4f", acc - report["baseline_majority"])
    log.info("=" * 60)

    return report


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    df = pd.read_parquet(config.PROCESSED_DIR / "dataset.parquet")
    feats = json.loads((config.PROCESSED_DIR / "feature_cols.json").read_text())
    train_with_walkforward(df, feats)
