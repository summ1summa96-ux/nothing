#!/usr/bin/env bash
# Stop live trader on the OLD Fly account (dharanisbusiness@gmail.com) so only
# btc-ai-trader-sum1 trades the wallet. Run AFTER: flyctl auth logout && flyctl auth login
# (sign in with the OLD account email).
set -euo pipefail
FLY="${FLYCTL:-flyctl}"

echo "Fly user: $("$FLY" auth whoami 2>/dev/null || true)"
echo "Stopping old trader btc-ai-trader-dharan …"
"$FLY" scale count 0 -a btc-ai-trader-dharan -y 2>/dev/null || "$FLY" apps stop btc-ai-trader-dharan 2>/dev/null || true
"$FLY" machine list -a btc-ai-trader-dharan 2>/dev/null || echo "(app not on this account — already stopped or wrong login)"
echo "Done. Re-login to new account: flyctl auth logout && flyctl auth login  # summ1summa96@gmail.com"
