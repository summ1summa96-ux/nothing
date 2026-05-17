#!/usr/bin/env bash
# Copy localhost storage/models/* to Fly so hosted matches :5003 without a 3h bootstrap.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
APP="$(awk -F'"' '/^app = /{print $2; exit}' fly.toml)"
FLY="${FLYCTL:-flyctl}"

for f in lgbm_main.txt feature_cols.json backtest_report.json feature_importance.json pattern_train_features.json; do
  [[ -f "storage/models/$f" ]] || { echo "Missing storage/models/$f — train locally first." >&2; exit 1; }
done

echo "Removing old models on $APP …"
"$FLY" ssh console -a "$APP" -C "rm -f /app/storage/models/lgbm_main.txt /app/storage/models/feature_cols.json /app/storage/models/backtest_report.json /app/storage/models/feature_importance.json /app/storage/models/pattern_train_features.json"

for f in lgbm_main.txt feature_cols.json backtest_report.json feature_importance.json pattern_train_features.json; do
  echo "Uploading $f …"
  "$FLY" ssh sftp put -a "$APP" "storage/models/$f" "/app/storage/models/$f"
done

echo "Done. Model reloads within ~60s (MODEL_RELOAD_INTERVAL_S)."
