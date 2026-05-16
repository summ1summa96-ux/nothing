#!/usr/bin/env bash
# Same training pipeline as production parity (matches localhost manual train).
#
#   ./scripts/train_full_parity.sh
#
# Equivalent to:
#   python -m scripts.download_history --days 90 --force
#   python -m scripts.build_dataset --max-candles 12000
#   python -m scripts.train
#   python -m scripts.train_on_patterns --top-k 100
#
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PY="${ROOT}/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"

export FAST_RETRAIN="0"
export RETRAIN_SKIP_PATTERN="0"
export RETRAIN_FORCE_DOWNLOAD="${RETRAIN_FORCE_DOWNLOAD:-1}"
export RETRAIN_HISTORY_DAYS="${RETRAIN_HISTORY_DAYS:-90}"
export RETRAIN_MAX_CANDLES="${RETRAIN_MAX_CANDLES:-12000}"

exec "$PY" -m scripts.auto_retrain_scheduler --once --initial-delay 0
