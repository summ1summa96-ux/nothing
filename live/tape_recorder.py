"""In-memory aggressive trade tape.

Subscribes to btcusdt@aggTrade. Each aggregate trade has:
  - p: price, q: quantity, m: True if buyer was MAKER (i.e., aggressive SELL)
  - T: trade time ms

Rolling window kept in memory. When the live predictor fires at second 90,
it asks `features_for_candle(open_ms)` for a dump of tape statistics over
the first 90 seconds of the candle.

No database — tape is volatile by design. Features are produced live only.
The model will treat them as missing in historical training (LightGBM ok with
nan) and learn to use them after enough live retraining accumulates a labeled
dataset that includes them.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque

import numpy as np

import config

log = logging.getLogger(__name__)


class TapeRecorder:
    """Thread-safe rolling tape of aggressive trades."""

    def __init__(self):
        # Each entry: (T_ms, price, qty, is_aggressive_sell_bool)
        self._tape: deque = deque()
        self._lock = threading.RLock()
        # Rolling large-trade threshold computed from recent qtys
        self._qty_threshold: float = 0.0
        self._last_threshold_update: float = 0.0

    def on_agg_trade(self, payload: dict):
        try:
            T = int(payload["T"])
            p = float(payload["p"])
            q = float(payload["q"])
            # 'm' true means buyer is maker → AGGRESSIVE SELLER hit the bid
            is_aggressive_sell = bool(payload.get("m", False))
        except (KeyError, TypeError, ValueError):
            return
        with self._lock:
            self._tape.append((T, p, q, is_aggressive_sell))
            self._gc_expired(T)
            # Refresh large-trade threshold every ~5s
            now = time.time()
            if now - self._last_threshold_update > 5.0 and len(self._tape) > 100:
                qtys = np.fromiter((t[2] for t in self._tape), dtype=np.float64)
                self._qty_threshold = float(
                    np.quantile(qtys, config.LARGE_TRADE_QUANTILE)
                )
                self._last_threshold_update = now

    def _gc_expired(self, now_ms: int):
        keep_ms = config.AGGTRADE_KEEP_LAST_S * 1000 + 5000
        cutoff = now_ms - keep_ms
        while self._tape and self._tape[0][0] < cutoff:
            self._tape.popleft()

    # ------------------------------------------------------------------
    # Feature extraction
    # ------------------------------------------------------------------

    def features_for_candle(self, candle_open_ms: int) -> dict:
        """Tape features computed over the first 90s of the given candle."""
        start = candle_open_ms
        end = candle_open_ms + config.PREDICT_AT_SECOND * 1000

        with self._lock:
            trades = [t for t in self._tape if start <= t[0] < end]
            qty_thresh = self._qty_threshold

        if not trades:
            return self._empty_features()

        prices = np.array([t[1] for t in trades])
        qtys = np.array([t[2] for t in trades])
        sells = np.array([t[3] for t in trades])  # True = aggressive sell
        ts = np.array([t[0] for t in trades])

        buy_mask = ~sells
        sell_mask = sells

        buy_qty = float(qtys[buy_mask].sum())
        sell_qty = float(qtys[sell_mask].sum())
        total_qty = buy_qty + sell_qty
        n_trades = len(trades)
        n_buys = int(buy_mask.sum())
        n_sells = int(sell_mask.sum())

        out = {
            "tape_n_trades": float(n_trades),
            "tape_n_buys": float(n_buys),
            "tape_n_sells": float(n_sells),
            "tape_buy_qty": buy_qty,
            "tape_sell_qty": sell_qty,
            "tape_buy_qty_share": (buy_qty / total_qty) if total_qty > 0 else 0.5,
            "tape_ofi": (buy_qty - sell_qty) / (total_qty + 1e-9),
            "tape_trade_count_imbalance": (n_buys - n_sells) / max(n_trades, 1),
            "tape_avg_qty": float(qtys.mean()),
            "tape_max_qty": float(qtys.max()),
            "tape_std_qty": float(qtys.std()),
            "tape_avg_buy_qty": float(qtys[buy_mask].mean()) if n_buys else 0.0,
            "tape_avg_sell_qty": float(qtys[sell_mask].mean()) if n_sells else 0.0,
        }

        # Large-trade counts
        if qty_thresh > 0:
            large_mask = qtys >= qty_thresh
            out["tape_n_large_trades"] = float(int(large_mask.sum()))
            out["tape_n_large_buys"] = float(int((large_mask & buy_mask).sum()))
            out["tape_n_large_sells"] = float(int((large_mask & sell_mask).sum()))
            out["tape_large_buy_qty"] = float(qtys[large_mask & buy_mask].sum())
            out["tape_large_sell_qty"] = float(qtys[large_mask & sell_mask].sum())
            denom = out["tape_large_buy_qty"] + out["tape_large_sell_qty"] + 1e-9
            out["tape_large_ofi"] = (
                out["tape_large_buy_qty"] - out["tape_large_sell_qty"]
            ) / denom
        else:
            out["tape_n_large_trades"] = 0.0
            out["tape_n_large_buys"] = 0.0
            out["tape_n_large_sells"] = 0.0
            out["tape_large_buy_qty"] = 0.0
            out["tape_large_sell_qty"] = 0.0
            out["tape_large_ofi"] = 0.0

        # Time-sliced OFI: first 30s vs last 30s of the 90-s window
        mid1 = start + 30_000
        mid2 = start + 60_000
        slice_features = self._slice_ofi(ts, qtys, buy_mask, sell_mask,
                                          start, mid1, "first30")
        out.update(slice_features)
        slice_features = self._slice_ofi(ts, qtys, buy_mask, sell_mask,
                                          mid1, mid2, "mid30")
        out.update(slice_features)
        slice_features = self._slice_ofi(ts, qtys, buy_mask, sell_mask,
                                          mid2, end, "last30")
        out.update(slice_features)

        # Trade intensity (trades per second)
        out["tape_trade_intensity"] = n_trades / config.PREDICT_AT_SECOND

        # Price-impact proxy: net move / total qty
        price_move = prices[-1] - prices[0]
        out["tape_price_per_qty"] = price_move / (total_qty + 1e-9)

        # Sweep detection: trades at same ms timestamp
        unique_ts, counts = np.unique(ts, return_counts=True)
        out["tape_max_sweep_size"] = float(counts.max())
        out["tape_n_sweeps"] = float(int((counts >= 5).sum()))

        return out

    @staticmethod
    def _slice_ofi(ts, qtys, buy_mask, sell_mask, a, b, label):
        """OFI within a sub-window [a, b) of ms timestamps."""
        m = (ts >= a) & (ts < b)
        if not m.any():
            return {
                f"tape_buy_qty_{label}": 0.0,
                f"tape_sell_qty_{label}": 0.0,
                f"tape_ofi_{label}": 0.0,
                f"tape_n_trades_{label}": 0.0,
            }
        buy_q = float(qtys[m & buy_mask].sum())
        sell_q = float(qtys[m & sell_mask].sum())
        return {
            f"tape_buy_qty_{label}": buy_q,
            f"tape_sell_qty_{label}": sell_q,
            f"tape_ofi_{label}": (buy_q - sell_q) / (buy_q + sell_q + 1e-9),
            f"tape_n_trades_{label}": float(int(m.sum())),
        }

    @staticmethod
    def _empty_features() -> dict:
        """Return zero-filled feature dict so column shape is stable."""
        keys = [
            "tape_n_trades", "tape_n_buys", "tape_n_sells",
            "tape_buy_qty", "tape_sell_qty", "tape_buy_qty_share", "tape_ofi",
            "tape_trade_count_imbalance",
            "tape_avg_qty", "tape_max_qty", "tape_std_qty",
            "tape_avg_buy_qty", "tape_avg_sell_qty",
            "tape_n_large_trades", "tape_n_large_buys", "tape_n_large_sells",
            "tape_large_buy_qty", "tape_large_sell_qty", "tape_large_ofi",
            "tape_trade_intensity", "tape_price_per_qty",
            "tape_max_sweep_size", "tape_n_sweeps",
        ]
        for label in ("first30", "mid30", "last30"):
            keys += [
                f"tape_buy_qty_{label}", f"tape_sell_qty_{label}",
                f"tape_ofi_{label}", f"tape_n_trades_{label}",
            ]
        return {k: 0.0 for k in keys}

    def health(self) -> dict:
        with self._lock:
            return {
                "tape_size": len(self._tape),
                "qty_threshold": self._qty_threshold,
                "newest_age_s": (
                    (time.time() * 1000 - self._tape[-1][0]) / 1000
                    if self._tape else None
                ),
            }
