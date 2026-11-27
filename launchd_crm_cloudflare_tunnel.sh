#!/bin/bash
# Cloudflare Tunnel is an outbound connector, not a VPN/network interface.
# Only the authenticated loopback gateway (4181) may be exposed publicly.
set -euo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
CF_BIN="/opt/homebrew/bin/cloudflared"
if [[ ! -x "$CF_BIN" ]]; then
  echo "CRM Cloudflare Tunnel: cloudflared is missing" >&2
  exit 78
fi

# Refuse to start if the protected gateway is unavailable.
if [[ "$(curl --noproxy '*' --silent --max-time 4 --output /dev/null --write-out '%{http_code}' http://127.0.0.1:4181/_auth/login)" != "200" ]]; then
  echo "CRM Cloudflare Tunnel: authenticated gateway unavailable (4181)" >&2
  exit 78
fi

# Never persist the token in a plist, source file, or CLI argument.
export TUNNEL_TOKEN="$(/usr/bin/security find-generic-password -s com.lanjing.crm.cloudflare-tunnel -a crm -w 2>/dev/null || true)"
if [[ -z "$TUNNEL_TOKEN" ]]; then
  echo "CRM Cloudflare Tunnel: token unavailable in macOS Keychain" >&2
  exit 78
fi
exec "$CF_BIN" tunnel --no-autoupdate --loglevel warn run
