#!/usr/bin/env bash
# Test predictor + Polymarket public APIs + CLOB wallet (no orders).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TRADING="$ROOT/trading"
API_FILE="${POLY_API_FILE:-$HOME/.openclaw/workspace/secure/polymarket_api_new.json}"
WALLET_FILE="${POLY_WALLET_FILE:-$HOME/.openclaw/workspace/secure/WORKING_PROXY_CONFIG.json}"
PY="${ROOT}/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"

export POLY_API_CREDS_PATH="$API_FILE"
export POLY_WALLET_PATH="$WALLET_FILE"

"$PY" <<PY
import json, os, sys
from pathlib import Path
api = json.loads(Path(os.environ["POLY_API_CREDS_PATH"]).read_text())
wal = json.loads(Path(os.environ["POLY_WALLET_PATH"]).read_text())
pk = wal.get("privateKey", wal.get("phantom_private_key", ""))
if pk and not str(pk).startswith("0x"):
    pk = "0x" + pk
addr = wal.get("address", wal.get("proxyWallet", wal.get("proxy_wallet", "")))
os.environ["POLY_API_KEY"] = api["apiKey"]
os.environ["POLY_SECRET"] = api["secret"]
os.environ["POLY_PASSPHRASE"] = api["passphrase"]
os.environ["POLY_WALLET_ADDRESS"] = addr
os.environ["POLY_PRIVATE_KEY"] = pk
os.environ["POLY_SIGNATURE_TYPE"] = str(wal.get("signatureType", wal.get("signature_type", "1")))
sys.path.insert(0, "$TRADING")
os.chdir("$TRADING")
from btc_ai_autotrader import run_live_connection_test
run_live_connection_test()
PY
