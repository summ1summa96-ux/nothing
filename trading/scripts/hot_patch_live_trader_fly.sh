#!/usr/bin/env bash
# Hot-patch btc-ai-trader-dharan when fly deploy is blocked (billing).
# Uploads patched btc_ai_autotrader.py to the persistent volume and starts it
# with PYTHONPATH=/app so snapshot_server imports work. Freezes the image trader.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
TRADING="$ROOT/trading"
APP="${FLY_TRADER_APP:-btc-ai-trader-dharan}"
FLY="${FLYCTL:-flyctl}"

echo "Uploading patched trader to /app/data on $APP …"
gzip -c "$TRADING/btc_ai_autotrader.py" | base64 | \
  "$FLY" ssh console -a "$APP" -C 'python3 -c "import base64,gzip,sys; open(\"/app/data/btc_ai_autotrader.py\",\"wb\").write(gzip.decompress(base64.b64decode(sys.stdin.read())))"'

echo "Starting patched trader (freezing old process) …"
"$FLY" ssh console -a "$APP" -C "python3 -c \"
import os, signal, subprocess, time
for p in os.listdir('/proc'):
    if not p.isdigit():
        continue
    try:
        cmd = open(f'/proc/{p}/cmdline', 'rb').read().decode(errors='ignore')
        if 'btc_ai_autotrader.py' in cmd and '--live' in cmd and '/app/data/' not in cmd and 'python3 -c' not in cmd:
            os.kill(int(p), signal.SIGSTOP)
            print('froze old pid', p)
    except OSError:
        pass
def is_patched_trader(pid: str) -> bool:
    try:
        parts = open(f'/proc/{pid}/cmdline', 'rb').read().split(b'\\0')
        parts = [p.decode(errors='ignore') for p in parts if p]
    except OSError:
        return False
    return (
        len(parts) >= 3
        and parts[0] in ('python', 'python3')
        and parts[1] in ('-u',)
        and parts[2] == '/app/data/btc_ai_autotrader.py'
        and '--live' in parts
    )

for p in os.listdir('/proc'):
    if p.isdigit() and is_patched_trader(p):
        print('patched already running pid', p)
        raise SystemExit(0)
env = os.environ.copy()
env['PYTHONPATH'] = '/app:' + env.get('PYTHONPATH', '')
subprocess.Popen(
    ['python', '-u', '/app/data/btc_ai_autotrader.py', '--live'],
    env=env,
    stdout=open('/app/data/patched_trader.log', 'a'),
    stderr=subprocess.STDOUT,
    cwd='/app',
    start_new_session=True,
)
time.sleep(6)
for p in os.listdir('/proc'):
    if p.isdigit() and is_patched_trader(p):
        print('patched pid', p)
print('--- log tail ---')
print(open('/app/data/patched_trader.log').read()[-400:])
\""

echo "Done. tail: flyctl ssh console -a $APP -C 'tail -20 /app/data/patched_trader.log'"
