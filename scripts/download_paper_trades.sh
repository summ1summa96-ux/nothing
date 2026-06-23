#!/usr/bin/env bash
# Download paper state from Fly and export last N days of paper trades to CSV.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="btc-ai-trader-dharan"
FLY="${FLYCTL:-flyctl}"
DAYS="${1:-3}"
STATE="$ROOT/trading/paper_live_state.json"

echo "Downloading paper state from $APP …"
"$FLY" ssh sftp get -a "$APP" /app/data/paper_live_state.json "$STATE" 2>/dev/null || true

cd "$ROOT"
PYTHONPATH="$ROOT" python3 scripts/export_paper_trades.py --days "$DAYS"
