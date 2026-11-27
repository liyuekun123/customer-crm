#!/bin/bash
# Dedicated, non-VPN outbound SSH reverse tunnel to the CRM VPS.
# VPS ingress is restricted to localhost:14181, connected to the Mac's
# existing authenticated gateway. Never forward the unprotected CRM :4180.
set -euo pipefail
export HOME="/Users/liyuekun"
KEY="$HOME/.ssh/lanjing_crm_tunnel_ed25519"
[[ -f "$KEY" ]] || { echo "CRM VPS tunnel private key missing" >&2; exit 78; }
[[ "$(curl --noproxy '*' --silent --max-time 3 --output /dev/null --write-out '%{http_code}' http://127.0.0.1:4181/_auth/login)" == "200" ]] || {
  echo "CRM authenticated gateway not ready at :4181" >&2; exit 78;
}
exec /usr/bin/ssh -N -T -F /dev/null \
  -i "$KEY" \
  -o IdentitiesOnly=yes \
  -o BatchMode=yes \
  -o StrictHostKeyChecking=yes \
  -o ExitOnForwardFailure=yes \
  -o ConnectTimeout=10 \
  -o ServerAliveInterval=25 \
  -o ServerAliveCountMax=3 \
  -R 127.0.0.1:14181:127.0.0.1:4181 \
  crm-tunnel@192.210.169.219
