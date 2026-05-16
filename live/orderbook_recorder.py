"""Orderbook recorder.

depth20@100ms pushes a top-20 snapshot every 100ms.
  - Latest snapshot is kept in memory (with deeper level decomposition).
  - 1/sec snapshot written to SQLite (~86k rows/day).
  - Last ORDERBOOK_HIST_WINDOW_S seconds kept in memory for delta features
    (imbalance slope, bid replenishment rate, spread volatility, etc.).

Two feature surfaces are exposed:
  - snapshot_features() — instant book state
  - delta_features_for_candle(open_ms) — book dynamics over the first 90s
"""
from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque

import numpy as np

import db
import config

log = logging.getLogger(__name__)


def _candle_open_ms(ts_ms: int) -> int:
    bucket = config.CANDLE_SECONDS * 1000
    return (ts_ms // bucket) * bucket


def _snapshot_metrics(bid_levels, ask_levels) -> dict:
    bid_price = bid_levels[0][0]
    ask_price = ask_levels[0][0]
    spread = ask_price - bid_price
    mid = (bid_price + ask_price) / 2

    def cum(levels, k):
        return float(sum(q for _, q in levels[:k]))

    bid1 = cum(bid_levels, 1)
    ask1 = cum(ask_levels, 1)
    bid5 = cum(bid_levels, 5)
    ask5 = cum(ask_levels, 5)
    bid10 = cum(bid_levels, 10)
    ask10 = cum(ask_levels, 10)
    bid20 = cum(bid_levels, 20)
    ask20 = cum(ask_levels, 20)

    def imb(b, a):
        return (b - a) / (b + a) if (b + a) > 0 else 0.0

    # Distance-weighted "pressure" — sum of size / (distance to mid)
    bid_pressure = sum(q / max(mid - p, 1e-6) for p, q in bid_levels)
    ask_pressure = sum(q / max(p - mid, 1e-6) for p, q in ask_levels)

    return {
        "bid_price": bid_price,
        "ask_price": ask_price,
        "mid": mid,
        "spread": spread,
        "spread_bps": spread / mid * 10000 if mid > 0 else 0,
        "bid_vol_top1": bid1, "ask_vol_top1": ask1,
        "bid_vol_top5": bid5, "ask_vol_top5": ask5,
        "bid_vol_top10": bid10, "ask_vol_top10": ask10,
        "bid_vol_top20": bid20, "ask_vol_top20": ask20,
        "imbalance_top1": imb(bid1, ask1),
        "imbalance_top5": imb(bid5, ask5),
        "imbalance_top10": imb(bid10, ask10),
        "imbalance_top20": imb(bid20, ask20),
        "bid_pressure": bid_pressure,
        "ask_pressure": ask_pressure,
        "pressure_imbalance": imb(bid_pressure, ask_pressure),
    }


class OrderbookRecorder:
    def __init__(self):
        self._lock = threading.Lock()
        self._latest: dict | None = None
        self._writer_thread: threading.Thread | None = None
        self._stop = threading.Event()
        # Rolling buffer of snapshots (ts_ms, metrics_dict) for delta features.
        # Kept at ~10/sec but we sub-sample.
        self._history: deque = deque()
        self._last_hist_push: float = 0.0
        self._logged_first_depth: bool = False

    def on_depth(self, payload: dict):
        bids = payload.get("bids") or payload.get("b") or []
        asks = payload.get("asks") or payload.get("a") or []
        if not bids or not asks:
            return
        try:
            bid_levels = [(float(p), float(q)) for p, q in bids[:20]]
            ask_levels = [(float(p), float(q)) for p, q in asks[:20]]
        except (TypeError, ValueError):
            return

        metrics = _snapshot_metrics(bid_levels, ask_levels)
        now_ms = int(time.time() * 1000)
        metrics["ts_ms"] = now_ms
        metrics["raw_json"] = json.dumps({"b": bid_levels, "a": ask_levels})

        if not self._logged_first_depth:
            self._logged_first_depth = True
            log.info(
                "Orderbook depth snapshot OK · bid %.2f ask %.2f spread %.4f",
                metrics["bid_price"],
                metrics["ask_price"],
                metrics["spread"],
            )

        with self._lock:
            self._latest = metrics
            # Push to history every ~250ms (4 Hz is plenty for deltas)
            now_s = time.time()
            if now_s - self._last_hist_push >= 0.25:
                self._last_hist_push = now_s
                self._history.append(metrics)
                cutoff_ms = now_ms - (config.ORDERBOOK_HIST_WINDOW_S + 5) * 1000
                while self._history and self._history[0]["ts_ms"] < cutoff_ms:
                    self._history.popleft()

    def get_latest(self) -> dict | None:
        with self._lock:
            return dict(self._latest) if self._latest else None

    def summary_for_api(self) -> dict | None:
        """Same as latest but drop bulky raw_json for HTTP responses."""
        snap = self.get_latest()
        if not snap:
            return None
        return {k: v for k, v in snap.items() if k != "raw_json"}

    def snapshot_features(self) -> dict:
        snap = self.get_latest()
        if not snap:
            return {}
        return {
            f"ob_{k}": v for k, v in snap.items()
            if k not in ("ts_ms", "raw_json")
        }

    def delta_features_for_candle(self, candle_open_ms: int) -> dict:
        """Statistics over book dynamics during the first 90s of the candle."""
        end = candle_open_ms + config.PREDICT_AT_SECOND * 1000
        with self._lock:
            window = [s for s in self._history
                      if candle_open_ms <= s["ts_ms"] < end]

        if len(window) < 3:
            return self._empty_delta_features()

        imb5 = np.array([s["imbalance_top5"] for s in window])
        imb20 = np.array([s["imbalance_top20"] for s in window])
        spread = np.array([s["spread"] for s in window])
        bid5 = np.array([s["bid_vol_top5"] for s in window])
        ask5 = np.array([s["ask_vol_top5"] for s in window])
        bid20 = np.array([s["bid_vol_top20"] for s in window])
        ask20 = np.array([s["ask_vol_top20"] for s in window])
        press = np.array([s["pressure_imbalance"] for s in window])

        def stats(arr, prefix):
            return {
                f"{prefix}_mean": float(arr.mean()),
                f"{prefix}_std": float(arr.std()),
                f"{prefix}_min": float(arr.min()),
                f"{prefix}_max": float(arr.max()),
                f"{prefix}_first": float(arr[0]),
                f"{prefix}_last": float(arr[-1]),
                f"{prefix}_delta": float(arr[-1] - arr[0]),
            }

        out = {}
        out.update(stats(imb5, "obd_imb5"))
        out.update(stats(imb20, "obd_imb20"))
        out.update(stats(spread, "obd_spread"))
        out.update(stats(press, "obd_pressure_imb"))

        # Linear slope of imbalance — does book lean shift through the window?
        n = len(imb5)
        x = np.arange(n)
        try:
            slope_imb5 = float(np.polyfit(x, imb5, 1)[0])
            slope_imb20 = float(np.polyfit(x, imb20, 1)[0])
            slope_spread = float(np.polyfit(x, spread, 1)[0])
        except Exception:
            slope_imb5 = slope_imb20 = slope_spread = 0.0
        out["obd_imb5_slope"] = slope_imb5
        out["obd_imb20_slope"] = slope_imb20
        out["obd_spread_slope"] = slope_spread

        # Replenishment vs depletion — net change in bid/ask size
        out["obd_bid5_net_change"] = float(bid5[-1] - bid5[0])
        out["obd_ask5_net_change"] = float(ask5[-1] - ask5[0])
        out["obd_bid20_net_change"] = float(bid20[-1] - bid20[0])
        out["obd_ask20_net_change"] = float(ask20[-1] - ask20[0])
        out["obd_n_snapshots"] = float(n)

        return out

    @staticmethod
    def _empty_delta_features() -> dict:
        keys = []
        for grp in ("obd_imb5", "obd_imb20", "obd_spread", "obd_pressure_imb"):
            for suf in ("mean", "std", "min", "max", "first", "last", "delta"):
                keys.append(f"{grp}_{suf}")
        keys += [
            "obd_imb5_slope", "obd_imb20_slope", "obd_spread_slope",
            "obd_bid5_net_change", "obd_ask5_net_change",
            "obd_bid20_net_change", "obd_ask20_net_change",
            "obd_n_snapshots",
        ]
        return {k: 0.0 for k in keys}

    def start(self):
        if self._writer_thread and self._writer_thread.is_alive():
            return
        self._stop.clear()
        self._writer_thread = threading.Thread(target=self._writer_loop,
                                                daemon=True,
                                                name="ob-writer")
        self._writer_thread.start()

    def stop(self):
        self._stop.set()

    def _writer_loop(self):
        while not self._stop.is_set():
            time.sleep(config.ORDERBOOK_SNAPSHOT_INTERVAL_S)
            snap = self.get_latest()
            if not snap:
                continue
            try:
                # The DB store expects the original column names — match them
                row = {
                    "ts_ms": snap["ts_ms"],
                    "candle_open_ms": _candle_open_ms(snap["ts_ms"]),
                    "bid_price": snap["bid_price"],
                    "ask_price": snap["ask_price"],
                    "spread": snap["spread"],
                    "bid_vol_top5": snap["bid_vol_top5"],
                    "ask_vol_top5": snap["ask_vol_top5"],
                    "bid_vol_top20": snap["bid_vol_top20"],
                    "ask_vol_top20": snap["ask_vol_top20"],
                    "imbalance_top5": snap["imbalance_top5"],
                    "imbalance_top20": snap["imbalance_top20"],
                    "raw_json": snap.get("raw_json", ""),
                }
                db.insert_orderbook(row)
            except Exception as e:  # noqa: BLE001
                log.warning("OB write failed: %s", e)
