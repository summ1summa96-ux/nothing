#!/bin/sh
set -eu
cd /app
mkdir -p storage/logs storage/raw storage/processed storage/models storage/orderbook storage/predictions

# Recover corrupt SQLite before live writers start
python -c "from db.store import ensure_db_healthy, init_db; ensure_db_healthy(); init_db()"

BOOT_DAYS="${BOOTSTRAP_TRAIN_DAYS:-0}"
if [ ! -f storage/models/lgbm_main.txt ] && [ "${BOOT_DAYS}" -gt 0 ] 2>/dev/null; then
  echo "=== No model on disk — starting bootstrap train (${BOOT_DAYS} days) ==="
  python -m scripts.auto_retrain_scheduler --once --days "${BOOT_DAYS}" --initial-delay 0 \
    >> storage/logs/bootstrap_train.log 2>&1 &
fi

# Hourly retrain loop (skips if lock held by bootstrap)
python -m scripts.auto_retrain_scheduler &

exec python run.py
