#!/usr/bin/env bash
# Deploy paper scalp-loop to Fly (btc-ai-trader-dharan) + refresh predictor dashboard.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/trading"
echo "==> Deploy paper scalp trader (btc-ai-trader-dharan)"
flyctl deploy -a btc-ai-trader-dharan --ha=false
echo "==> Start machine if stopped"
flyctl machine list -a btc-ai-trader-dharan -q | while read -r id _; do
  flyctl machine start "$id" -a btc-ai-trader-dharan 2>/dev/null || true
done
echo "==> Deploy predictor dashboard (btc-predictor-dharanidharan)"
cd "$ROOT"
flyctl deploy -a btc-predictor-dharanidharan --ha=false
echo "Done. Dashboard: https://btc-predictor-dharanidharan.fly.dev/"
echo "Logs: flyctl logs -a btc-ai-trader-dharan"
