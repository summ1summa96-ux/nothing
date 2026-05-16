#!/usr/bin/env bash
set -euo pipefail
LABEL="com.btc-predictor.retrain"
PLIST="${HOME}/Library/LaunchAgents/${LABEL}.plist"
if [[ -f "$PLIST" ]]; then
  launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null || launchctl unload "$PLIST" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Removed $PLIST"
else
  echo "No plist at $PLIST"
fi
