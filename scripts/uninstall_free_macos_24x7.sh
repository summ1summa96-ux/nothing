#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
"${ROOT}/scripts/uninstall_launch_agent.sh"
"${ROOT}/scripts/uninstall_retrain_launch_agent.sh"
echo "Stopped free 24/7 LaunchAgents."
