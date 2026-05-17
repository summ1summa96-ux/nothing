"""Pattern memory — second-by-second learning that never modifies the main model.

Every finalized candle is stored as a (features, outcome) row in SQLite, tagged
with its hour-of-week bucket (0-167) so predictions look up only candles from
the same time-of-day context. At prediction time, the live predictor calls
`predict_from_memory()` which finds the K nearest neighbors in feature space
WITHIN the same hour-of-week bucket and returns their UP/DOWN consensus.

This is combined with the main model's prediction via weighted blending.

Order book and tape features are stored and used here even though the main
LightGBM model wasn't trained on them.
"""
from __future__ import annotations

import json
import logging
import threading
from collections import defaultdict

import numpy as np

import db

log = logging.getLogger(__name__)


class PatternMemory:
    # How many neighbors to consult for a memory-based prediction
    K_NEIGHBORS = 50
    # Minimum candles in a bucket before memory predictions become useful
    MIN_BUCKET_SIZE = 30
    # Maximum candles to keep per bucket (rolling window per time-zone slot)
    MAX_BUCKET_SIZE = 2000
    # Weight given to memory prediction vs main model (0.0 = ignore memory,
    # 1.0 = ignore main model). 0.35 means main model = 65%, memory = 35%.
    MEMORY_BLEND_WEIGHT = 0.35
    # Distance metric scaling — features with bigger variance shouldn't
    # dominate distance. We z-score features using rolling stats.
    REBUILD_STATS_EVERY_N_INSERTS = 50

    def __init__(self):
        self._lock = threading.RLock()
        # In-memory cache of recent candles per bucket for fast lookup
        # bucket_id (0-167) -> list of (feature_dict, actual_dir, candle_open_ms)
        self._buckets: dict[int, list[dict]] = defaultdict(list)
        # Feature means/stds for z-score distance (computed periodically)
        self._feature_means: dict[str, float] = {}
        self._feature_stds: dict[str, float] = {}
        self._inserts_since_stats: int = 0
        self._initialized = False

    def initialize(self):
        """Load any existing memory from DB on startup."""
        if self._initialized:
            return
        with self._lock:
            try:
                with db.connect() as conn:
                    rows = conn.execute("""
                        SELECT hour_of_week, features_json, actual_dir, candle_open_ms
                          FROM pattern_memory
                         ORDER BY candle_open_ms ASC
                    """).fetchall()
                for r in rows:
                    try:
                        feats = json.loads(r["features_json"] or "{}")
                    except Exception:  # noqa: BLE001
                        continue
                    bucket = int(r["hour_of_week"])
                    self._buckets[bucket].append({
                        "features": feats,
                        "actual_dir": int(r["actual_dir"]),
                        "candle_open_ms": int(r["candle_open_ms"]),
                    })
                self._rebuild_stats()
                log.info(
                    "Pattern memory loaded: %d candles across %d buckets",
                    sum(len(v) for v in self._buckets.values()),
                    len(self._buckets),
                )
            except Exception as e:  # noqa: BLE001
                log.warning("Pattern memory init failed: %s", e)
            self._initialized = True

    # ------------------------------------------------------------------
    # Storage — called after every finalized candle
    # ------------------------------------------------------------------

    def remember_candle(
        self,
        features: dict,
        actual_dir: int,
        candle_open_ms: int,
        was_correct: bool,
        pred_proba: float,
    ):
        """Store a finalized candle for future memory-based predictions."""
        if not features:
            return

        # Compute hour-of-week bucket from the candle timestamp
        hour_of_week = self._hour_of_week(candle_open_ms)

        # Persist to DB (copy features without internal keys)
        store_feats = {
            k: v for k, v in features.items() if not str(k).startswith("_")
        }

        try:
            with db.connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO pattern_memory
                      (candle_open_ms, hour_of_week, features_json,
                       actual_dir, was_correct, pred_proba)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(candle_open_ms),
                        int(hour_of_week),
                        json.dumps(
                            {
                                k: float(v)
                                if isinstance(v, (int, float, bool))
                                else 0.0
                                for k, v in store_feats.items()
                                if isinstance(v, (int, float, bool))
                            }
                        ),
                        int(actual_dir),
                        1 if was_correct else 0,
                        float(pred_proba),
                    ),
                )
                conn.commit()
        except Exception as e:  # noqa: BLE001
            log.warning("Pattern memory persist failed: %s", e)

        # In-memory cache uses full feature dict (including OB/tape scalars)
        with self._lock:
            self._buckets[hour_of_week].append({
                "features": store_feats,
                "actual_dir": int(actual_dir),
                "candle_open_ms": int(candle_open_ms),
            })
            # Cap bucket size — keep most recent
            if len(self._buckets[hour_of_week]) > self.MAX_BUCKET_SIZE:
                self._buckets[hour_of_week] = self._buckets[hour_of_week][
                    -self.MAX_BUCKET_SIZE :
                ]

            self._inserts_since_stats += 1
            if self._inserts_since_stats >= self.REBUILD_STATS_EVERY_N_INSERTS:
                self._inserts_since_stats = 0
                self._rebuild_stats()

        log.debug(
            "PATTERN MEM  hour_of_week=%d  bucket_size=%d  outcome=%s  "
            "pred_was=%s  conf=%.3f",
            hour_of_week,
            len(self._buckets[hour_of_week]),
            "UP" if actual_dir else "DOWN",
            "CORRECT" if was_correct else "WRONG",
            abs(pred_proba - 0.5) * 2,
        )

    # ------------------------------------------------------------------
    # Prediction — called at second 90 of each new candle
    # ------------------------------------------------------------------

    def predict_from_memory(self, features: dict, candle_open_ms: int) -> dict:
        """Return the K-nearest-neighbors UP probability for this candle.

        Looks up only candles from the SAME hour-of-week bucket so morning
        patterns never leak into evening predictions and vice versa.
        """
        hour_of_week = self._hour_of_week(candle_open_ms)

        with self._lock:
            bucket = list(self._buckets[hour_of_week])

        if len(bucket) < self.MIN_BUCKET_SIZE:
            return {
                "memory_proba_up": 0.5,
                "memory_confidence": 0.0,
                "memory_n_neighbors": 0,
                "memory_bucket_size": len(bucket),
                "hour_of_week": hour_of_week,
                "ready": False,
            }

        # Compute z-score distance to every candle in bucket
        # Only use features that exist in both query and stored candle AND
        # have a non-zero std (constant features carry no info)
        useful_feats = [
            k
            for k, v in features.items()
            if isinstance(v, (int, float))
            and not str(k).startswith("_")
            and k in self._feature_stds
            and self._feature_stds[k] > 1e-9
        ]
        if not useful_feats:
            return {
                "memory_proba_up": 0.5,
                "memory_confidence": 0.0,
                "memory_n_neighbors": 0,
                "memory_bucket_size": len(bucket),
                "hour_of_week": hour_of_week,
                "ready": False,
            }

        # Build query vector
        q = np.array(
            [
                (float(features[k]) - self._feature_means[k]) / self._feature_stds[k]
                for k in useful_feats
            ]
        )

        # Build matrix of stored candles
        rows = []
        labels = []
        for entry in bucket:
            try:
                f = entry["features"]
                vec = np.array(
                    [
                        (float(f.get(k, self._feature_means[k])) - self._feature_means[k])
                        / self._feature_stds[k]
                        for k in useful_feats
                    ]
                )
                rows.append(vec)
                labels.append(entry["actual_dir"])
            except (TypeError, ValueError, KeyError):
                continue
        if not rows:
            return {
                "memory_proba_up": 0.5,
                "memory_confidence": 0.0,
                "memory_n_neighbors": 0,
                "memory_bucket_size": len(bucket),
                "hour_of_week": hour_of_week,
                "ready": False,
            }

        M = np.vstack(rows)
        labels = np.array(labels)

        # L2 distance from query to each stored candle
        diffs = M - q[None, :]
        dists = np.sqrt((diffs * diffs).sum(axis=1))

        # Take K nearest
        k = min(self.K_NEIGHBORS, len(dists))
        idx = np.argpartition(dists, k - 1)[:k]
        neighbor_labels = labels[idx]
        neighbor_dists = dists[idx]

        # Distance-weighted vote (closer neighbors count more)
        weights = 1.0 / (neighbor_dists + 0.5)
        weights = weights / weights.sum()
        proba_up = float((neighbor_labels * weights).sum())

        return {
            "memory_proba_up": proba_up,
            "memory_confidence": abs(proba_up - 0.5) * 2,
            "memory_n_neighbors": k,
            "memory_bucket_size": len(bucket),
            "hour_of_week": hour_of_week,
            "ready": True,
        }

    def blend(self, main_proba_up: float, memory_result: dict) -> dict:
        """Blend main-model prediction with memory-based prediction.

        If memory isn't ready yet (insufficient bucket data), returns main
        prediction unchanged.
        """
        if not memory_result.get("ready"):
            return {
                "proba_up": main_proba_up,
                "main_proba_up": main_proba_up,
                "memory_proba_up": memory_result.get("memory_proba_up", 0.5),
                "blend_weight_used": 0.0,
                "memory_n_neighbors": memory_result.get("memory_n_neighbors", 0),
                "hour_of_week": memory_result.get("hour_of_week", -1),
            }
        mem_p = memory_result["memory_proba_up"]
        # Scale memory weight by how much data the bucket has (more data = trust memory more)
        bucket_size = memory_result["memory_bucket_size"]
        size_factor = min(1.0, bucket_size / 200.0)
        effective_weight = self.MEMORY_BLEND_WEIGHT * size_factor

        blended = (1 - effective_weight) * main_proba_up + effective_weight * mem_p
        return {
            "proba_up": float(blended),
            "main_proba_up": float(main_proba_up),
            "memory_proba_up": float(mem_p),
            "blend_weight_used": float(effective_weight),
            "memory_n_neighbors": memory_result["memory_n_neighbors"],
            "hour_of_week": memory_result["hour_of_week"],
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _hour_of_week(candle_open_ms: int) -> int:
        """Hour-of-week (0=Mon 00:00 UTC, 167=Sun 23:00 UTC)."""
        import datetime as dt

        d = dt.datetime.fromtimestamp(
            candle_open_ms / 1000, tz=dt.timezone.utc
        )
        return d.weekday() * 24 + d.hour

    def _rebuild_stats(self):
        """Recompute feature means and stds across all stored candles."""
        all_candles = []
        for bucket in self._buckets.values():
            all_candles.extend(bucket)
        if len(all_candles) < 20:
            return
        # Discover feature names from the most recent candle (most complete)
        feat_keys: set[str] = set()
        for c in all_candles[-100:]:
            for fk in c["features"]:
                if not str(fk).startswith("_"):
                    feat_keys.add(fk)
        sums: dict[str, float] = defaultdict(float)
        sumsq: dict[str, float] = defaultdict(float)
        counts: dict[str, int] = defaultdict(int)
        for c in all_candles:
            for k in feat_keys:
                v = c["features"].get(k)
                if isinstance(v, (int, float)) and not (np.isnan(v) or np.isinf(v)):
                    sums[k] += v
                    sumsq[k] += v * v
                    counts[k] += 1
        new_means = {}
        new_stds = {}
        for k in feat_keys:
            if counts[k] >= 20:
                mean = sums[k] / counts[k]
                var = max(sumsq[k] / counts[k] - mean * mean, 0.0)
                new_means[k] = mean
                new_stds[k] = max(np.sqrt(var), 1e-9)
        self._feature_means = new_means
        self._feature_stds = new_stds

    def status(self) -> dict:
        with self._lock:
            return {
                "total_candles": sum(len(v) for v in self._buckets.values()),
                "buckets_with_data": len(self._buckets),
                "buckets_ready": sum(
                    1 for v in self._buckets.values() if len(v) >= self.MIN_BUCKET_SIZE
                ),
                "feature_stats_size": len(self._feature_means),
            }
