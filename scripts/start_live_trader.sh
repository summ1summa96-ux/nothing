#!/usr/bin/env bash
# Switch Fly trader from PAPER → LIVE (same rules as paper). Run only when you intend to trade real USDC.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TRADING="$ROOT/trading"
APP="$(awk -F'"' '/^app = /{print $2; exit}' "$TRADING/fly.toml")"
FLY="${FLYCTL:-flyctl}"

echo "This will STOP paper mode and start LIVE on $APP."
echo "Filters: 90% conf, buy 65-75¢, stop 55¢, re-entry, max 3 legs/candle, \$1/trade."
read -r -p "Type START-LIVE to continue: " confirm
[[ "$confirm" == "START-LIVE" ]] || { echo "Aborted."; exit 1; }

# Refresh secrets from local secure files (never committed)
bash "$ROOT/scripts/deploy_trader_live_fly.sh" --secrets-only

cd "$TRADING"
echo "Deploying LIVE config (fly.live.toml) …"
"$FLY" deploy -c fly.live.toml -a "$APP" --ha=false

echo ""
echo "Live trader started. Monitor:"
echo "  flyctl logs -a $APP"
echo "To revert to paper: bash scripts/deploy_paper_scalp_fly.sh"
