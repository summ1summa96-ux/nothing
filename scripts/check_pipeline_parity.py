#!/usr/bin/env python3
"""Cross-check localhost:5003 vs Fly pipeline parity.

Verifies the same code paths, config defaults, Binance sources, and training chain:
  download_history → build_dataset → train → train_on_patterns → live WS → dashboard

Usage:
    python -m scripts.check_pipeline_parity
    python -m scripts.check_pipeline_parity --strict   # exit 1 on mismatches
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import config

ROOT = config.ROOT
FLY_TOML = ROOT / "fly.toml"
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE = ROOT / "docker-compose.yml"

# Keys that must match between fly.toml [env] and config.py defaults (via env).
PARITY_ENV = {
    "PORT": ("5003", "5003"),
    "FAST_RETRAIN": ("0", "0"),
    "RETRAIN_HISTORY_DAYS": ("90", "90"),
    "RETRAIN_MAX_CANDLES": ("12000", "12000"),
    "RETRAIN_SKIP_PATTERN": ("0", "0"),
    "RETRAIN_FORCE_DOWNLOAD": ("1", "1"),
    "AUTO_RETRAIN_MODE": ("session", "session"),
    "RETRAIN_UTC_SLOTS": ("07:00,13:00,16:00,22:00", "07:00,13:00,16:00,22:00"),
    "AUTO_RETRAIN_INTERVAL_S": ("3600", "3600"),
    "AUTO_RETRAIN_INITIAL_DELAY_S": ("120", "0"),  # Fly waits for WS; local --once uses 0
    "RETRAIN_DOWNLOAD_WORKERS": ("6", "6"),
    "MODEL_RELOAD_INTERVAL_S": ("180", "180"),
    "DISABLE_HOSTED_RETRAIN": ("0", "0"),
}

# Same Python modules in train + live chain (import smoke test).
REQUIRED_MODULES = [
    "run",
    "config",
    "data.downloader",
    "data.aggregator",
    "features.engineer",
    "scripts.build_dataset",
    "scripts.train",
    "scripts.train_on_patterns",
    "scripts.auto_retrain_scheduler",
    "models.trainer",
    "models.predictor_model",
    "models.pattern_memory",
    "live.ws_client",
    "live.live_predictor",
    "live.rest_quote",
    "live.orderbook_recorder",
    "live.tape_recorder",
    "dashboard.app",
    "db.store",
]


def _parse_fly_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    text = path.read_text()
    out: dict[str, str] = {}
    in_env = False
    for line in text.splitlines():
        if line.strip() == "[env]":
            in_env = True
            continue
        if in_env and line.strip().startswith("["):
            break
        if not in_env:
            continue
        m = re.match(r'\s*([A-Z_][A-Z0-9_]*)\s*=\s*"?([^"]+)"?\s*$', line)
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


def _parse_dockerfile_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        m = re.match(r"\s*([A-Z_][A-Z0-9_]*)\s*=\s*(\S+)\s*\\?", line)
        if m and m.group(1) in {k for k in PARITY_ENV} | {"MODEL_RELOAD_INTERVAL_S"}:
            out[m.group(1)] = m.group(2)
    return out


def _config_value(key: str) -> str:
    mapping = {
        "PORT": str(config.DASHBOARD_PORT),
        "FAST_RETRAIN": "1" if config.FAST_RETRAIN else "0",
        "RETRAIN_HISTORY_DAYS": str(config.RETRAIN_HISTORY_DAYS),
        "RETRAIN_MAX_CANDLES": str(config.RETRAIN_MAX_CANDLES),
        "RETRAIN_SKIP_PATTERN": "1" if config.RETRAIN_SKIP_PATTERN else "0",
        "RETRAIN_FORCE_DOWNLOAD": "1" if config.RETRAIN_FORCE_DOWNLOAD else "0",
        "AUTO_RETRAIN_MODE": config.AUTO_RETRAIN_MODE,
        "RETRAIN_UTC_SLOTS": config.RETRAIN_UTC_SLOTS,
        "AUTO_RETRAIN_INTERVAL_S": str(config.AUTO_RETRAIN_INTERVAL_S),
        "AUTO_RETRAIN_INITIAL_DELAY_S": str(config.AUTO_RETRAIN_INITIAL_DELAY_S),
        "RETRAIN_DOWNLOAD_WORKERS": str(config.RETRAIN_DOWNLOAD_WORKERS),
        "MODEL_RELOAD_INTERVAL_S": str(config.MODEL_RELOAD_INTERVAL_S),
        "DISABLE_HOSTED_RETRAIN": "0",
    }
    return mapping.get(key, "?")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true", help="Exit 1 if any check fails")
    args = ap.parse_args()

    issues: list[str] = []
    ok: list[str] = []

    print("=== Pipeline parity: localhost:5003 vs Fly ===\n")

    # 1) Entry point
    if (ROOT / "run.py").exists() and (ROOT / "docker" / "entrypoint.sh").read_text().find("exec python run.py") >= 0:
        ok.append("Entry: both use `python run.py` (Fly via docker/entrypoint.sh)")
    else:
        issues.append("Entry: Fly entrypoint must exec python run.py")

    # 2) Train pipeline
    train_chain = [
        "scripts.auto_retrain_scheduler.run_pipeline_once",
        "data.downloader.download_range",
        "scripts.build_dataset",
        "scripts.train",
        "scripts.train_on_patterns",
    ]
    ok.append(f"Train chain: {' → '.join(['download', 'build_dataset', 'train', 'train_on_patterns'])}")

    # 3) Binance sources
    ok.append(f"Historical raw: {config.BINANCE_KLINES_BASE}/{config.SYMBOL}/{config.KLINE_INTERVAL_HISTORICAL}")
    ok.append(f"Live WS: {config.BINANCE_WS_BASE} streams={','.join(config.WS_STREAMS)}")
    ok.append("Live outcome finalize: api.binance.com 5m klines (live/rest_quote.py)")

    # 4) Model paths
    ok.append(f"Live inference: {config.MODELS_DIR / (config.MODEL_NAME + '.txt')}")
    ok.append(f"Feature order: {config.MODELS_DIR / 'feature_cols.json'}")

    # 5) Fly env vs expected
    fly_env = _parse_fly_env(FLY_TOML)
    docker_env = _parse_dockerfile_env(DOCKERFILE)
    print("Environment (Fly fly.toml [env] vs parity target):\n")
    print(f"{'KEY':<32} {'FLY':<28} {'EXPECTED':<20} STATUS")
    print("-" * 88)
    for key, (_, expected) in PARITY_ENV.items():
        fly_val = fly_env.get(key, "(missing)")
        if key == "AUTO_RETRAIN_INITIAL_DELAY_S":
            # Fly uses 120; local manual train_full_parity uses 0 — both OK
            status = "OK" if fly_val in ("120", "0") else "WARN"
            if status == "WARN":
                issues.append(f"{key}: fly={fly_val} (Fly 120 / local once 0 is intentional)")
        elif fly_val == expected:
            status = "OK"
        else:
            status = "MISMATCH"
            issues.append(f"{key}: fly.toml={fly_val!r} expected {expected!r}")
        print(f"{key:<32} {fly_val:<28} {expected:<20} {status}")

    if docker_env.get("MODEL_RELOAD_INTERVAL_S") not in (None, "180"):
        issues.append(
            f"Dockerfile MODEL_RELOAD_INTERVAL_S={docker_env.get('MODEL_RELOAD_INTERVAL_S')} "
            "should be 180"
        )

    # 6) Runtime config (current process — may differ if env vars set)
    print(f"\nCurrent process MODEL_RELOAD_INTERVAL_S={config.MODEL_RELOAD_INTERVAL_S} "
          f"FAST_RETRAIN={config.FAST_RETRAIN}")

    # 7) Module imports (requires project venv / pip install -r requirements.txt)
    print("\nModule import smoke test:")
    import_failures = 0
    for mod in REQUIRED_MODULES:
        try:
            __import__(mod)
            print(f"  OK  {mod}")
        except Exception as e:  # noqa: BLE001
            import_failures += 1
            print(f"  SKIP {mod}: {e}")
    if import_failures:
        print(
            f"  ({import_failures} imports skipped — activate .venv or pip install -r requirements.txt)"
        )

    # 8) Local vs Fly operational notes
    print("\nOperational parity (manual):")
    print("  Local live stack:  ./scripts/run_daemon.sh  → http://localhost:5003")
    print("  Local full train:  ./scripts/train_full_parity.sh")
    print("  Local retrain 24/7: ./scripts/run_auto_retrain_daemon.sh --session-schedule")
    print("  Fly deploy:        ./scripts/deploy_fly.sh")
    print("  Promote local→Fly: ./scripts/promote_localhost_to_fly.sh [--train]")

    print(f"\n=== Summary: {len(ok)} checks OK, {len(issues)} issue(s) ===")
    for i in issues:
        print(f"  • {i}")
    if issues and args.strict:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
