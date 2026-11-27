#!/bin/bash
# Install only the independent Iris 4193 service after its real credentials
# have been entered and verified by setup_iris_email_mcp.py.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd -P)"
LABEL="com.lanjing.crm.iris.emailmcp"
SERVICE="com.lanjing.crm.email.iris"
ACCOUNT="iris@lanjingchemical.com"
SRC="$ROOT/scripts/$LABEL.plist"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"

[[ -f "$SRC" && -x "$ROOT/../luoke-email-mcp/.venv/bin/python" ]] || {
  echo "Missing independent Email MCP or launch definition" >&2; exit 1;
}
/usr/bin/security find-generic-password -s "$SERVICE" -a "$ACCOUNT" >/dev/null 2>&1 || {
  echo "Mailbox not yet connected. First run: python3 scripts/setup_iris_email_mcp.py" >&2; exit 2;
}
mkdir -p "$HOME/Library/LaunchAgents" "$ROOT/runtime"
cp "$SRC" "$DEST"
chmod 644 "$DEST"
if ! /bin/launchctl bootstrap "gui/$(id -u)" "$DEST" 2>/dev/null; then
  /bin/launchctl kickstart -k "gui/$(id -u)/$LABEL"
fi
echo "Iris Email MCP start requested. Status is shown in CRM > 邮箱与 WhatsApp > 检查邮箱连接."
echo "No client email has been sent; CRM outbound remains separately controlled."
