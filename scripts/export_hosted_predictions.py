#!/usr/bin/env python3
"""Export all predictions + performance from predictor.db to storage/exports/.

Run on Fly (remote DB) or locally:
  python -m scripts.export_hosted_predictions
  flyctl ssh console -a APP -C "cd /app && python -m scripts.export_hosted_predictions"
"""
from __future__ import annotations

import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import config
from db import store as db
from scripts.export_row_format import confidence_fields

EXPORT_DIR = config.STORAGE / "exports"
CSV_PATH = EXPORT_DIR / "hosted_predictions_full.csv"
JSON_PATH = EXPORT_DIR / "hosted_performance_report.json"
FAILURES_CSV = EXPORT_DIR / "hosted_failures.csv"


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


def export_predictions(conn: sqlite3.Connection) -> list[dict]:
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(
        "SELECT * FROM predictions ORDER BY candle_open_ms ASC"
    )]


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "id", "candle_open_ms", "candle_open_utc",
        "predicted_at_ms", "predicted_at_utc", "seconds_into",
        "pred_dir", "pred_label",
        "pred_proba", "pred_up_percent", "pred_down_percent",
        "confidence", "confidence_percent", "confidence_display",
        "confidence_tier", "trader_min_confidence_percent", "meets_trader_90pct",
        "open_price", "price_at_pred", "close_price",
        "actual_dir", "actual_label", "correct", "result_label",
        "closed_at_ms", "closed_at_utc", "model_version", "features_json_bytes",
    ]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            fj = r.get("features_json") or ""
            conf = confidence_fields(r["pred_proba"], r["confidence"])
            w.writerow({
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
                **conf,
                "open_price": r["open_price"],
                "price_at_pred": r["price_at_pred"],
                "close_price": r.get("close_price"),
                "actual_dir": r.get("actual_dir"),
                "actual_label": dir_label(r.get("actual_dir")),
                "correct": r.get("correct"),
                "result_label": result_label(r.get("correct")),
                "closed_at_ms": r.get("closed_at_ms"),
                "closed_at_utc": ms_to_utc(r.get("closed_at_ms")),
                "model_version": r["model_version"],
                "features_json_bytes": len(fj) if fj else 0,
            })


def write_failures(conn: sqlite3.Connection, path: Path) -> int:
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM failures ORDER BY created_at_ms ASC"
        )]
    except sqlite3.OperationalError:
        return 0
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = list(rows[0].keys()) + ["created_at_utc"]
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            r["created_at_utc"] = ms_to_utc(r.get("created_at_ms"))
            w.writerow(r)
    return len(rows)


def build_performance_report(rows: list[dict], app: str) -> dict:
    closed = [r for r in rows if r.get("correct") is not None]
    correct_n = sum(1 for r in closed if r.get("correct") == 1)
    report: dict = {
        "exported_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "app": app,
        "predictions_total": len(rows),
        "predictions_closed": len(closed),
        "predictions_pending": len(rows) - len(closed),
        "all_time_accuracy": (correct_n / len(closed)) if closed else 0.0,
        "all_time_correct": correct_n,
        "rolling_performance": db.performance_summary(),
        "failures_logged": 0,
    }
    bt_path = config.MODELS_DIR / "backtest_report.json"
    if bt_path.exists():
        try:
            report["backtest_report"] = json.loads(bt_path.read_text())
        except (OSError, json.JSONDecodeError):
            pass
    fi_path = config.MODELS_DIR / "feature_importance.json"
    if fi_path.exists():
        try:
            report["feature_importance_top20"] = json.loads(fi_path.read_text())[:20]
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    return report


def _app_name() -> str:
    import os
    if os.environ.get("FLY_APP_NAME"):
        return os.environ["FLY_APP_NAME"]
    fly_toml = config.ROOT / "fly.toml"
    if fly_toml.exists():
        for line in fly_toml.read_text().splitlines():
            if line.strip().startswith("app ="):
                return line.split("=", 1)[1].strip().strip('"')
    return "local"


def main() -> None:
    app = _app_name()

    db_path = config.DB_PATH
    if not db_path.exists():
        raise SystemExit(f"No database at {db_path}")

    conn = sqlite3.connect(db_path)
    n_fail = 0
    try:
        rows = export_predictions(conn)
        write_csv(rows, CSV_PATH)
        n_fail = write_failures(conn, FAILURES_CSV)
        report = build_performance_report(rows, app)
        report["failures_logged"] = n_fail
    finally:
        conn.close()

    JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    JSON_PATH.write_text(json.dumps(report, indent=2) + "\n")

    closed = report["predictions_closed"]
    acc = report["all_time_accuracy"]
    n_rows = len(rows)
    print(f"Wrote {n_rows} predictions → {CSV_PATH}")
    print(f"Wrote performance report → {JSON_PATH}")
    if n_fail:
        print(f"Wrote {n_fail} failure rows → {FAILURES_CSV}")
    print(f"Closed: {closed}/{len(rows)} | all-time accuracy: {acc:.2%}")


if __name__ == "__main__":
    main()
