#!/bin/sh
# Run on Fly when raw CSVs exist but model training never finished (OOM during 45d aggregate).
set -eu
cd /app
LOG=storage/logs/quick_train.log
echo "=== quick train $(date -u) ===" >> "$LOG"
# Drop oldest month to fit 2GB RAM during aggregation
rm -f storage/raw/BTCUSDT-1s-2026-04-*.csv 2>/dev/null || true
python -m scripts.build_dataset --max-candles "${RETRAIN_MAX_CANDLES:-6000}" >> "$LOG" 2>&1
python -m scripts.train >> "$LOG" 2>&1
python -m scripts.train_on_patterns --top-k "${RETRAIN_PATTERN_TOP_K:-100}" >> "$LOG" 2>&1 || true
echo "=== done $(date -u) ===" >> "$LOG"
