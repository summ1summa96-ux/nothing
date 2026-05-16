#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PID_FILE="${ROOT}/storage/logs/auto_retrain_daemon.pid"
if [[ ! -f "$PID_FILE" ]]; then
  echo "No PID file at $PID_FILE" >&2
  exit 1
fi
pid="$(cat "$PID_FILE")"
if kill -0 "$pid" 2>/dev/null; then
  kill "$pid"
  echo "Sent SIGTERM to auto-retrain daemon PID $pid"
else
  echo "Process $pid not running; removing stale PID file"
fi
rm -f "$PID_FILE"
