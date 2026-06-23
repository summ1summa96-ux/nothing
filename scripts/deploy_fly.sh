#!/usr/bin/env bash
# Create Fly app (if needed) and deploy from fly.toml. Run after: fly auth login
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

APP="$(awk -F'"' '/^app = /{print $2; exit}' fly.toml)"
REGION="$(awk -F'"' '/^primary_region = /{print $2; exit}' fly.toml)"
[[ -n "$APP" ]] || { echo "No app name in fly.toml" >&2; exit 1; }

FLY="${FLYCTL:-flyctl}"
if ! "$FLY" auth whoami &>/dev/null; then
  echo "Not logged in. Run: fly auth login" >&2
  exit 1
fi

if ! "$FLY" status -a "$APP" &>/dev/null; then
  echo "Creating app $APP in region ${REGION:-iad} …"
  "$FLY" apps create "$APP" --org personal 2>/dev/null || "$FLY" apps create "$APP"
fi

VOL_NAME="btc_storage"
if ! "$FLY" volumes list -a "$APP" 2>/dev/null | grep -q "$VOL_NAME"; then
  echo "Creating volume $VOL_NAME (20GB) in ${REGION:-ams} …"
  "$FLY" volumes create "$VOL_NAME" --region "${REGION:-ams}" --size 20 -a "$APP" -y
fi

echo "Deploying $APP …"
"$FLY" deploy --remote-only -a "$APP"

echo ""
echo "Dashboard: https://${APP}.fly.dev"
echo "Status:    $FLY status -a $APP"
echo "Logs:      $FLY logs -a $APP"
