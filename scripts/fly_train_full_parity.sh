#!/usr/bin/env bash
# Run the same full train as localhost ./scripts/train_full_parity.sh ON the Fly VM
# (wipe raw → download 90d → build_dataset → train → train_on_patterns).
# Does not train on your Mac — only triggers remote work for the hosted dashboard.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
APP="$(awk -F'"' '/^app = /{print $2; exit}' fly.toml)"
FLY="${FLYCTL:-flyctl}"
LOG_REMOTE="storage/logs/fly_full_retrain.log"

echo "App: $APP"
echo "Starting remote full parity train (background on Fly) …"

# Stop only stray train subprocesses (not the entrypoint hourly daemon — killing that
# would disable cloud auto-retrain until the next machine restart).
"$FLY" ssh console -a "$APP" -C "python -c \"
import os, signal
for pid in os.listdir('/proc'):
    if not pid.isdigit():
        continue
    try:
        cmd = open(f'/proc/{pid}/cmdline', 'rb').read().decode('latin1', errors='replace')
    except OSError:
        continue
    if 'build_dataset' in cmd or 'scripts.train' in cmd or 'train_on_patterns' in cmd:
        os.kill(int(pid), signal.SIGTERM)
\""

"$FLY" ssh console -a "$APP" -C "sh -c 'cd /app && mkdir -p storage/logs && rm -f storage/logs/auto_retrain.lock && nohup env FAST_RETRAIN=0 RETRAIN_FORCE_DOWNLOAD=1 RETRAIN_HISTORY_DAYS=90 RETRAIN_MAX_CANDLES=12000 RETRAIN_SKIP_PATTERN=0 python -m scripts.auto_retrain_scheduler --once --initial-delay 0 >> ${LOG_REMOTE} 2>&1 & echo TRAIN_PID=\$!'"

echo ""
echo "Train running on Fly. Tail progress:"
echo "  $FLY ssh console -a $APP -C \"tail -f /app/${LOG_REMOTE}\""
echo ""
echo "When done, model reloads within ~60s (MODEL_RELOAD_INTERVAL_S)."
echo "Dashboard: https://${APP}.fly.dev"
