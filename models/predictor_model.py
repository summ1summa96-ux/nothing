"""Wraps a trained LightGBM booster for live inference.

Loads model + feature column order from disk. Single predict() method takes a
dict of features and returns (probability_up, predicted_direction, confidence).
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

import config

log = logging.getLogger(__name__)


class PredictorModel:
    def __init__(self):
        self._lock = threading.RLock()
        self.model: lgb.Booster | None = None
        self.feature_cols: list[str] = []
        self.version: str = "untrained"
        self._load()

    def _load(self):
        with self._lock:
            mpath = config.MODELS_DIR / f"{config.MODEL_NAME}.txt"
            fpath = config.MODELS_DIR / "feature_cols.json"
            if not mpath.exists() or not fpath.exists():
                log.warning("No model on disk yet — predictions will be skipped")
                self.model = None
                self.feature_cols = []
                self.version = "untrained"
                return
            self.model = lgb.Booster(model_file=str(mpath))
            self.feature_cols = json.loads(fpath.read_text())
            self.version = f"{config.MODEL_NAME}-{int(mpath.stat().st_mtime)}"
            log.info("Loaded model %s with %d features", self.version, len(self.feature_cols))

    def reload(self):
        self._load()

    def is_ready(self) -> bool:
        return self.model is not None

    def predict(self, feats: dict) -> dict:
        """Return prediction dict given a feature dict.

        Missing features are filled with 0.0. Extra features are dropped.
        Returns: {proba_up, pred_dir, confidence, model_version}.
        """
        with self._lock:
            if self.model is None:
                return {"proba_up": 0.5, "pred_dir": 0, "confidence": 0.0,
                        "model_version": "untrained", "ready": False}
            x = np.array([[float(feats.get(c, 0.0)) for c in self.feature_cols]])
            p = float(self.model.predict(x)[0])
            return {
                "proba_up": p,
                "pred_dir": 1 if p >= 0.5 else 0,
                "confidence": float(abs(p - 0.5) * 2),
                "model_version": self.version,
                "ready": True,
                "low_confidence": abs(p - 0.5) < config.MIN_CONFIDENCE_EDGE,
            }
