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

# Cloud auto-retrain (optional). DISABLE_HOSTED_RETRAIN=1 skips retrain entirely.
# AUTO_RETRAIN_MODE=session uses RETRAIN_UTC_SLOTS (default 07/13/16/22 UTC).
if [ "${DISABLE_HOSTED_RETRAIN:-0}" != "1" ]; then
  if [ "${AUTO_RETRAIN_MODE:-interval}" = "session" ]; then
    echo "Starting session auto-retrain at UTC slots: ${RETRAIN_UTC_SLOTS:-07:00,13:00,16:00,22:00}"
    python -m scripts.auto_retrain_scheduler --session-schedule >> storage/logs/auto_retrain_daemon.log 2>&1 &
  else
    python -m scripts.auto_retrain_scheduler >> storage/logs/auto_retrain_daemon.log 2>&1 &
  fi
else
  echo "DISABLE_HOSTED_RETRAIN=1 — using synced localhost model only (no cloud retrain loop)."
fi

exec python run.py
