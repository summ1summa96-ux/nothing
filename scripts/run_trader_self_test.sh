#!/usr/bin/env bash
# Run trader shield self-test in the same Docker image as Fly (no live orders).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/trading"
echo "==> Building trader test image"
docker build -t btc-trader-selftest .
echo "==> Shield self-test"
docker run --rm \
  -e TRADER_STATE_FILE=/tmp/shield_state.json \
  -e PREDICTOR_URL="${PREDICTOR_URL:-https://btc-predictor-dharanidharan.fly.dev}" \
  btc-trader-selftest \
  python -u btc_ai_autotrader.py --test-shields
echo "==> Predictor + CLOB connectivity (no orders)"
docker run --rm \
  -e PREDICTOR_URL="${PREDICTOR_URL:-https://btc-predictor-dharanidharan.fly.dev}" \
  btc-trader-selftest \
  python -u btc_ai_autotrader.py --test
echo "ALL TRADER TESTS PASSED"
