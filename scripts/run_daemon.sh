#!/usr/bin/env bash
# Run the live stack (websocket + predictor + Flask dashboard) in the background
# so it keeps running after Cursor or any parent terminal closes.
#
# Logs: storage/logs/run_daemon.log
# PID:  storage/logs/run_daemon.pid
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
mkdir -p storage/logs
PY="${ROOT}/.venv/bin/python"
if [[ ! -x "$PY" ]]; then
  echo "Missing venv at .venv — create it and pip install deps first." >&2
  exit 1
fi
if [[ -f storage/logs/run_daemon.pid ]]; then
  old="$(cat storage/logs/run_daemon.pid 2>/dev/null || true)"
  if [[ -n "$old" ]] && kill -0 "$old" 2>/dev/null; then
    echo "Already running (PID $old). Stop with: scripts/stop_daemon.sh" >&2
    exit 1
  fi
fi
nohup "$PY" run.py >> storage/logs/run_daemon.log 2>&1 &
echo $! > storage/logs/run_daemon.pid
echo "Started PID $(cat storage/logs/run_daemon.pid) — dashboard http://localhost:5003"
echo "Tail logs: tail -f storage/logs/run_daemon.log"
