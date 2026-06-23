#!/usr/bin/env bash
# Download ONLY hosted_predictions_full.csv from Fly (with confidence % columns).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP="$(awk -F'"' '/^app = /{print $2; exit}' "$ROOT/fly.toml")"
FLY="${FLYCTL:-flyctl}"
OUT="$ROOT/storage/exports/hosted_predictions_full.csv"

mkdir -p "$ROOT/storage/exports"
echo "Exporting predictions on Fly ($APP) …"
"$FLY" ssh console -a "$APP" -C "python -m scripts.export_hosted_predictions" 2>/dev/null \
  || "$FLY" ssh console -a "$APP" -C "sh -c 'cd /app && python -m scripts.export_hosted_predictions'"

echo "Downloading CSV …"
rm -f "$OUT"
"$FLY" ssh sftp get -a "$APP" /app/storage/exports/hosted_predictions_full.csv "$OUT"

echo "Adding confidence_percent columns …"
(cd "$ROOT" && PYTHONPATH="$ROOT" python3 scripts/upgrade_export_csv_confidence.py "$OUT")

echo "Done:"
ls -lh "$OUT"
wc -l "$OUT"
