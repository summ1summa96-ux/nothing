"""Download N days of 1-second BTCUSDT klines from Binance public archive.

Usage:
    python -m scripts.download_history --days 90
"""
from __future__ import annotations

import argparse
import logging

from data.downloader import download_range


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--days", type=int, default=90,
                        help="How many days back to download (default 90)")
    parser.add_argument("--workers", type=int, default=6,
                        help="Parallel download workers (default 6)")
    parser.add_argument("--force", action="store_true",
                        help="Re-download even if cached")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s")

    res = download_range(args.days, max_workers=args.workers, force=args.force)
    print(f"\nDownloaded: {len(res['ok'])}  Cached: {len(res['cached'])}  Failed: {len(res['fail'])}")
    if res["fail"]:
        print("\nFailures:")
        for d, msg in res["fail"]:
            print(f"  {d.date()}: {msg}")


if __name__ == "__main__":
    main()
