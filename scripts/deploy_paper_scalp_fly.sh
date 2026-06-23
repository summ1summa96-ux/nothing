#!/usr/bin/env bash
# Deploy paper scalp-loop to Fly (btc-ai-trader-sum1) + refresh predictor dashboard.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/trading"
echo "==> Deploy paper scalp trader (btc-ai-trader-sum1)"
flyctl deploy -a btc-ai-trader-sum1 --ha=false
echo "==> Start machine if stopped"
flyctl machine list -a btc-ai-trader-sum1 -q | while read -r id _; do
  flyctl machine start "$id" -a btc-ai-trader-sum1 2>/dev/null || true
done
echo "==> Deploy predictor dashboard (btc-predictor-sum1)"
cd "$ROOT"
flyctl deploy -a btc-predictor-sum1 --ha=false
echo "Done. Dashboard: https://btc-predictor-sum1.fly.dev/"
echo "Logs: flyctl logs -a btc-ai-trader-sum1"
