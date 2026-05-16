#!/usr/bin/env bash
# macOS LaunchAgent: hourly full retrain (download → build_dataset → train → patterns).
# No cloud account or debit card required.
#
# Usage: ./scripts/install_retrain_launch_agent.sh
# Remove: ./scripts/uninstall_retrain_launch_agent.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${ROOT}/.venv/bin/python"
LABEL="com.btc-predictor.retrain"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
mkdir -p "${ROOT}/storage/logs"

if [[ ! -x "$PY" ]]; then
  echo "Missing venv: $PY" >&2
  echo "Create it: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

if launchctl list 2>/dev/null | grep -q "$LABEL"; then
  launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || launchctl unload "$PLIST" 2>/dev/null || true
fi

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PY}</string>
    <string>-m</string>
    <string>scripts.auto_retrain_scheduler</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${ROOT}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${ROOT}/storage/logs/retrain_launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>${ROOT}/storage/logs/retrain_launchd.err.log</string>
</dict>
</plist>
EOF

chmod 644 "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null || launchctl load "$PLIST"
echo "Installed hourly retrain agent: $PLIST"
echo "Logs: ${ROOT}/storage/logs/retrain_launchd.{out,err}.log"
