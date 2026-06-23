#!/usr/bin/env bash
# Train on localhost (best parity) then push the exact model + dataset bootstrap to Fly.
#
#   ./scripts/promote_localhost_to_fly.sh          # sync only (train first with train_full_parity.sh)
#   ./scripts/promote_localhost_to_fly.sh --train  # train locally, then sync
#
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
FLY="${FLYCTL:-flyctl}"
APP="$(awk -F'"' '/^app = /{print $2; exit}' fly.toml)"

TRAIN=0
[[ "${1:-}" == "--train" ]] && TRAIN=1

if [[ "$TRAIN" -eq 1 ]]; then
  echo "=== Local full train (train_full_parity.sh) ==="
  ./scripts/train_full_parity.sh
fi

echo "=== Sync model artifacts to $APP ==="
./scripts/sync_model_to_fly.sh

DATASET="storage/processed/dataset.parquet"
if [[ -f "$DATASET" ]]; then
  echo "=== Sync dataset.parquet for live feature bootstrap (~$(du -h "$DATASET" | awk '{print $1}')) ==="
  "$FLY" ssh console -a "$APP" -C "mkdir -p /app/storage/processed"
  "$FLY" ssh sftp put -a "$APP" "$DATASET" "/app/storage/processed/dataset.parquet"
  if [[ -f storage/processed/feature_cols.json ]]; then
    "$FLY" ssh sftp put -a "$APP" storage/processed/feature_cols.json /app/storage/processed/feature_cols.json
  fi
else
  echo "WARN: $DATASET missing — run build_dataset or --train first."
fi

echo ""
echo "=== Done ==="
echo "Tip: set DISABLE_HOSTED_RETRAIN=1 in fly.toml if you only want this synced model (no cloud retrain)."
echo "Redeploy if you changed entrypoint/fly.toml: ./scripts/deploy_fly.sh"
echo "Dashboard: https://${APP}.fly.dev"
echo "Model reloads on Fly within ~60s."
