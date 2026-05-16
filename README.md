# BTC 5-Minute Direction Predictor

A complete pipeline that downloads 1-second BTCUSDT data from Binance, engineers
intra-candle features, trains ML models to predict the direction (UP/DOWN) of the
next 5-minute candle, runs live predictions 90 seconds into each new candle,
records the orderbook, learns from failures, and surfaces everything on a
dashboard at `http://localhost:5003`.

---

## What this build does differently

You asked the AI to find **all patterns and signals without restriction** —
pure pattern → UP/DOWN connections, no cross-thinking about what "should"
work. So this version:

- Computes **~1,500+ features per candle** from the first 90 seconds — direction
  probes every 5 seconds, statistical fingerprints (mean / std / skew / kurt /
  autocorr / Hurst proxy) across **12 overlapping sub-windows**, order-flow
  proxies (taker-buy aggression early vs late, strong-buy/sell second counts,
  jump detectors), path geometry (efficiency, crossings of open, reversal
  timing), VWAP/TWAP deviations, volume entropy, and more.
- **Encodes the last 8 candles as a bitmask** so the model can lookup any
  arbitrary 8-candle color pattern as a single integer feature.
- **Records the aggressive-trade tape** (Binance aggTrade stream) and dumps
  OFI, large-trade counts, sweep detection, and time-sliced order flow into
  the feature dict at prediction time.
- **Tracks orderbook deltas** over the prediction window — imbalance slope,
  bid/ask replenishment rate, spread volatility.
- **Lag features at depths 1–12** (1 hour of memory) and **rolling stats over
  6/12/24/48/72/144/288 candles** (30min through 24h) for every base series.
- **No confidence gating.** The model predicts every candle. The probability
  is shown raw on the dashboard; the model decides where its edge is.
- The leakage firewall stays intact — only features measurable at second 90
  of the current candle (plus previous-candle history) enter the model.

The training pipeline uses **walk-forward CV** (6 expanding folds, 5-day test
slices) so accuracy estimates are honest. LightGBM handles missing values
natively, so live-only features (tape, OB deltas) can be merged in even
though historical training doesn't have them — they activate once you've
accumulated enough live-labeled data and the auto-retrain fires.

If the model finds a real edge in this feature surface, walk-forward CV will
show it (a few percent above the majority-class baseline). If it doesn't,
that's also a real answer — most retail "patterns" are noise.

---

## What it does

1. **Downloads** 1-second klines for BTCUSDT for the last N days from Binance's
   public data archive (`data.binance.vision`). Free, no API key.
2. **Aggregates** 1s bars into 5-minute candles, but keeps a rich feature set
   describing what happened *inside* each 5m candle (first-N-seconds direction,
   path-shape stats, volume bursts, reversal seconds, etc.).
3. **Engineers** ~80 features per candle including the patterns you described
   (opening-color continuation, sequence patterns), volatility regime, time-of-day,
   volume profile, and more.
4. **Trains** a LightGBM gradient-booster (primary) and an LSTM (optional)
   with **walk-forward cross-validation** — no look-ahead bias.
5. **Live predicts**: connects to Binance's websocket, buffers the first 90
   seconds of each new 5m candle, computes features, and outputs a prediction
   (UP/DOWN + probability).
6. **Records orderbook** snapshots every 1s for live feature enrichment.
7. **Learns from failures**: every prediction + outcome is logged. A nightly
   retrain ingests recent labeled data.
8. **Dashboard** at `localhost:5003` shows live price, predictions, rolling
   accuracy, recent candle outcomes, orderbook depth, and feature importance.

---

## Setup

Requires Python 3.10+. Tested on Linux/macOS/WSL.

```bash
cd btc_predictor
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

---

## Running the full pipeline

### Step 1 — Download historical data (3 months)
```bash
python -m scripts.download_history --days 90
```
This downloads ~90 days of 1-second BTCUSDT klines into `storage/raw/`.
Each daily ZIP is ~30–80 MB; total ~3–7 GB. Be patient.

### Step 2 — Aggregate 1s → 5m with intra-candle features
```bash
python -m scripts.build_dataset
```
Outputs `storage/processed/dataset.parquet`.

### Step 3 — Train models with walk-forward CV
```bash
python -m scripts.train
```
Outputs model artifacts to `storage/models/` and a backtest report to
`storage/models/backtest_report.json`. **Read the backtest report carefully**.

### Step 4 — Start live prediction + orderbook recorder + dashboard
```bash
python run.py
```
This spins up three background workers in one process:

- Websocket client: subscribes to `btcusdt@kline_1s` and `btcusdt@depth20`
- Live predictor: fires a prediction 90s into each new 5m candle, logs result
  when candle closes
- Flask dashboard on `http://localhost:5003`

Open the dashboard in a browser.

---

## File map

```
btc_predictor/
├── config.py                      # All tunable knobs
├── run.py                         # Orchestrator (live + dashboard)
├── scripts/
│   ├── download_history.py        # Step 1
│   ├── build_dataset.py           # Step 2
│   └── train.py                   # Step 3
├── data/
│   ├── downloader.py              # Binance public archive client
│   └── aggregator.py              # 1s → 5m + intra-candle features
├── features/
│   └── engineer.py                # Cross-candle features (sequences, regimes)
├── models/
│   ├── trainer.py                 # LightGBM + walk-forward CV
│   └── predictor_model.py         # Inference wrapper
├── live/
│   ├── ws_client.py               # Binance websocket
│   ├── orderbook_recorder.py      # Depth20 logger
│   └── live_predictor.py          # 90s prediction loop + feedback
├── dashboard/
│   ├── app.py                     # Flask app, port 5003
│   ├── templates/index.html
│   └── static/dashboard.js
├── db/
│   └── schema.sql                 # SQLite schema
└── storage/                       # All artifacts written here
```

---

## Cloud deployment & GitHub

For **Docker**, **hourly auto-retrain on the server**, **GitHub upload** (`./scripts/push_to_github.sh`), and hosts such as Railway / Render / Fly.io, follow **[DEPLOY.md](./DEPLOY.md)**.

---

## License & disclaimer

This is educational. Not financial advice. You will probably lose money if you
trade off these predictions. The author and Claude take no responsibility.
