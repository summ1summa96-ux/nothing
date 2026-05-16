# Deploy to GitHub + run 24/7 in the cloud

One Docker container runs **both**:

1. **`run.py`** — Binance websocket, live predictor, Flask dashboard (`0.0.0.0`, port from **`PORT`**).
2. **`scripts.auto_retrain_scheduler`** — **every hour**: delete old raw klines → download ~**90 days** → `build_dataset` → `train` → `train_on_patterns`.

**`MODEL_RELOAD_INTERVAL_S=180`** (default in Docker) reloads the LightGBM file every 3 minutes so predictions pick up a new train without restarting the container.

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

Large runtime folders (`storage/raw`, models, DB) are **gitignored** — each cloud instance builds its own data.

---

## 2) Run 24/7 on a cloud host

| Platform | Always-on? | Steps |
|----------|------------|--------|
| **[Fly.io](https://fly.io/)** | Yes (paid VM, card required) | Edit `fly.toml` `app = "your-unique-name"`, then `fly deploy` or GitHub Actions **Deploy Fly.io** |
| **[Railway](https://railway.app/)** | Yes | New project → Deploy from GitHub → select repo → uses `Dockerfile` |
| **[Render](https://render.com/)** | Paid only for 24/7 | Import `render.yaml` or Docker Web Service; free tier sleeps |

### Requirements

- **≥ 2 GB RAM** (LightGBM + pandas on ~90 days of 1s data).
- **Enough disk** for raw CSVs (BTC 1s is large).
- Outbound **HTTPS/WSS** to Binance (`data.binance.vision`, `stream.binance.com`, `api.binance.com`).
- **Do not** use scale-to-zero if you need live streams.

### Environment variables

| Variable | Default | Meaning |
|----------|---------|---------|
| `PORT` | `5003` | HTTP port (Railway/Render inject this) |
| `AUTO_RETRAIN_INTERVAL_S` | `3600` | Full retrain every hour |
| `MODEL_RELOAD_INTERVAL_S` | `180` | Reload model from disk for live predictor |

---

## 3) Fly.io quick start

```bash
fly auth login
fly apps create YOUR-UNIQUE-APP-NAME   # if new
# Set app name in fly.toml, then:
fly deploy
```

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
