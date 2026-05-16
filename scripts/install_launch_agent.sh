#!/usr/bin/env bash
# Install a macOS LaunchAgent so run.py starts at login and restarts on crash.
# Independent of Cursor or Terminal.
#
# Usage: ./scripts/install_launch_agent.sh
# Remove: ./scripts/uninstall_launch_agent.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${ROOT}/.venv/bin/python"
LABEL="com.btc-predictor.run"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
mkdir -p "${ROOT}/storage/logs"

if [[ ! -x "$PY" ]]; then
  echo "Missing venv: $PY" >&2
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
    <string>${ROOT}/run.py</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>MODEL_RELOAD_INTERVAL_S</key>
    <string>180</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${ROOT}/storage/logs/launchd.out.log</string>
  <key>StandardErrorPath</key>
  <string>${ROOT}/storage/logs/launchd.err.log</string>
</dict>
</plist>
EOF

chmod 644 "$PLIST"
launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null || launchctl load "$PLIST"
echo "Installed and loaded: $PLIST"
echo "Dashboard: http://localhost:5003"
echo "Logs: ${ROOT}/storage/logs/launchd.{out,err}.log"
