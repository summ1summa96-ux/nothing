#!/usr/bin/env bash
# One-shot fast train (same settings as Fly hourly loop).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export FAST_RETRAIN="${FAST_RETRAIN:-1}"
export RETRAIN_HISTORY_DAYS="${RETRAIN_HISTORY_DAYS:-5}"
export RETRAIN_MAX_CANDLES="${RETRAIN_MAX_CANDLES:-3000}"
export RETRAIN_SKIP_PATTERN="${RETRAIN_SKIP_PATTERN:-1}"
export RETRAIN_FORCE_DOWNLOAD="${RETRAIN_FORCE_DOWNLOAD:-0}"
exec "${ROOT}/.venv/bin/python" -m scripts.auto_retrain_scheduler --once --initial-delay 0 --no-force-download
