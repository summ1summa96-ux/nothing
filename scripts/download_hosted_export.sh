#!/usr/bin/env bash
# Export all hosted predictions + performance on Fly, then download to storage/exports/.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$(awk -F'"' '/^app = /{print $2; exit}' "$ROOT/fly.toml")"
FLY="${FLYCTL:-flyctl}"
OUT="$ROOT/storage/exports"

mkdir -p "$OUT"
echo "Exporting on Fly ($APP) …"
"$FLY" ssh console -a "$APP" -C "python -m scripts.export_hosted_predictions" 2>/dev/null \
  || "$FLY" ssh console -a "$APP" -C "sh -c 'cd /app && python -m scripts.export_hosted_predictions'"

rm -f "$OUT/hosted_predictions_full.csv" "$OUT/hosted_performance_report.json"
"$FLY" ssh sftp get -a "$APP" /app/storage/exports/hosted_predictions_full.csv "$OUT/hosted_predictions_full.csv"
"$FLY" ssh sftp get -a "$APP" /app/storage/exports/hosted_performance_report.json "$OUT/hosted_performance_report.json"
"$FLY" ssh sftp get -a "$APP" /app/storage/exports/hosted_failures.csv "$OUT/hosted_failures.csv" 2>/dev/null || true

echo "Saved:"
ls -lh "$OUT/hosted_predictions_full.csv" "$OUT/hosted_performance_report.json" "$OUT/hosted_failures.csv" 2>/dev/null
wc -l "$OUT/hosted_predictions_full.csv"
