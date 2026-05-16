#!/bin/sh
set -eu
cd /app
mkdir -p storage/logs storage/raw storage/processed storage/models storage/orderbook storage/predictions

# Hourly: clear raw → download ~90d → build_dataset → train → train_on_patterns
python -m scripts.auto_retrain_scheduler &

exec python run.py
