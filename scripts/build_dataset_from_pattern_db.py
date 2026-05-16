"""Build dataset directly from btc-pattern-ai-complete sqlite source.

Uses *this* project's feature code (`data.aggregator` + `features.engineer`)
while bypassing `storage/raw/*.csv` to avoid huge temporary disk usage.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import pandas as pd

import config
from data.aggregator import _features_at_90s, _intra_features
from features.engineer import build_features


def _safe_array(val: str | None, length: int = 300) -> list[float]:
    if not val:
        return [0.0] * length
    try:
        arr = json.loads(val)
        if not isinstance(arr, list):
            return [0.0] * length
        out = []
        for i in range(length):
            x = arr[i] if i < len(arr) else 0.0
            try:
                out.append(float(x))
            except (TypeError, ValueError):
                out.append(0.0)
        return out
    except json.JSONDecodeError:
        return [0.0] * length


def _clip(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _group_from_arrays(candle_open_ms: int, open_px: float, path: list[float],
                       vol: list[float], cvd: list[float]) -> pd.DataFrame:
    rows = []
    prev_close = open_px
    prev_cvd = 0.0
    for sec in range(300):
        ts = candle_open_ms + sec * 1000
        close_px = open_px * (1.0 + path[sec])
        open_1s = prev_close
        high_1s = max(open_1s, close_px)
        low_1s = min(open_1s, close_px)
        volume = max(0.0, vol[sec])
        delta = cvd[sec] - prev_cvd
        taker_buy = _clip((volume + delta) / 2.0, 0.0, volume)
        quote_volume = volume * close_px
        taker_buy_quote = taker_buy * close_px
        count = 1 if volume > 0 else 0
        rows.append(
            {
                "open_time": int(ts),
                "open": float(open_1s),
                "high": float(high_1s),
                "low": float(low_1s),
                "close": float(close_px),
                "volume": float(volume),
                "close_time": int(ts + 999),
                "quote_volume": float(quote_volume),
                "count": int(count),
                "taker_buy_volume": float(taker_buy),
                "taker_buy_quote_volume": float(taker_buy_quote),
                "ignore": 0.0,
            }
        )
        prev_close = close_px
        prev_cvd = cvd[sec]
    return pd.DataFrame(rows)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--src-db",
        default="/Users/dharanidharan/Downloads/btc-pattern-ai-complete/data/btc.db",
        help="Source sqlite path",
    )
    parser.add_argument(
        "--max-candles",
        type=int,
        default=0,
        help="If >0, keep only the last N candles (chronological) to cap RAM use",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    src_db = Path(args.src_db)
    if not src_db.exists():
        raise SystemExit(f"Missing source DB: {src_db}")

    conn = sqlite3.connect(str(src_db))
    cur = conn.cursor()
    cur.execute(
        "SELECT open_time, open, path_json, vol_json, cvd_json "
        "FROM candles_5m ORDER BY open_time"
    )

    rows_full = []
    rows_90 = []
    n = 0
    for open_time, open_px, path_json, vol_json, cvd_json in cur:
        if open_time is None or open_px is None:
            continue
        path = _safe_array(path_json, 300)
        vol = _safe_array(vol_json, 300)
        cvd = _safe_array(cvd_json, 300)
        grp = _group_from_arrays(int(open_time), float(open_px), path, vol, cvd)
        full = _intra_features(grp)
        full["candle_open_ms"] = int(open_time)
        f90 = _features_at_90s(grp)
        f90["candle_open_ms"] = int(open_time)
        rows_full.append(full)
        rows_90.append(f90)
        n += 1
        if n % 2000 == 0:
            logging.info("Processed candles: %d", n)

    conn.close()
    full_df = pd.DataFrame(rows_full)
    f90_df = pd.DataFrame(rows_90)
    raw = full_df.merge(f90_df, on="candle_open_ms").sort_values("candle_open_ms").reset_index(drop=True)
    raw["dt_utc"] = pd.to_datetime(raw["candle_open_ms"], unit="ms", utc=True)
    if args.max_candles and args.max_candles > 0:
        raw = raw.tail(int(args.max_candles)).reset_index(drop=True)
        logging.info("Capped to last %d candles → shape %s", int(args.max_candles), raw.shape)

    logging.info("Raw reconstructed shape: %s", raw.shape)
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

