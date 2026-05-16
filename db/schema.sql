-- SQLite schema for the live prediction loop.
-- Created automatically by db/init.py on first run.

PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

-- One row per prediction made by the live system
CREATE TABLE IF NOT EXISTS predictions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    candle_open_ms  INTEGER NOT NULL,         -- candle open time in ms (UTC)
    predicted_at_ms INTEGER NOT NULL,         -- when we made the prediction
    seconds_into    INTEGER NOT NULL,         -- should be ~90
    pred_dir        INTEGER NOT NULL,         -- 1=UP, 0=DOWN
    pred_proba      REAL    NOT NULL,         -- model probability of UP
    confidence      REAL    NOT NULL,         -- abs(proba - 0.5) * 2
    open_price      REAL    NOT NULL,         -- candle open price
    price_at_pred   REAL    NOT NULL,         -- live price at prediction moment
    model_version   TEXT    NOT NULL,
    features_json   TEXT,                     -- snapshot of features used
    -- filled in when candle closes:
    close_price     REAL,
    actual_dir      INTEGER,
    correct         INTEGER,                  -- 1/0
    closed_at_ms    INTEGER,
    UNIQUE(candle_open_ms)
);

CREATE INDEX IF NOT EXISTS idx_predictions_open ON predictions(candle_open_ms);
CREATE INDEX IF NOT EXISTS idx_predictions_correct ON predictions(correct);

-- Live candles (1s) buffered for current 5m candle. Cleared periodically.
CREATE TABLE IF NOT EXISTS live_seconds (
    candle_open_ms  INTEGER NOT NULL,    -- the 5m candle this 1s belongs to
    sec_open_ms     INTEGER NOT NULL,    -- the 1s candle open time
    open            REAL    NOT NULL,
    high            REAL    NOT NULL,
    low             REAL    NOT NULL,
    close           REAL    NOT NULL,
    volume          REAL    NOT NULL,
    trades          INTEGER NOT NULL,
    PRIMARY KEY (candle_open_ms, sec_open_ms)
);

-- Top-of-book snapshots, sampled every ORDERBOOK_SNAPSHOT_INTERVAL_S
CREATE TABLE IF NOT EXISTS orderbook (
    ts_ms           INTEGER PRIMARY KEY,      -- snapshot timestamp
    candle_open_ms  INTEGER NOT NULL,         -- the 5m candle this belongs to
    bid_price       REAL    NOT NULL,
    ask_price       REAL    NOT NULL,
    spread          REAL    NOT NULL,
    bid_vol_top5    REAL    NOT NULL,         -- sum of top 5 bid sizes
    ask_vol_top5    REAL    NOT NULL,
    bid_vol_top20   REAL    NOT NULL,
    ask_vol_top20   REAL    NOT NULL,
    imbalance_top5  REAL    NOT NULL,         -- (bid - ask) / (bid + ask)
    imbalance_top20 REAL    NOT NULL,
    raw_json        TEXT                       -- full snapshot for offline analysis
);

CREATE INDEX IF NOT EXISTS idx_orderbook_candle ON orderbook(candle_open_ms);

-- A trail of failure-mode analysis: what did the model get wrong and what
-- features were active at the time? Drives the auto-feedback / retrain loop.
CREATE TABLE IF NOT EXISTS failures (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    prediction_id   INTEGER NOT NULL,
    candle_open_ms  INTEGER NOT NULL,
    notes           TEXT,
    feature_diffs   TEXT,                     -- JSON: features vs recent-correct avg
    created_at_ms   INTEGER NOT NULL,
    FOREIGN KEY (prediction_id) REFERENCES predictions(id)
);

-- Aggregate model performance over rolling windows, refreshed periodically
CREATE TABLE IF NOT EXISTS performance_windows (
    window_label    TEXT PRIMARY KEY,         -- 'last_50', 'last_200', 'last_1000', 'today'
    total           INTEGER NOT NULL,
    correct         INTEGER NOT NULL,
    accuracy        REAL    NOT NULL,
    avg_proba_correct REAL,
    avg_proba_wrong REAL,
    updated_at_ms   INTEGER NOT NULL
);

-- Track each retraining event
CREATE TABLE IF NOT EXISTS retrains (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at_ms   INTEGER NOT NULL,
    finished_at_ms  INTEGER,
    n_samples       INTEGER,
    new_model_path  TEXT,
    backtest_acc    REAL,
    notes           TEXT
);

-- Pattern memory: every finalized candle stored for k-NN lookup
CREATE TABLE IF NOT EXISTS pattern_memory (
    candle_open_ms     INTEGER PRIMARY KEY,
    hour_of_week       INTEGER NOT NULL,       -- 0=Mon 00:00 UTC ... 167=Sun 23:00 UTC
    features_json      TEXT NOT NULL,          -- full feature dict at second 90
    actual_dir         INTEGER NOT NULL,       -- 1=UP, 0=DOWN
    was_correct        INTEGER NOT NULL,       -- 1 if main model was right
    pred_proba         REAL NOT NULL           -- main model's UP probability
);

CREATE INDEX IF NOT EXISTS idx_pm_bucket
    ON pattern_memory(hour_of_week, candle_open_ms);
