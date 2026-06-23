#!/usr/bin/env bash
# Deploy LIVE Polymarket auto-trader 24/7 on Fly (secrets from local JSON, never committed).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TRADING="$ROOT/trading"
APP="$(awk -F'"' '/^app = /{print $2; exit}' "$TRADING/fly.toml")"
FLY="${FLYCTL:-flyctl}"

API_FILE="${POLY_API_FILE:-$HOME/.openclaw/workspace/secure/polymarket_api_new.json}"
# Funded Polymarket proxy (~$20 USDC): WORKING_PROXY_CONFIG.json
WALLET_FILE="${POLY_WALLET_FILE:-$HOME/.openclaw/workspace/secure/WORKING_PROXY_CONFIG.json}"

export API_FILE WALLET_FILE APP FLYCTL="${FLY}"

python3 <<'PY'
import json
import os
import subprocess
import sys
from pathlib import Path

api_path = Path(os.environ["API_FILE"])
wal_path = Path(os.environ["WALLET_FILE"])
app = os.environ["APP"]
fly = os.environ.get("FLYCTL", "flyctl")

for p in (api_path, wal_path):
    if not p.is_file():
        print(f"Missing: {p}", file=sys.stderr)
        sys.exit(1)

api = json.loads(api_path.read_text())
wal = json.loads(wal_path.read_text())
# Standard trading_wallet.json or WORKING_PROXY_CONFIG.json (proxy + signer key)
pk = wal.get("privateKey", wal.get("phantom_private_key", ""))
if pk and not str(pk).startswith("0x"):
    pk = "0x" + pk
address = wal.get(
    "address",
    wal.get("proxyWallet", wal.get("proxy_wallet", "")),
)
sig_type = wal.get(
    "signatureType",
    wal.get("signature_type", os.environ.get("POLY_SIGNATURE_TYPE", "0")),
)
if not pk or pk == "YOUR_PRIVATE_KEY_HERE" or not address:
    print("Wallet file needs privateKey and proxyWallet/address", file=sys.stderr)
    sys.exit(1)

secrets = {
    "POLY_API_KEY": api["apiKey"],
    "POLY_SECRET": api["secret"],
    "POLY_PASSPHRASE": api["passphrase"],
    "POLY_WALLET_ADDRESS": address,
    "POLY_PRIVATE_KEY": pk,
    "POLY_SIGNATURE_TYPE": str(sig_type),
}
if api.get("relayerApiKey"):
    secrets["POLY_RELAYER_API_KEY"] = api["relayerApiKey"]

args = [fly, "secrets", "set", "-a", app]
for k, v in secrets.items():
    args.append(f"{k}={v}")

print(f"Setting {len(secrets)} secrets on {app} …")
subprocess.run(args, check=True)
print("Secrets OK.")
PY

if [[ "${1:-}" == "--secrets-only" ]]; then
  echo "Secrets only (no deploy). Start live when ready:"
  echo "  bash scripts/start_live_trader.sh"
  exit 0
fi

cd "$TRADING"
echo "Deploying $APP (LIVE) …"
"$FLY" deploy -c fly.live.toml -a "$APP" --ha=false

echo "Done. tail logs: flyctl logs -a $APP"
