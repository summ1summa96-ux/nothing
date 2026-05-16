"""Download 1-second BTCUSDT klines from Binance's free public archive.

Binance hosts daily ZIP files at:
    https://data.binance.vision/data/spot/daily/klines/BTCUSDT/1s/
        BTCUSDT-1s-YYYY-MM-DD.zip

Each ZIP contains one CSV with columns:
    open_time, open, high, low, close, volume,
    close_time, quote_volume, count,
    taker_buy_volume, taker_buy_quote_volume, ignore

We download N days back (skipping today, since today's file isn't finalized
until UTC midnight).
"""
from __future__ import annotations

import io
import logging
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import requests
from tqdm import tqdm

import config

log = logging.getLogger(__name__)


KLINE_COLUMNS = [
    "open_time", "open", "high", "low", "close", "volume",
    "close_time", "quote_volume", "count",
    "taker_buy_volume", "taker_buy_quote_volume", "ignore",
]


def daily_url(date: datetime) -> str:
    ds = date.strftime("%Y-%m-%d")
    return (f"{config.BINANCE_KLINES_BASE}/{config.SYMBOL}/"
            f"{config.KLINE_INTERVAL_HISTORICAL}/"
            f"{config.SYMBOL}-{config.KLINE_INTERVAL_HISTORICAL}-{ds}.zip")


def daily_path(date: datetime) -> Path:
    ds = date.strftime("%Y-%m-%d")
    return config.RAW_DIR / f"{config.SYMBOL}-1s-{ds}.zip"


def daily_csv_path(date: datetime) -> Path:
    """Path of the extracted CSV (for reuse by the aggregator)."""
    ds = date.strftime("%Y-%m-%d")
    return config.RAW_DIR / f"{config.SYMBOL}-1s-{ds}.csv"


def date_range_back(days: int) -> list[datetime]:
    """Return UTC dates: yesterday, day-before, ... (skip today)."""
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0,
                                               microsecond=0)
    return [today - timedelta(days=i + 1) for i in range(days)]


def download_one(date: datetime, force: bool = False,
                 extract: bool = True) -> tuple[datetime, bool, str]:
    """Download one daily ZIP. Returns (date, ok, msg)."""
    zpath = daily_path(date)
    cpath = daily_csv_path(date)
    if not force and cpath.exists():
        return date, True, "cached"

    url = daily_url(date)
    try:
        # Retry up to 3 times with backoff
        last_exc = None
        for attempt in range(3):
            try:
                r = requests.get(url, timeout=60, stream=True)
                if r.status_code == 404:
                    return date, False, "404 (data not available)"
                r.raise_for_status()
                content = r.content
                break
            except requests.RequestException as e:
                last_exc = e
                time.sleep(2 ** attempt)
        else:
            return date, False, f"download failed: {last_exc}"

        zpath.write_bytes(content)

        if extract:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                names = zf.namelist()
                if not names:
                    return date, False, "empty zip"
                with zf.open(names[0]) as f:
                    cpath.write_bytes(f.read())
            # We can delete the ZIP after extracting to save space
            zpath.unlink(missing_ok=True)
        return date, True, "ok"
    except Exception as e:  # noqa: BLE001
        return date, False, f"error: {e}"


def download_range(days: int, max_workers: int = 6,
                   force: bool = False) -> dict:
    """Download `days` days of history. Parallel."""
    dates = date_range_back(days)
    results = {"ok": [], "fail": [], "cached": []}

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(download_one, d, force): d for d in dates}
        with tqdm(total=len(dates), desc="Downloading 1s klines",
                  unit="day") as pbar:
            for fut in as_completed(futs):
                date, ok, msg = fut.result()
                if ok and msg == "cached":
                    results["cached"].append(date)
                elif ok:
                    results["ok"].append(date)
                else:
                    results["fail"].append((date, msg))
                    log.warning("Failed %s: %s", date.date(), msg)
                pbar.update(1)

    return results


def list_local_csvs() -> list[Path]:
    return sorted(config.RAW_DIR.glob(f"{config.SYMBOL}-1s-*.csv"))


if __name__ == "__main__":
    # Smoke test: download yesterday only
    logging.basicConfig(level=logging.INFO)
    res = download_range(1)
    print(res)
