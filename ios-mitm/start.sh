#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${PORT:-8080}"

echo "=================================================="
echo "  Stella Sora iOS MITM Helper (port ${PORT})"
echo "=================================================="
echo "1. Clear game data on iOS first."
echo "2. Configure iOS Wi-Fi HTTP proxy to this machine LAN IP:${PORT}"
echo "3. Visit http://mitm.it on iOS to install and trust mitmproxy CA."
echo "4. Launch game; turn off proxy after resource update finishes."
echo ""
exec "${DIR}/mitmdump" -s "${DIR}/stella_manifest_mitm.py" -p "${PORT}"
