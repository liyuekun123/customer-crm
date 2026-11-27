#!/bin/bash
set -euo pipefail
PROJ_DIR="/Users/liyuekun/chem_research/customer-crm"
cd "$PROJ_DIR"
export PATH="/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

# Bind only the Mac's Wi-Fi address, never 0.0.0.0.
# The authenticated remote gateway and loopback CRM remain unchanged.
CRM_LAN_HOST="$(/usr/sbin/ipconfig getifaddr en0 2>/dev/null || true)"
if [[ ! "$CRM_LAN_HOST" =~ ^192\.168\.31\.[0-9]{1,3}$ ]]; then
  echo "LAN CRM gateway: unexpected Wi-Fi address; refusing to bind" >&2
  exit 78
fi
export CRM_LAN_CIDR="192.168.31.0/24"
exec "$PROJ_DIR/.venv/bin/python" -m uvicorn server.lan_gateway:create_app \
  --factory --host "$CRM_LAN_HOST" --port 4180 \
  --timeout-graceful-shutdown 5
