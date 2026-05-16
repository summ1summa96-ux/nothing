#!/usr/bin/env bash
# Background hourly full retrain (fresh Binance raw → dataset → train → pattern refine).
#
# Logs: storage/logs/auto_retrain_daemon.log
# Lock : storage/logs/auto_retrain.lock (also skips overlapping cycles)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
mkdir -p storage/logs
PY="${ROOT}/.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  echo "Missing venv at .venv — create it and pip install deps first." >&2
  exit 1
fi
PID_FILE="${ROOT}/storage/logs/auto_retrain_daemon.pid"
if [[ -f "$PID_FILE" ]]; then
  old="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "$old" ]] && kill -0 "$old" 2>/dev/null; then
    echo "Already running (PID $old). Stop with: scripts/stop_auto_retrain_daemon.sh" >&2
    exit 1
  fi
fi
nohup "$PY" -m scripts.auto_retrain_scheduler "$@" >> storage/logs/auto_retrain_daemon.log 2>&1 &
echo $! > "$PID_FILE"
echo "Started auto-retrain daemon PID $(cat "$PID_FILE") — logs: storage/logs/auto_retrain_daemon.log"
echo "Tail: tail -f storage/logs/auto_retrain_daemon.log"
