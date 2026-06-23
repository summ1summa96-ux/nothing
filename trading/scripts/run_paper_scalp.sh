#!/usr/bin/env bash
# Paper trade with live filters (90% conf, ≤76¢, $5, stop 55¢) — NOT scalp-loop.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PY:-$(command -v python3)}"
export PREDICTOR_URL="${PREDICTOR_URL:-https://btc-predictor-dharanidharan.fly.dev}"
export TRADER_STATE_FILE="${TRADER_STATE_FILE:-$(pwd)/paper_live_state.json}"
export MIN_CONFIDENCE="${MIN_CONFIDENCE:-0.90}"
export MAX_EDGE_PRICE="${MAX_EDGE_PRICE:-0.76}"
export REENTRY_MAX_EDGE_PRICE="${REENTRY_MAX_EDGE_PRICE:-0.76}"
export REENTRY_MIN_EDGE_PRICE="${REENTRY_MIN_EDGE_PRICE:-0.65}"
export MAX_TRADES_PER_CANDLE="${MAX_TRADES_PER_CANDLE:-2}"
export REENTRY_AFTER_STOP_ENABLED="${REENTRY_AFTER_STOP_ENABLED:-1}"
export TRADE_SIZE_USDC="${TRADE_SIZE_USDC:-20.00}"
export PAPER_CAPITAL_USDC="${PAPER_CAPITAL_USDC:-100}"
export STOP_LOSS_PRICE="${STOP_LOSS_PRICE:-0.55}"
export PRICE_HUNT_UNTIL_SEC="${PRICE_HUNT_UNTIL_SEC:-285}"
export PAPER_SCALP_PUSH_URL="${PAPER_SCALP_PUSH_URL:-https://btc-predictor-dharanidharan.fly.dev/api/paper-scalp-ingest}"
export PAPER_SCALP_PUSH_SECRET="${PAPER_SCALP_PUSH_SECRET:-btc-trader-snapshot-v1}"
exec "$PY" -u btc_ai_autotrader.py --paper
