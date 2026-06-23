#!/usr/bin/env bash
# Deploy paper-trading bot next to hosted predictor (Amsterdam).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TRADING="$ROOT/trading"
APP="$(awk -F'"' '/^app = /{print $2; exit}' "$TRADING/fly.toml")"
FLY="${FLYCTL:-flyctl}"

cd "$TRADING"
if ! "$FLY" apps list 2>/dev/null | grep -q "$APP"; then
  echo "Creating Fly app $APP …"
  "$FLY" apps create "$APP" || true
fi
if ! "$FLY" volumes list -a "$APP" 2>/dev/null | grep -q trader_state; then
  echo "Creating volume trader_state …"
  "$FLY" volumes create trader_state --region ams --size 1 -a "$APP" -y
fi
echo "Deploying $APP (paper mode) …"
"$FLY" deploy -a "$APP"
echo "Logs: flyctl logs -a $APP"
