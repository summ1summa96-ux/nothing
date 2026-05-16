# Deploy to GitHub + run 24/7 in the cloud

This repo includes a **Docker** image that runs:

1. **`run.py`** — Binance websocket, live predictor, Flask dashboard (binds `0.0.0.0`, port from **`PORT`**).
2. **`python -m scripts.auto_retrain_scheduler`** in the background — **every hour** (see `config.AUTO_RETRAIN_INTERVAL_S`): clears raw klines → downloads ~**90 days** of 1s data → `build_dataset` → `train` → `train_on_patterns`.

The container sets **`MODEL_RELOAD_INTERVAL_S=180`** so the live process reloads the LightGBM file from disk every **3 minutes** after a new train finishes (without restarting the container).

---

## 1) Push the code to GitHub

After this repo already has commits on `main`, upload in one step:

```bash
./scripts/push_to_github.sh
```

That script uses **`gh`** if you ran `gh auth login`, otherwise **`GITHUB_OWNER`** + **`GH_TOKEN`** (PAT with `repo` scope).

Manual equivalent ([GitHub CLI](https://cli.github.com/)):

```bash
gh repo create YOUR-USERNAME/btc-predictor --private --source=. --remote=origin --push
```

Without `gh`, create an empty repo on GitHub and:

```bash
git remote add origin https://github.com/YOUR-USERNAME/btc-predictor.git
git push -u origin main
```

### CI after push

Every push to `main` runs **`.github/workflows/ci.yml`** — builds the Docker image on GitHub Actions so breaks are caught automatically.

**Note:** Large folders (`storage/raw`, processed parquet, trained models, SQLite DB) are **gitignored**. The cloud instance downloads data and trains on its own disk.

---

## 2) Pick a host (always-on)

| Platform | Notes |
|----------|--------|
| **[Railway](https://railway.app/)** | Connect GitHub repo → deploy Dockerfile. Set **enough disk/RAM** (training + ~90 days of CSV is heavy). |
| **[Render](https://render.com/)** | Use `render.yaml` Blueprint or manual Docker Web Service. Free tier **spins down** → not real 24/7; use a **paid** instance for always-on. |
| **[Fly.io](https://fly.io/)** | Edit `fly.toml` (`app = "your-name"`), ensure VM has **≥2 GB RAM**, then `fly deploy`. |

### Required behaviour on the platform

- **Long-running container** (not serverless “scale to zero” if you want true 24/7 streams).
- **Outbound HTTPS/WSS** to Binance (`stream.binance.com`, `api.binance.com`, `data.binance.vision`).
- **Enough disk** for raw CSVs (~90 days × ~tens–hundreds MB/day depending on symbol; BTC 1s is large).
- **Enough RAM** for pandas + LightGBM (prefer **≥2 GB** for training).

### Environment variables (optional overrides)

| Variable | Default | Meaning |
|----------|---------|---------|
| `PORT` | `5003` | HTTP port (Railway/Render usually inject this automatically). |
| `AUTO_RETRAIN_INTERVAL_S` | `3600` | Full retrain loop interval (seconds). Set in `config` via this env var (see `config.py`). |
| `MODEL_RELOAD_INTERVAL_S` | `180` in Docker | How often live predictor calls `PredictorModel.reload()`. |

To change retrain cadence without editing code, set **`AUTO_RETRAIN_INTERVAL_S`** on the platform (also mirrored in the Docker image `ENV`).

---

## 3) Smoke-test locally

```bash
docker compose up --build
# Dashboard: http://localhost:5003
```

---

## 4) Operational caveats

- **First deploy**: Until the **first hourly cycle** completes training, there may be **no model file** yet — predictions show as untrained until then.
- **Retrain duration**: If one cycle exceeds **one hour**, the lock file prevents overlapping runs; the next cycle starts after the previous finishes + sleep.
- **GitHub Actions hourly train**: Possible but **not recommended** here — runners have limits, cold cache, and no persistent Binance websocket for the live app. Prefer **one Docker service** running both processes.

---

## 5) HTTPS dashboard URL

Use your provider’s generated URL or attach a custom domain. WebSockets to Binance originate **from your container**, so the dashboard can be behind HTTPS without affecting Binance connectivity.

---

## 6) Fly.io — deploy from GitHub (after one-time setup)

Deploying needs **your** Fly.io account token — nobody else can create that for you. After setup once, deploy anytime: **GitHub → Actions → “Deploy Fly.io” → Run workflow**.

### One-time setup

1. Sign up: [fly.io sign up](https://fly.io/app/sign-up).
2. Install CLI: [Install flyctl](https://fly.io/docs/hands-on/install-flyctl/).
3. Log in and create an app name **globally unique** on Fly:
   ```bash
   fly auth login
   fly apps create YOUR-UNIQUE-APP-NAME
   ```
4. Set that same name at the top of **`fly.toml`**: `app = "YOUR-UNIQUE-APP-NAME"`.
5. Create a token: [Fly user tokens](https://fly.io/user/personal_access_tokens) (deploy-capable).
6. In GitHub (**repo → Settings → Secrets and variables → Actions**), add **`FLY_API_TOKEN`** with that token.  
   Or locally (replace repo slug if yours differs):
   ```bash
   gh secret set FLY_API_TOKEN --repo DHARANIDHARAN-P/btc-predictor
   ```
   (Paste the token when prompted.)
7. Commit and push the **`fly.toml`** change to **`main`**.

### Deploy anytime

**Actions → Deploy Fly.io → Run workflow.** See `.github/workflows/deploy-fly.yml`.

Typical URL: `https://YOUR-UNIQUE-APP-NAME.fly.dev`.

---

## 7) Free / “no debit card” options (realistic for this project)

Many VPS-style hosts (Fly, Railway, etc.) **ask for a payment method**, even when they offer trial credit. Also, this app combines **websockets**, **SQLite/pandas**, **~90 days of raw 1s data**, and **LightGBM training** — **free tiers are usually too small**, or **sleep / cold-start** until the first HTTP request hits.

Pick one strategy:

### A) Recommended $0 recurring cost: **run on your PC/Mac + expose with Cloudflare Tunnel**

You already have the dashboard and daemons locally.

1. On your machine keep the stack running (Daemon or Docker), e.g. `./scripts/run_daemon.sh` plus hourly retrain `./scripts/run_auto_retrain_daemon.sh`, or **`docker compose up`**.
2. Add a **public HTTPS URL without opening router ports**, using **[Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/)** (`cloudflared`). Free Cloudflare account, **no debit card needed** for the tunnel product.
3. You get something like **`https://btc-predictor.your-domain.tld`** pointing at your local Flask port (`5003`, or `$PORT` in Docker).

**Trade-off:** Depends on **your computer being on** (and LAN up). Fits “no monthly cloud bill” better than squeezing Docker + training onto a 512 MB hobby instance.

### B) **Render “Free Web Service”** (often usable without upgrading to paid plans)

[**Render Free**](https://render.com/docs/free) can run **Docker** services in theory, **but**:

- Instances **spin down after idle**, so this is **not** a dependable 24/7 Binance websocket + hourly full retrain workload unless traffic keeps them warm constantly.
- **RAM/CPU caps** usually mean **`build_dataset` + walk-forward LightGBM` will OOM or get killed**. To even try free, you would need smaller history / fewer candles and accept failures — not officially supported tuning in our defaults.

Treat Render free as **“maybe a demo dashboard”**, not guaranteed production parity.

### What does **not** work as a drop-in substitute

| Approach | Why |
|----------|-----|
| **GitHub Actions only** | Builds or cron jobs OK; cannot host long-lived websocket + Flask 24/7 on one Actions runner forever. |

**Bottom line:** If you refuse to attach a card **and** want the **full pipeline** reliably, **`home/office machine + Cloudflare Tunnel`** matches this repo best without monthly cloud VPS fees.
