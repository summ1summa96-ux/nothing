#!/usr/bin/env bash
# Free 24/7 setup on your Mac — no Fly/Railway, no debit card.
# Installs two LaunchAgents:
#   1) Live dashboard + Binance websocket (run.py)
#   2) Hourly auto-retrain (scripts.auto_retrain_scheduler)
#
# Mac must stay on (or sleep disabled) and logged in for LaunchAgents to run.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if [[ ! -x "${ROOT}/.venv/bin/python" ]]; then
  echo "Creating virtualenv and installing dependencies…"
  python3 -m venv .venv
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt
fi

echo "=== Installing live predictor (dashboard :5003) ==="
"${ROOT}/scripts/install_launch_agent.sh"

echo ""
echo "=== Installing hourly auto-retrain ==="
"${ROOT}/scripts/install_retrain_launch_agent.sh"

echo ""
echo "=============================================="
echo " FREE 24/7 mode is active on this Mac."
echo "=============================================="
echo "  Dashboard:  http://localhost:5003"
echo "  Live logs:  tail -f storage/logs/launchd.err.log"
echo "  Train logs: tail -f storage/logs/retrain_launchd.err.log"
echo ""
echo "  Stop everything: ./scripts/uninstall_free_macos_24x7.sh"
echo ""
echo "  Tip: System Settings → Battery → prevent sleep while plugged in"
echo "       so websocket + retrain keep running overnight."
echo "=============================================="
