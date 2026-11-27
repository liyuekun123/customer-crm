#!/bin/bash
# Run interactively on the CRM Mac after creating a remotely managed Tunnel.
# The Cloudflare dashboard public hostname MUST target http://127.0.0.1:4181.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ! -x "/opt/homebrew/bin/cloudflared" ]]; then
  echo "cloudflared is not installed; run: brew install cloudflared" >&2
  exit 1
fi
echo "Paste the CRM Tunnel token from Cloudflare (input stays hidden):" >&2
IFS= read -r -s TUNNEL_TOKEN
echo >&2
if [[ "${#TUNNEL_TOKEN}" -lt 50 ]]; then
  echo "The Tunnel token is missing or unexpectedly short." >&2
  unset TUNNEL_TOKEN
  exit 2
fi
/usr/bin/security add-generic-password -U -s com.lanjing.crm.cloudflare-tunnel -a crm -w "$TUNNEL_TOKEN" >/dev/null
unset TUNNEL_TOKEN
PLIST="$(pwd)/com.lanjing.customercrm.cloudflaretunnel.plist"
plutil -lint "$PLIST" >/dev/null
mkdir -p "$HOME/Library/LaunchAgents"
cp "$PLIST" "$HOME/Library/LaunchAgents/com.lanjing.customercrm.cloudflaretunnel.plist"
DOMAIN="gui/$(id -u)"
LABEL="com.lanjing.customercrm.cloudflaretunnel"
if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
  launchctl kickstart -k "$DOMAIN/$LABEL"
else
  launchctl bootstrap "$DOMAIN" "$HOME/Library/LaunchAgents/$LABEL.plist"
fi
echo "Connector installed. In Cloudflare, route the public hostname to http://127.0.0.1:4181 (never 4180)." >&2
