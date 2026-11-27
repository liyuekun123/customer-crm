#!/bin/bash
# M736: code-only 4181 signed-login gateway reload. Never rotate passwords
# or touch 4180 / Alex 4192 / Iris 4193. No live customer mail operations.
set -euo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
[[ -x "$PY" ]] || { echo M736_PYTHON_MISSING >&2; exit 2; }
[[ "$(id -u)" != "0" ]] || { echo M736_ROOT_REFUSED >&2; exit 2; }
[[ ! -e runtime/crm_inbound_release_hold_m716 ]] || {
  echo M736_MAINTENANCE_HOLD_PRESENT >&2; exit 2; }
[[ "$(cat runtime/alex_inbound_cutover_m715.active 2>/dev/null)" == "m715-alex-4192-signed-v1" ]] || {
  echo M736_SIGNED_INBOUND_MARKER_MISSING >&2; exit 2; }
"$PY" -m py_compile server/auth_gateway.py server/router_self_mailbox_m678.py server/multi_sales_mail_admin_m677.py server/multi_sales_smtp_settings_m736.py
"$PY" -m py_compile server/multi_sales_smtp_vault_m737.py
"$PY" -m py_compile server/multi_sales_smtp_auth_only_m738.py
"$PY" -m py_compile server/multi_sales_smtp_auth_receipt_m740.py
node --check web/smtp_settings_m736.js
node --check web/app.js
"$PY" - <<'PY'
import sqlite3
from pathlib import Path
db=Path("server/data/lanjing_crm.db")
with sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True) as c:
    c.execute("PRAGMA query_only=ON")
    assert c.execute("PRAGMA quick_check").fetchone()[0]=="ok"
with sqlite3.connect(Path("runtime/iris_email_outbox.db").resolve().as_uri()+"?mode=ro",uri=True) as c:
    c.execute("PRAGMA query_only=ON")
    assert c.execute("PRAGMA quick_check").fetchone()[0]=="ok"
    assert c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]==0
print("M736_SOURCE_AND_QUEUES_SAFE")
PY
for port in 4180 4192 4193; do
  uri=/health
  [[ "$port" == 4180 ]] && uri=/api/health
  code="$(curl --noproxy '*' -s -o /dev/null --max-time 4 -w '%{http_code}' "http://127.0.0.1:$port$uri")"
  [[ "$code" == "200" ]] || { echo "M736_DEPENDENCY_$port=$code" >&2; exit 2; }
done
before="$(launchctl list | awk '$3=="com.luoke.customercrm.authgateway"{print $1}')"
[[ "$before" =~ ^[0-9]+$ ]] || { echo M736_AUTH_GATEWAY_NOT_ACTIVE >&2; exit 2; }
echo "M736_4181_RESTART_REQUESTED old_pid=$before"
# Same existing launchd control as set_crm_gateway_password.sh, but no
# password/session-secret updates, no other service kickstarts.
launchctl kickstart -k "gui/$(id -u)/com.luoke.customercrm.authgateway"
after=""
for _ in $(seq 1 40); do
  after="$(launchctl list | awk '$3=="com.luoke.customercrm.authgateway"{print $1}')"
  if [[ "$after" =~ ^[0-9]+$ ]] && [[ "$after" != "$before" ]]; then
    # A normal gateway restart briefly refuses TCP connections. Do not
    # abort the health poll on curl exit 7 before the new PID becomes ready.
    code="$(curl --noproxy '*' -s -o /dev/null --max-time 3 -w '%{http_code}' http://127.0.0.1:4181/_auth/login || true)"
    [[ "$code" == "200" ]] && break
  fi
  sleep 0.5
done
[[ "$after" =~ ^[0-9]+$ && "$after" != "$before" && "$code" == "200" ]] || {
  echo M736_4181_RELOAD_UNVERIFIED >&2; exit 3; }
echo "M736_4181_RESTART_COMPLETE new_pid=$after login_http=$code"
for port in 4180 4192 4193; do
  uri=/health
  [[ "$port" == 4180 ]] && uri=/api/health
  code="$(curl --noproxy '*' -s -o /dev/null --max-time 4 -w '%{http_code}' "http://127.0.0.1:$port$uri")"
  [[ "$code" == "200" ]] || { echo "M736_SERVICE_$port_FAILED=$code" >&2; exit 3; }
done
echo M736_4180_4192_4193_UNCHANGED_HEALTHY
