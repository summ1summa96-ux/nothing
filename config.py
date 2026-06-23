"""Central config. Tweak here, don't hardcode elsewhere."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# ---- Paths --------------------------------------------------------------
STORAGE = ROOT / "storage"
RAW_DIR = STORAGE / "raw"
PROCESSED_DIR = STORAGE / "processed"
MODELS_DIR = STORAGE / "models"
ORDERBOOK_DIR = STORAGE / "orderbook"
PREDICTIONS_DIR = STORAGE / "predictions"

for d in (RAW_DIR, PROCESSED_DIR, MODELS_DIR, ORDERBOOK_DIR, PREDICTIONS_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ---- Database -----------------------------------------------------------
DB_PATH = STORAGE / "predictor.db"

# ---- Market -------------------------------------------------------------
SYMBOL = "BTCUSDT"
CANDLE_INTERVAL = "5m"
CANDLE_SECONDS = 300
PREDICT_AT_SECOND = 90

# ---- Binance data sources -----------------------------------------------
BINANCE_KLINES_BASE = "https://data.binance.vision/data/spot/daily/klines"
KLINE_INTERVAL_HISTORICAL = "1s"

# Live websocket
BINANCE_WS_BASE = "wss://stream.binance.com:9443/stream"
WS_STREAMS = [
    f"{SYMBOL.lower()}@kline_1s",
    f"{SYMBOL.lower()}@depth20@100ms",
    f"{SYMBOL.lower()}@aggTrade",
]

# ---- Feature sampling ---------------------------------------------------
# Fine-grained direction probe points (every 5s up to 90s, then coarser)
INTRA_SAMPLE_POINTS = [
    5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60,
    65, 70, 75, 80, 85, 90,
    105, 120, 135, 150, 165, 180, 210, 240, 270,
]

# Sub-windows for per-window statistics (start_s, end_s) — first 90s only
F90_SUBWINDOWS = [
    (0, 15), (15, 30), (30, 45), (45, 60), (60, 75), (75, 90),
    (0, 30), (30, 60), (60, 90),
    (0, 45), (45, 90),
    (0, 90),
]

# Cross-candle history depth
SEQ_LOOKBACK = 12
LAG_DEPTHS = (1, 2, 3, 4, 5, 6, 8, 12)
ROLLING_WINDOWS = (6, 12, 24, 48, 72, 144, 288)

# ---- Model --------------------------------------------------------------
TARGET = "next_dir"
MODEL_NAME = "lgbm_main"

N_SPLITS = 6
TEST_SIZE_DAYS = 5

LGBM_PARAMS = {
    "objective": "binary",
    "metric": ["binary_logloss", "auc"],
    "learning_rate": 0.025,
    "num_leaves": 127,
    "min_data_in_leaf": 150,
    "feature_fraction": 0.75,
    "bagging_fraction": 0.85,
    "bagging_freq": 5,
    "lambda_l1": 0.1,
    "lambda_l2": 1.0,
    "max_depth": -1,
    "verbose": -1,
    "num_threads": os.cpu_count() or 4,
}
LGBM_NUM_BOOST_ROUND = 4000
LGBM_EARLY_STOPPING = 150

# ---- Prediction calibration ---------------------------------------------
# User: no gating. Model predicts every candle. Probability shown raw.
MIN_CONFIDENCE_EDGE = 0.0
PREDICT_EVERY_CANDLE = True

# ---- Dashboard ----------------------------------------------------------
DASHBOARD_HOST = os.environ.get("DASHBOARD_HOST", "0.0.0.0")
# Railway / Render / Fly inject PORT; local default 5003
DASHBOARD_PORT = int(os.environ.get("PORT", os.environ.get("DASHBOARD_PORT", "5003")))
DASHBOARD_DEBUG = os.environ.get("DASHBOARD_DEBUG", "").lower() in ("1", "true", "yes")

# ---- Live system --------------------------------------------------------
ORDERBOOK_SNAPSHOT_INTERVAL_S = 1.0
ORDERBOOK_HIST_WINDOW_S = 90
WS_RECONNECT_DELAY_S = 3
HEARTBEAT_TIMEOUT_S = 30

# ---- AggTrade tape ------------------------------------------------------
AGGTRADE_KEEP_LAST_S = 90
LARGE_TRADE_QUANTILE = 0.90

# ---- Retraining ---------------------------------------------------------
RETRAIN_EVERY_N_PREDICTIONS = 1   # every candle
MIN_PREDICTIONS_BEFORE_RETRAIN = 200

# Full scratch retrain (scripts.auto_retrain_scheduler — hourly daemon)
RETRAIN_HISTORY_DAYS = int(os.environ.get("RETRAIN_HISTORY_DAYS", "90"))
RETRAIN_MAX_CANDLES = int(os.environ.get("RETRAIN_MAX_CANDLES", "12000"))
RETRAIN_PATTERN_TOP_K = 100
AUTO_RETRAIN_INTERVAL_S = int(os.environ.get("AUTO_RETRAIN_INTERVAL_S", "3600"))
AUTO_RETRAIN_INITIAL_DELAY_S = int(os.environ.get("AUTO_RETRAIN_INITIAL_DELAY_S", "0"))
# interval = every AUTO_RETRAIN_INTERVAL_S; session = once per UTC slot in RETRAIN_UTC_SLOTS
AUTO_RETRAIN_MODE = os.environ.get("AUTO_RETRAIN_MODE", "interval").strip().lower()
RETRAIN_UTC_SLOTS = os.environ.get("RETRAIN_UTC_SLOTS", "07:00,13:00,16:00,22:00")
RETRAIN_DOWNLOAD_WORKERS = int(os.environ.get("RETRAIN_DOWNLOAD_WORKERS", "6"))
RETRAIN_FORCE_DOWNLOAD = os.environ.get("RETRAIN_FORCE_DOWNLOAD", "1").lower() in ("1", "true", "yes")
RETRAIN_SKIP_PATTERN = os.environ.get("RETRAIN_SKIP_PATTERN", "").lower() in ("1", "true", "yes")
MODEL_RELOAD_INTERVAL_S = int(os.environ.get("MODEL_RELOAD_INTERVAL_S", "180"))

# Fast retrain (~2 min on a decent CPU): few days, small candle cap, light CV
FAST_RETRAIN = os.environ.get("FAST_RETRAIN", "").lower() in ("1", "true", "yes")
FAST_RETRAIN_N_SPLITS = int(os.environ.get("FAST_RETRAIN_N_SPLITS", "2"))
FAST_RETRAIN_TEST_DAYS = int(os.environ.get("FAST_RETRAIN_TEST_DAYS", "1"))
FAST_RETRAIN_NUM_BOOST_ROUND = int(os.environ.get("FAST_RETRAIN_NUM_BOOST_ROUND", "400"))
FAST_RETRAIN_EARLY_STOPPING = int(os.environ.get("FAST_RETRAIN_EARLY_STOPPING", "40"))
RETRAIN_SCHEDULER_POLL_S = 60
RETRAIN_SESSION_GRACE_MINUTES = 45  # trigger window after session close (UTC)

# Crypto liquidity sessions — close times in UTC (BTC is 24/7; volume follows these desks).
# Scheduler runs one full scratch retrain per session per UTC day when close time passes.
# Sessions sharing the same close_slot only trigger one retrain that day (e.g. Sydney + Shanghai at 07:00).
RETRAIN_SESSIONS = [
    {
        "id": "sydney",
        "label": "Sydney / Asia early",
        "open_utc": "22:00",
        "close_utc": "07:00",
        "close_slot": "07:00",
        "ist": "03:30–12:30",
    },
    {
        "id": "tokyo",
        "label": "Tokyo / Asia main",
        "open_utc": "00:00",
        "close_utc": "09:00",
        "close_slot": "09:00",
        "ist": "05:30–14:30",
    },
    {
        "id": "shanghai",
        "label": "Shanghai / China",
        "open_utc": "01:30",
        "close_utc": "07:00",
        "close_slot": "07:00",
        "ist": "07:00–12:30",
    },
    {
        "id": "london",
        "label": "London / Europe",
        "open_utc": "07:00",
        "close_utc": "16:00",
        "close_slot": "16:00",
        "ist": "12:30–21:30",
    },
    {
        "id": "new_york",
        "label": "New York / US",
        "open_utc": "13:00",
        "close_utc": "22:00",
        "close_slot": "22:00",
        "ist": "18:30–03:30",
    },
    {
        "id": "us_afterhours",
        "label": "US after-hours",
        "open_utc": "22:00",
        "close_utc": "00:00",
        "close_slot": "00:00",
        "ist": "03:30–05:30",
    },
]
