# Deploy to GitHub + run 24/7 in the cloud

One Docker container runs **both**:

1. **`run.py`** — Binance websocket, live predictor, Flask dashboard (`0.0.0.0`, port from **`PORT`**).
2. **`scripts.auto_retrain_scheduler`** — same pipeline as localhost **`./scripts/train_full_parity.sh`**: wipe raw → download **90 days** → `build_dataset --max-candles 12000` → **`scripts.train`** (walk-forward CV) → **`train_on_patterns`**. Fly defaults use **`FAST_RETRAIN=0`** so metrics in **`storage/models/backtest_report.json`** match a full local train.

**Scheduled retrains** default to **every hour** (`AUTO_RETRAIN_INTERVAL_S=3600`) on Fly — same full pipeline as `./scripts/train_full_parity.sh`, runs in the container **24/7** (no laptop required).

**`MODEL_RELOAD_INTERVAL_S=180`** reloads the booster after training without restarting the container.

### Live accuracy vs training metrics

Rolling dashboard accuracy (**`/api/performance`**) differs between machines because it counts **live predictions on different candles**. Training parity is **`backtest_report.json`** + **`feature_importance.json`** after the same pipeline — compare those files locally vs hosted after a full train.

---

## 1) Push code to GitHub

Repo: **https://github.com/DHARANIDHARAN-P/btc-predictor**

```bash
cd "/Users/dharanidharan/Downloads/btc_predictor 2"
git add -A
git commit -m "Cloud deploy: Docker 24/7 + hourly auto-retrain"
./scripts/push_to_github.sh
```

Or with GitHub CLI:

```bash
gh auth login
git push -u origin main
```

Large runtime folders (`storage/raw`, models, DB) are **gitignored** — on Fly they live on a **persistent volume** (`btc_storage` → `/app/storage`) so raw data, models, and the predictions SQLite DB survive restarts and deploys.

---

## 2) Run 24/7 on a cloud host

| Platform | Always-on? | Steps |
|----------|------------|--------|
| **[Fly.io](https://fly.io/)** | Yes (paid VM, card required) | Edit `fly.toml` `app = "your-unique-name"`, then `fly deploy` or GitHub Actions **Deploy Fly.io** |
| **[Railway](https://railway.app/)** | Yes | New project → Deploy from GitHub → select repo → uses `Dockerfile` |
| **[Render](https://render.com/)** | Paid only for 24/7 | Import `render.yaml` or Docker Web Service; free tier sleeps |

### Requirements

- **≥ 4 GB RAM** on Fly for **90-day** 1s aggregation + LightGBM (see `fly.toml`; use **`4096mb`**).
- **Enough disk** for raw CSVs (BTC 1s is large).
- Outbound **HTTPS/WSS** to Binance (`data.binance.vision`, `stream.binance.com`, `api.binance.com`).
- **Do not** use scale-to-zero if you need live streams.

### Environment variables

| Variable | Default (Fly) | Meaning |
|----------|---------|---------|
| `PORT` | `5003` | HTTP port |
| `FAST_RETRAIN` | `0` | **`0`** = same CV/metrics as local; **`1`** = quick dev retrains |
| `RETRAIN_HISTORY_DAYS` | `90` | Binance Vision download depth (~3 months) |
| `RETRAIN_MAX_CANDLES` | `12000` | Tail cap before feature engineering (matches typical local RAM cap) |
| `RETRAIN_SKIP_PATTERN` | `0` | **`0`** = run `train_on_patterns` after full train |
| `AUTO_RETRAIN_INTERVAL_S` | `3600` | Seconds between full retrains (**hourly**) |
| `AUTO_RETRAIN_INITIAL_DELAY_S` | `120` | Wait after boot before first retrain (lets live WS connect) |
| `MODEL_RELOAD_INTERVAL_S` | `180` | Reload booster from disk |

---

## 3) Fly.io quick start

```bash
fly auth login
fly apps create YOUR-UNIQUE-APP-NAME   # if new
# One-time persistent disk (skip if volume already exists):
fly volumes create btc_storage --region ams --size 20 -a YOUR-UNIQUE-APP-NAME
# Set app name in fly.toml, then:
./scripts/deploy_fly.sh
```

Or use `./scripts/deploy_fly.sh` — it creates the volume when missing, then deploys.

GitHub Actions deploy (one-time): add secret **`FLY_API_TOKEN`** → **Actions → Deploy Fly.io → Run workflow**.

Dashboard: `https://YOUR-UNIQUE-APP-NAME.fly.dev`

---

## 4) Local Docker smoke test

```bash
docker compose up --build
# http://localhost:5003
```

---

## 5) Notes

- **First hour**: predictions may show untrained until the first retrain cycle finishes.
- If one retrain takes **> 1 hour**, the lock file prevents overlap; the next cycle runs after it finishes.
- **CI**: every push to `main` builds the Docker image (`.github/workflows/ci.yml`).
