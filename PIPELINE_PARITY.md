# Pipeline parity: localhost:5003 ↔ Fly

This document maps every stage so **local** (`python run.py` / http://localhost:5003) and **hosted** (https://btc-predictor-dharanidharan.fly.dev) use the **same code and data definitions**.

Run the automated checker anytime:

```bash
python -m scripts.check_pipeline_parity
python -m scripts.check_pipeline_parity --strict
```

---

## 1. Live runtime (dashboard + Binance)

| Component | Local | Fly | Same code? |
|-----------|-------|-----|------------|
| Entry | `run.py` | `docker/entrypoint.sh` → `exec python run.py` | Yes |
| Dashboard | `dashboard/app.py` port `config.DASHBOARD_PORT` (5003) | `PORT=5003` in fly.toml | Yes |
| 1s klines WS | `live/ws_client.py` → `config.WS_STREAMS` | Same | Yes |
| Orderbook | `live/orderbook_recorder.py` depth20@100ms | Same | Yes |
| Agg trades | `live/tape_recorder.py` @aggTrade | Same | Yes |
| Predict @ 90s | `live/live_predictor.py` `_fire_prediction` | Same | Yes |
| Features @ 90s | `data/aggregator._intra_features` + `features/engineer.*` | Same | Yes |
| Pattern blend | `models/pattern_memory.py` | Same | Yes |
| Inference | `models/predictor_model.py` → `storage/models/lgbm_main.txt` | Same path on volume | Yes |
| Candle outcome | Binance REST **5m** kline (`live/rest_quote.py`) | Same | Yes |
| Performance UI | `/api/performance` from SQLite `predictions` | Same DB on `/app/storage` | Yes |

**Intentional local-only difference:** Fly also runs `scripts.auto_retrain_scheduler` in the background (see §2). Local `run_daemon.sh` only starts `run.py`; start retrain separately if you want 24/7 training locally.

---

## 2. Training pipeline (raw → model)

Both use **`scripts.auto_retrain_scheduler.run_pipeline_once`**, which is what **`./scripts/train_full_parity.sh`** calls with `--once`.

| Step | Script / module | Output |
|------|-----------------|--------|
| 1. Wipe raw | `clear_raw_klines()` | deletes `storage/raw/BTCUSDT-1s-*` |
| 2. Download | `data.downloader.download_range` | Binance Vision `data.binance.vision` 1s ZIPs |
| 3. Aggregate | `scripts.build_dataset` → `data.aggregator.aggregate_all` | `storage/processed/dataset.parquet` |
| 4. Features + target | `features.engineer.build_features` | `next_dir = (close > open)` on **full 5m candle** |
| 5. Train | `scripts.train` → `models.trainer.train_with_walkforward` | `storage/models/lgbm_main.txt`, `feature_cols.json`, `backtest_report.json` |
| 6. Pattern refine | `scripts.train_on_patterns` | updates pattern DB + `pattern_train_features.json` |

**Parity env (full train, not fast dev):**

| Variable | Value |
|----------|--------|
| `FAST_RETRAIN` | `0` |
| `RETRAIN_HISTORY_DAYS` | `90` |
| `RETRAIN_MAX_CANDLES` | `12000` |
| `RETRAIN_FORCE_DOWNLOAD` | `1` |
| `RETRAIN_SKIP_PATTERN` | `0` |

**Fly schedule:** `AUTO_RETRAIN_MODE=session`, slots `07:00,13:00,16:00,22:00` UTC (see `fly.toml`).

**Local equivalent:**

```bash
./scripts/train_full_parity.sh                    # one-shot, same as Fly cycle
./scripts/run_auto_retrain_daemon.sh --session-schedule   # 24/7 like Fly
```

---

## 3. Model sync local → cloud

If you train on the Mac and want Fly to serve **that exact** model (no cloud retrain overwrite):

```bash
./scripts/promote_localhost_to_fly.sh --train   # optional local train first
# or
./scripts/sync_model_to_fly.sh
```

Set `DISABLE_HOSTED_RETRAIN=1` in `fly.toml` to stop Fly from retraining over the synced model.

---

## 4. Metrics: training vs live dashboard

| Metric | Source | Notes |
|--------|--------|-------|
| Walk-forward / OOF accuracy | `storage/models/backtest_report.json` | Comparable after same `train_full_parity` on both machines |
| Dashboard “last 50/200/1000” | Live `predictions` table | Depends on **which candles** each host ran live — not identical across machines |
| Prediction feed CORRECT/WRONG | `open_price`/`close_price` from Binance 5m + `pred_dir` | Reconciled on startup (`db.reconcile_finalized_outcomes`) |

---

## 5. Paper trader (separate app)

`btc-ai-trader-dharan` reads predictions from **`PREDICTOR_URL=https://btc-predictor-dharanidharan.fly.dev`** — not from localhost unless you point it there. Paper scalp pushes results to `/api/paper-scalp-ingest` on the predictor app.

---

## 6. Checklist after changes

1. `python -m scripts.check_pipeline_parity --strict`
2. Local: `./scripts/train_full_parity.sh` → compare `storage/models/backtest_report.json`
3. Fly: `./scripts/fly_train_full_parity.sh` or wait for session retrain → same files on volume
4. Optional: `./scripts/promote_localhost_to_fly.sh` to align models exactly
