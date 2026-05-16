"""Import raw 1-second CSVs into this project from btc-pattern-ai-complete DB.

Source DB stores one 5m row with 300-point arrays:
  - path_json: relative price path vs candle open
  - vol_json:  per-second volume
  - cvd_json:  per-second cumulative volume delta

This script reconstructs Binance-like 1s kline CSV rows so the existing
`scripts.build_dataset` + `scripts.train` pipeline can run unchanged.
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import config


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


def _rebuild_rows_for_candle(open_time_ms: int, open_px: float, path: list[float],
                             vol: list[float], cvd: list[float]) -> list[list]:
    rows: list[list] = []
    prev_close = open_px
    prev_cvd = 0.0

    for sec in range(300):
        ts = open_time_ms + sec * 1000
        close_px = open_px * (1.0 + path[sec])
        open_1s = prev_close
        high_1s = max(open_1s, close_px)
        low_1s = min(open_1s, close_px)
        volume = max(0.0, vol[sec])

        # Approximate aggressor buy volume from CVD delta:
        #   delta = buy - sell, and buy + sell = volume  => buy=(volume+delta)/2.
        delta = cvd[sec] - prev_cvd
        taker_buy = _clip((volume + delta) / 2.0, 0.0, volume)

        quote_volume = volume * close_px
        taker_buy_quote = taker_buy * close_px
        count = 1 if volume > 0 else 0

        rows.append([
            int(ts),
            f"{open_1s:.8f}",
            f"{high_1s:.8f}",
            f"{low_1s:.8f}",
            f"{close_px:.8f}",
            f"{volume:.8f}",
            int(ts + 999),
            f"{quote_volume:.8f}",
            int(count),
            f"{taker_buy:.8f}",
            f"{taker_buy_quote:.8f}",
            "0",
        ])

        prev_close = close_px
        prev_cvd = cvd[sec]

    return rows


def run_import(src_db: Path, clean_raw: bool) -> dict:
    if not src_db.exists():
        raise FileNotFoundError(f"Missing source DB: {src_db}")

    config.RAW_DIR.mkdir(parents=True, exist_ok=True)
    if clean_raw:
        for p in config.RAW_DIR.glob(f"{config.SYMBOL}-1s-*.csv"):
            p.unlink(missing_ok=True)

    conn = sqlite3.connect(str(src_db))
    cur = conn.cursor()
    cur.execute(
        "SELECT open_time, open, path_json, vol_json, cvd_json "
        "FROM candles_5m ORDER BY open_time"
    )

    n_candles = 0
    n_seconds = 0
    n_days = 0
    current_day = None
    current_file = None
    current_writer = None

    for open_time, open_px, path_json, vol_json, cvd_json in cur:
        if open_time is None or open_px is None:
            continue
        path = _safe_array(path_json, 300)
        vol = _safe_array(vol_json, 300)
        cvd = _safe_array(cvd_json, 300)
        sec_rows = _rebuild_rows_for_candle(int(open_time), float(open_px), path, vol, cvd)
        day = datetime.fromtimestamp(int(open_time) / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

        if day != current_day:
            if current_file:
                current_file.close()
            out = config.RAW_DIR / f"{config.SYMBOL}-1s-{day}.csv"
            current_file = out.open("w", newline="")
            current_writer = csv.writer(current_file)
            current_day = day
            n_days += 1

        current_writer.writerows(sec_rows)
        n_candles += 1
        n_seconds += len(sec_rows)

    if current_file:
        current_file.close()
    conn.close()

    return {
        "days": n_days,
        "candles": n_candles,
        "seconds": n_seconds,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--src-db",
        default="/Users/dharanidharan/Downloads/btc-pattern-ai-complete/data/btc.db",
        help="Source sqlite path from btc-pattern-ai-complete",
    )
    parser.add_argument(
        "--clean-raw",
        action="store_true",
        help="Delete existing storage/raw/BTCUSDT-1s-*.csv before import",
    )
    args = parser.parse_args()

    stats = run_import(Path(args.src_db), clean_raw=args.clean_raw)
    print(f"Imported days: {stats['days']}")
    print(f"Imported 5m candles: {stats['candles']:,}")
    print(f"Rebuilt 1s rows: {stats['seconds']:,}")
    print(f"Raw dir: {config.RAW_DIR}")


if __name__ == "__main__":
    main()

