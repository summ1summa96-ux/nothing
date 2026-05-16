# Deploy to GitHub + run 24/7

## Free approach (no debit card) — recommended on your Mac

**Fly.io, Railway, and most “free” clouds now ask for a card** or cannot run this stack (websocket 24/7 + ~90 days of 1s data + hourly LightGBM training needs **GBs of RAM/disk**).

**Best free setup:** keep the Mac on and install two background services (starts at login, restarts on crash):

```bash
cd "/Users/dharanidharan/Downloads/btc_predictor 2"
./scripts/install_free_macos_24x7.sh
```

| What | URL / logs |
|------|------------|
| Dashboard | http://localhost:5003 |
| Live app logs | `tail -f storage/logs/launchd.err.log` |
| Hourly retrain logs | `tail -f storage/logs/retrain_launchd.err.log` |
| Stop | `./scripts/uninstall_free_macos_24x7.sh` |

**Keep the Mac awake** while you want 24/7: plug in power and disable sleep (System Settings → Battery).

Code is already on GitHub for backup/CI; **runtime stays on your machine** — $0, no card.

---

## Paid cloud (optional)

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
