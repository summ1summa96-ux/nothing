"""Live predictor — train/serve parity, no confidence gating.

Per 5-min candle:
  1. Buffer 1s klines keyed by parent 5m candle open.
  2. At second 90: build the full feature dict by calling the SAME functions
     used in training (`_intra_features`, `add_sequence_features`, ..., plus
     `add_interaction_features`), then merge in orderbook delta features and
     aggressive-trade tape features.
  3. Persist prediction.
  4. At candle close: compute actual direction, write outcome, and on a wrong
     prediction log a feature-diff failure row.
  5. Retraining trigger fires after RETRAIN_EVERY_N_PREDICTIONS new labels.

No confidence gating — the model predicts every candle. The probability is
exposed raw so the dashboard can colour bets by edge.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import defaultdict

import numpy as np
import pandas as pd

import config
import db
from data.aggregator import _intra_features
from features.engineer import (
    add_sequence_features,
    add_lag_features,
    add_regime_features,
    add_interaction_features,
    add_time_features,
)
from live.rest_quote import fetch_5m_kline, fetch_1s_klines
from models.pattern_memory import PatternMemory
from models.predictor_model import PredictorModel

log = logging.getLogger(__name__)


def candle_open_for_ms(ts_ms: int) -> int:
    bucket = config.CANDLE_SECONDS * 1000
    return (ts_ms // bucket) * bucket


def _nan_safe(v):
    """Replace NaN/Inf with None for JSON-serialization to DB."""
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


class LivePredictor:
    """Buffers 1s candles, fires predictions at second 90, finalizes at close."""

    def __init__(self, orderbook_recorder=None, tape_recorder=None):
        self.model = PredictorModel()
        self.pattern_memory = PatternMemory()
        self.pattern_memory.initialize()
        self.ob = orderbook_recorder
        self.tape = tape_recorder
        self._lock = threading.RLock()
        self._buffers: dict[int, list[dict]] = defaultdict(list)
        self._predicted: dict[int, bool] = {}
        self._predicted_ids: dict[int, int] = {}
        self._stop = threading.Event()
        self._tick_thread: threading.Thread | None = None
        # Cross-candle history: a list of dicts, each = a closed 5m candle's
        # intra-feature dump. Drives sequence/lag/regime features at predict time.
        self._closed_history: list[dict] = []
        self._max_history = 500
        # latest live price for the dashboard
        self.latest_price: float | None = None
        self.latest_price_ts: int = 0
        self._n_new_labels_since_retrain = 0
        self._reload_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Bootstrap history (optional — call before start() if you have a
    # processed dataset on disk to warm up rolling/regime features).
    # ------------------------------------------------------------------

    def bootstrap_history_from_parquet(self, parquet_path: str | None = None):
        """Load the last ~500 candles from the processed training set
        so rolling/regime features aren't NaN for the first few hours."""
        from pathlib import Path

        path = parquet_path or (config.PROCESSED_DIR / "dataset.parquet")
        if not Path(path).exists():
            log.info("No dataset.parquet — skipping history bootstrap")
            return
        try:
            df = pd.read_parquet(path)
            df = df.sort_values("candle_open_ms").tail(self._max_history)
            for _, row in df.iterrows():
                self._closed_history.append(row.to_dict())
            log.info("Bootstrapped %d candles of history", len(self._closed_history))
        except Exception as e:  # noqa: BLE001
            log.warning("History bootstrap failed: %s", e)

    def bootstrap_current_candle_buffer(self) -> int:
        """After deploy/restart: refill 1s buffer from Binance REST (WS alone starts at 0)."""
        now_ms = int(time.time() * 1000)
        cur = candle_open_for_ms(now_ms)
        end_ms = min(now_ms - 1000, cur + config.CANDLE_SECONDS * 1000 - 1000)
        if end_ms <= cur:
            return 0
        rows = fetch_1s_klines(cur, config.SYMBOL, end_ms=end_ms)
        if not rows:
            return 0
        with self._lock:
            existing = {int(r["sec_open_ms"]) for r in self._buffers.get(cur, [])}
            added = 0
            for sec in rows:
                ts = int(sec["sec_open_ms"])
                if ts in existing:
                    continue
                self._buffers[cur].append(sec)
                existing.add(ts)
                added += 1
            self._buffers[cur].sort(key=lambda r: r["sec_open_ms"])
            if self._buffers[cur]:
                last = self._buffers[cur][-1]
                self.latest_price = float(last["close"])
                self.latest_price_ts = int(last["sec_open_ms"])
        if added:
            log.info(
                "REST backfill: %d × 1s bars for candle %s (buffer now %d)",
                added,
                cur,
                len(self._buffers.get(cur, [])),
            )
        sec_into = (now_ms - cur) // 1000
        if (
            added
            and sec_into >= config.PREDICT_AT_SECOND
            and sec_into <= 120
            and cur not in self._predicted
            and len(self._buffers.get(cur, [])) >= config.PREDICT_AT_SECOND - 5
        ):
            self._fire_prediction(cur, sec_into)
        return added

    # ------------------------------------------------------------------
    # WS callbacks
    # ------------------------------------------------------------------

    def on_kline_1s(self, payload: dict):
        k = payload.get("k") or {}
        if not k:
            return
        is_closed = bool(k.get("x", False))
        if not is_closed:
            try:
                self.latest_price = float(k["c"])
                self.latest_price_ts = int(k["T"])
            except (KeyError, TypeError, ValueError):
                pass
            return

        try:
            sec = {
                "sec_open_ms": int(k["t"]),
                "open": float(k["o"]),
                "high": float(k["h"]),
                "low": float(k["l"]),
                "close": float(k["c"]),
                "volume": float(k["v"]),
                "quote_volume": float(k.get("q", 0.0)),
                "count": int(k.get("n", 0)),
                "taker_buy_volume": float(k.get("V", 0.0)),
                "taker_buy_quote_volume": float(k.get("Q", 0.0)),
            }
        except (KeyError, TypeError, ValueError):
            return

        self.latest_price = sec["close"]
        self.latest_price_ts = sec["sec_open_ms"]

        parent = candle_open_for_ms(sec["sec_open_ms"])
        with self._lock:
            self._buffers[parent].append(sec)

        try:
            db.insert_live_second({
                "candle_open_ms": parent,
                "sec_open_ms": sec["sec_open_ms"],
                "open": sec["open"], "high": sec["high"],
                "low": sec["low"], "close": sec["close"],
                "volume": sec["volume"], "trades": sec["count"],
            })
        except Exception as e:  # noqa: BLE001
            log.debug("live_seconds insert: %s", e)

    # ------------------------------------------------------------------
    # Tick loop
    # ------------------------------------------------------------------

    def start(self):
        if self._tick_thread and self._tick_thread.is_alive():
            return
        try:
            n = db.reconcile_finalized_outcomes(120)
            if n:
                log.info("Startup: fixed %d stale prediction outcomes", n)
        except Exception as e:  # noqa: BLE001
            log.warning("Startup outcome reconcile failed: %s", e)
        self._stop.clear()
        self._tick_thread = threading.Thread(target=self._tick_loop,
                                              daemon=True,
                                              name="live-predictor")
        self._tick_thread.start()
        if config.MODEL_RELOAD_INTERVAL_S > 0 and (
            self._reload_thread is None or not self._reload_thread.is_alive()
        ):
            self._reload_thread = threading.Thread(
                target=self._model_reload_loop,
                daemon=True,
                name="model-reload",
            )
            self._reload_thread.start()

    def stop(self):
        self._stop.set()

    def _model_reload_loop(self):
        """Pick up new LightGBM files after hourly cloud retrain without restart."""
        interval = max(30, int(config.MODEL_RELOAD_INTERVAL_S))
        while not self._stop.is_set():
            try:
                self.model.reload()
            except Exception as e:  # noqa: BLE001
                log.warning("Model reload failed: %s", e)
            self._stop.wait(interval)

    def _tick_loop(self):
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as e:  # noqa: BLE001
                log.exception("tick error: %s", e)
            time.sleep(1.0)

    def _tick(self):
        now_ms = int(time.time() * 1000)
        current_candle = candle_open_for_ms(now_ms)
        seconds_into = (now_ms - current_candle) // 1000

        with self._lock:
            # Predict for current candle at second 90 if we have enough buffer
            if (seconds_into >= config.PREDICT_AT_SECOND
                    and current_candle not in self._predicted
                    and len(self._buffers.get(current_candle, [])) >= config.PREDICT_AT_SECOND - 5):
                self._fire_prediction(current_candle, seconds_into)

            # Finalize any candle whose end has passed
            for cand_ms in list(self._predicted.keys()):
                if cand_ms + config.CANDLE_SECONDS * 1000 + 2000 < now_ms:
                    self._finalize_candle(cand_ms)

            if seconds_into % 30 == 0:
                self._backfill_db_pending(now_ms)
                self._backfill_missed_predictions(now_ms)

            # GC old buffers (only candles already finalized)
            cutoff = current_candle - 2 * config.CANDLE_SECONDS * 1000
            for cm in list(self._buffers.keys()):
                if cm < cutoff and cm not in self._predicted:
                    del self._buffers[cm]

    # ------------------------------------------------------------------
    # Feature builder — must match training exactly
    # ------------------------------------------------------------------

    def _build_features_at_90s(self, candle_open_ms: int) -> dict | None:
        secs = self._buffers.get(candle_open_ms, [])
        if not secs:
            return None
        secs_sorted = sorted(secs, key=lambda r: r["sec_open_ms"])
        secs_window = secs_sorted[: config.PREDICT_AT_SECOND]
        if not secs_window:
            return None

        # 1) Intra-candle features from the first 90s buffer
        df = pd.DataFrame(secs_window)
        intra = _intra_features(df)
        f90 = {f"f90_{k}": v for k, v in intra.items()}

        # 2) Build the synthetic row + history for cross-candle features.
        # Current row = a placeholder so cross-candle features (which only use
        # PREVIOUS candle stats via shift(>=1)) can be computed properly.
        canon_open = self._candle_open_price(candle_open_ms, secs_window)
        current_row = {"candle_open_ms": candle_open_ms,
                       "open": canon_open,
                       "close": canon_open}  # placeholder
        current_row.update(intra)
        for k, v in f90.items():
            current_row[k] = v

        synthetic_df = pd.DataFrame(self._closed_history + [current_row])
        synthetic_df = add_sequence_features(synthetic_df)
        synthetic_df = add_lag_features(synthetic_df)
        synthetic_df = add_regime_features(synthetic_df)
        synthetic_df = add_interaction_features(synthetic_df)
        synthetic_df = add_time_features(synthetic_df)
        last_row = synthetic_df.iloc[-1].to_dict()

        # 3) Make sure f90_ overrides survive the merge above
        last_row.update(f90)

        # 4) Orderbook snapshot features (instant book state)
        if self.ob is not None:
            try:
                last_row.update(self.ob.snapshot_features())
                last_row.update(self.ob.delta_features_for_candle(candle_open_ms))
            except Exception as e:  # noqa: BLE001
                log.debug("OB features failed: %s", e)
        # Legacy DB-derived OB features (kept for compatibility / historical)
        try:
            last_row.update(db.orderbook_features_for_candle(candle_open_ms))
        except Exception as e:  # noqa: BLE001
            log.debug("OB DB features failed: %s", e)

        # 5) Aggressive-trade tape features
        if self.tape is not None:
            try:
                last_row.update(self.tape.features_for_candle(candle_open_ms))
            except Exception as e:  # noqa: BLE001
                log.debug("Tape features failed: %s", e)

        return last_row

    def _fire_prediction(self, candle_open_ms: int, seconds_into: int):
        secs = sorted(
            self._buffers.get(candle_open_ms, []),
            key=lambda r: r["sec_open_ms"],
        )
        secs_window = secs[: config.PREDICT_AT_SECOND]

        feats = self._build_features_at_90s(candle_open_ms)
        if not feats:
            return
        if not self.model.is_ready():
            log.info("Model not ready — will retry prediction for candle %d", candle_open_ms)
            return

        # Main model prediction
        result = self.model.predict(feats)
        main_proba = float(result["proba_up"])

        # Memory-based prediction from same hour-of-week bucket
        mem_result = self.pattern_memory.predict_from_memory(feats, candle_open_ms)
        blended = self.pattern_memory.blend(main_proba, mem_result)

        # Override result with blended probability
        result["proba_up"] = blended["proba_up"]
        result["pred_dir"] = 1 if blended["proba_up"] >= 0.5 else 0
        result["confidence"] = float(abs(blended["proba_up"] - 0.5) * 2)
        result["main_proba_up"] = blended["main_proba_up"]
        result["memory_proba_up"] = blended["memory_proba_up"]
        result["memory_blend_weight"] = blended["blend_weight_used"]
        result["memory_n_neighbors"] = blended["memory_n_neighbors"]
        result["hour_of_week"] = blended["hour_of_week"]

        open_price = self._candle_open_price(candle_open_ms, secs_window)
        price_now = self.latest_price or open_price

        # Sanitize for JSON / SQLite (drop NaN/Inf, drop non-scalar)
        clean_feats = {}
        for k, v in feats.items():
            if isinstance(v, (int, float, bool)):
                cv = _nan_safe(float(v))
                if cv is not None:
                    clean_feats[k] = cv
        # So pattern_memory can log main-model proba after blend (pred_proba in row is blended)
        clean_feats["_main_proba_up"] = main_proba

        proba_up = _nan_safe(float(result["proba_up"]))
        if proba_up is None:
            proba_up = _nan_safe(main_proba) or 0.5
        pred_dir = 1 if proba_up >= 0.5 else 0
        confidence = float(abs(proba_up - 0.5) * 2)

        row = {
            "candle_open_ms": candle_open_ms,
            "predicted_at_ms": int(time.time() * 1000),
            "seconds_into": int(seconds_into),
            "pred_dir": pred_dir,
            "pred_proba": proba_up,
            "confidence": confidence,
            "open_price": float(open_price),
            "price_at_pred": float(price_now),
            "model_version": result["model_version"],
            "features_json": json.dumps(clean_feats),
        }
        pid = db.insert_prediction(row)
        self._predicted[candle_open_ms] = True
        self._predicted_ids[candle_open_ms] = pid
        log.info("PRED candle=%s sec=%d  p_up=%.4f  pred=%s  conf=%.3f",
                 candle_open_ms, seconds_into, row["pred_proba"],
                 "UP" if row["pred_dir"] else "DOWN", row["confidence"])

    # ------------------------------------------------------------------
    # Finalization & failure analysis
    # ------------------------------------------------------------------

    def _backfill_missed_predictions(self, now_ms: int) -> None:
        """Fill gaps when tick was broken (last ~4 candles if buffer still on disk)."""
        current = candle_open_for_ms(now_ms)
        lookback = 4
        cm = current - lookback * config.CANDLE_SECONDS * 1000
        while cm <= current:
            if self._get_prediction(cm) is not None or cm in self._predicted:
                cm += config.CANDLE_SECONDS * 1000
                continue
            sec_into = int((now_ms - cm) // 1000)
            if sec_into >= config.PREDICT_AT_SECOND and len(
                self._buffers.get(cm, [])
            ) >= config.PREDICT_AT_SECOND - 5:
                self._fire_prediction(cm, min(sec_into, 120))
            cm += config.CANDLE_SECONDS * 1000

    def _backfill_db_pending(self, now_ms: int) -> None:
        """Close out DB rows stuck pending when WS buffer was incomplete."""
        try:
            rows = db.recent_predictions(30)
        except Exception as e:  # noqa: BLE001
            log.debug("pending backfill list failed: %s", e)
            return
        for row in rows:
            if row.get("actual_dir") is not None:
                continue
            cm = int(row["candle_open_ms"])
            if cm + config.CANDLE_SECONDS * 1000 + 30_000 > now_ms:
                continue
            self._finalize_candle(cm)
        try:
            db.reconcile_finalized_outcomes(30)
        except Exception as e:  # noqa: BLE001
            log.debug("periodic reconcile failed: %s", e)

    def _candle_open_price(self, candle_open_ms: int, secs: list[dict]) -> float:
        """Canonical candle open: first 1s row at bucket start, else Binance 5m REST."""
        for row in sorted(secs, key=lambda r: r["sec_open_ms"]):
            if int(row["sec_open_ms"]) == int(candle_open_ms):
                return float(row["open"])
        if secs:
            return float(sorted(secs, key=lambda r: r["sec_open_ms"])[0]["open"])
        ohlc = fetch_5m_kline(candle_open_ms, config.SYMBOL)
        return float(ohlc["open"]) if ohlc else 0.0

    def _canonical_candle_ohlc(
        self, candle_open_ms: int, now_ms: int | None = None
    ) -> dict | None:
        """Authoritative 5m OHLC for outcomes — Binance REST first, dense buffer fallback."""
        now_ms = now_ms or int(time.time() * 1000)
        candle_end = candle_open_ms + config.CANDLE_SECONDS * 1000
        # Binance may lag a few seconds after bucket close.
        if now_ms < candle_end + 3000:
            return None

        retries = 4 if now_ms < candle_end + 15_000 else 2
        ohlc = fetch_5m_kline(
            candle_open_ms,
            config.SYMBOL,
            retries=retries,
            retry_delay_s=0.75,
        )
        if ohlc:
            return ohlc

        secs = sorted(
            self._buffers.get(candle_open_ms, []),
            key=lambda r: r["sec_open_ms"],
        )
        if len(secs) >= 280:
            intra = _intra_features(pd.DataFrame(secs))
            return {
                "open": float(intra["open"]),
                "high": float(intra["high"]),
                "low": float(intra["low"]),
                "close": float(intra["close"]),
                "source": "buffer",
            }
        return None

    def _finalize_candle(self, candle_open_ms: int):
        now_ms = int(time.time() * 1000)
        ohlc = self._canonical_candle_ohlc(candle_open_ms, now_ms)
        if not ohlc:
            if candle_open_ms + config.CANDLE_SECONDS * 1000 + 45_000 > now_ms:
                return
            log.warning(
                "Cannot finalize candle %d: no REST kline and buffer=%d secs",
                candle_open_ms,
                len(self._buffers.get(candle_open_ms, [])),
            )
            return

        open_price = float(ohlc["open"])
        close_price = float(ohlc["close"])
        actual_dir = 1 if close_price > open_price else 0
        intra = {
            "open": open_price,
            "close": close_price,
            "high": float(ohlc.get("high", open_price)),
            "low": float(ohlc.get("low", open_price)),
            "candle_open_ms": candle_open_ms,
        }
        if ohlc.get("source") == "buffer":
            log.info(
                "Finalize candle %d via 1s buffer (%d secs); REST unavailable",
                candle_open_ms,
                len(self._buffers.get(candle_open_ms, [])),
            )
        else:
            log.info("Finalize candle %d via Binance 5m REST", candle_open_ms)

        pid = self._predicted_ids.get(candle_open_ms)
        row_pred = self._get_prediction(candle_open_ms)
        if row_pred is None:
            # Avoid re-entering finalize every tick when prediction row is missing.
            self._predicted.pop(candle_open_ms, None)
            self._predicted_ids.pop(candle_open_ms, None)
            return
        correct = int(row_pred["pred_dir"] == actual_dir)
        db.finalize_prediction(
            candle_open_ms, open_price, close_price, actual_dir, correct
        )
        log.info("DONE candle=%s open=%.2f close=%.2f actual=%s pred=%s -> %s",
                 candle_open_ms, open_price, close_price,
                 "UP" if actual_dir else "DOWN",
                 "UP" if row_pred["pred_dir"] else "DOWN",
                 "OK" if correct else "WRONG")

        # Store this candle in pattern memory for future k-NN lookups.
        try:
            feats = json.loads(row_pred.get("features_json") or "{}")
            main_p = feats.pop("_main_proba_up", None)
            if main_p is not None:
                pred_proba_main = float(main_p)
            else:
                pred_proba_main = float(row_pred.get("pred_proba", 0.5))
            self.pattern_memory.remember_candle(
                features=feats,
                actual_dir=actual_dir,
                candle_open_ms=candle_open_ms,
                was_correct=bool(correct),
                pred_proba=pred_proba_main,
            )
        except Exception as e:  # noqa: BLE001
            log.debug("pattern memory store: %s", e)

        if not correct and pid:
            try:
                feats = json.loads(row_pred.get("features_json") or "{}")
                diffs = self._compute_feature_diffs(feats)
                db.insert_failure(pid, candle_open_ms,
                                   notes="auto: wrong direction",
                                   feature_diffs=diffs)
            except Exception as e:  # noqa: BLE001
                log.debug("failure log: %s", e)

        # Append to closed history
        intra["candle_open_ms"] = candle_open_ms
        self._closed_history.append(intra)
        if len(self._closed_history) > self._max_history:
            self._closed_history = self._closed_history[-self._max_history:]

        self._n_new_labels_since_retrain += 1
        if (self._n_new_labels_since_retrain >= config.RETRAIN_EVERY_N_PREDICTIONS
                and self._n_new_labels_since_retrain >= config.MIN_PREDICTIONS_BEFORE_RETRAIN):
            self._n_new_labels_since_retrain = 0
            threading.Thread(target=self._maybe_retrain, daemon=True).start()

        # Finalized once — stop tick loop from re-running DB + pattern memory every second.
        self._predicted.pop(candle_open_ms, None)
        self._predicted_ids.pop(candle_open_ms, None)
        self._buffers.pop(candle_open_ms, None)

    def _get_prediction(self, candle_open_ms: int) -> dict | None:
        with db.connect() as conn:
            r = conn.execute(
                "SELECT * FROM predictions WHERE candle_open_ms = ?",
                (candle_open_ms,)
            ).fetchone()
            return dict(r) if r else None

    def _compute_feature_diffs(self, current_features: dict) -> dict:
        with db.connect() as conn:
            rows = conn.execute("""
                SELECT features_json FROM predictions
                 WHERE correct = 1
                 ORDER BY candle_open_ms DESC LIMIT 50
            """).fetchall()
        if not rows:
            return {}
        sums: dict[str, float] = defaultdict(float)
        counts: dict[str, int] = defaultdict(int)
        for r in rows:
            try:
                feats = json.loads(r["features_json"] or "{}")
            except Exception:  # noqa: BLE001
                continue
            for k, v in feats.items():
                if isinstance(v, (int, float)) and not (np.isnan(v) or np.isinf(v)):
                    sums[k] += v
                    counts[k] += 1
        means = {k: sums[k] / counts[k] for k in sums if counts[k] > 0}
        diffs = {}
        for k, v in current_features.items():
            if isinstance(v, (int, float)) and k in means:
                diffs[k] = {"current": v, "avg_correct": means[k],
                             "delta": v - means[k]}
        return dict(sorted(diffs.items(),
                            key=lambda kv: abs(kv[1]["delta"]),
                            reverse=True)[:15])

    def _maybe_retrain(self):
        log.info("Retrain trigger reached (hook for online retrain)")
        # Online retrain hook — implement separately in scripts/retrain_online.py

    # ------------------------------------------------------------------
    # Dashboard hooks
    # ------------------------------------------------------------------

    def status(self) -> dict:
        now_ms = int(time.time() * 1000)
        cur = candle_open_for_ms(now_ms)
        with self._lock:
            sec_count = len(self._buffers.get(cur, []))
            predicted = cur in self._predicted
        return {
            "now_ms": now_ms,
            "current_candle_open_ms": cur,
            "seconds_into_candle": (now_ms - cur) // 1000,
            "buffered_seconds": sec_count,
            "predicted_this_candle": predicted,
            "latest_price": self.latest_price,
            "model_ready": self.model.is_ready(),
            "model_version": self.model.version,
            "closed_history_len": len(self._closed_history),
            "tape_health": self.tape.health() if self.tape else None,
            "pattern_memory": self.pattern_memory.status(),
        }
