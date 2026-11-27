#!/bin/bash
# Iris formal single-CRM login sidecar: independent 4290/4291, no Alex restart.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd -P)"
PY="$ROOT/.venv/bin/python"
LIVE="$ROOT/server/data/lanjing_crm.db"
if [[ ! -x "$PY" || ! -f "$LIVE" ]]; then
 echo "Iris formal read-only prerequisites missing" >&2; exit 1
fi
for pair in 'com.lanjing.crm.pilot.login|iris@lanjingchemical.com' \
            'com.lanjing.crm.pilot.session|session'; do
 IFS='|' read -r service account <<< "$pair"
 /usr/bin/security find-generic-password -s "$service" -a "$account" >/dev/null 2>&1 || {
  echo "Independent Iris Keychain credential not available" >&2; exit 1
 }
done
unset CRM_GATEWAY_PASSWORD CRM_GATEWAY_SESSION_SECRET
export CRM_EMPLOYEE_UNIFIED_READONLY_ENABLED=1
export CRM_EMPLOYEE_SCOPED_WRITES_ENABLED=1
export CRM_GATEWAY_SESSION_COOKIE='lanjing_formal_iris_ro_session_v1'
export CRM_GATEWAY_UPSTREAM='http://127.0.0.1:4290'
export CRM_MULTI_USER_AUTH=0
export CRM_MULTI_EMPLOYEE_CUSTOMER_CREATE_ENABLED=0
export CRM_MULTI_EMAIL_OUTBOUND_APPROVED=0
export CRM_EMAIL_MCP_ALLOWED_PORTS='4193'

"$PY" - <<'PY'
import socket
for port in (4290,4291):
 with socket.socket() as s:
  s.settimeout(1)
  if s.connect_ex(('127.0.0.1',port))==0:
   raise SystemExit(f'Port {port} occupied; will not disturb it')
PY

backend_pid=""
gateway_pid=""
cleanup() {
 trap - EXIT INT TERM
 if [[ -n "$gateway_pid" ]]; then kill "$gateway_pid" 2>/dev/null || true; fi
 if [[ -n "$backend_pid" ]]; then kill "$backend_pid" 2>/dev/null || true; fi
 wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM
(
 cd server
 "$PY" -m uvicorn multi_sales_formal_readonly_entrypoint:create_readonly_app \
  --factory --host 127.0.0.1 --port 4290
) &
backend_pid="$!"
"$PY" - <<'PY'
import urllib.request,time
op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for _ in range(40):
 try:
  with op.open('http://127.0.0.1:4290/health',timeout=1) as resp:
   if resp.status==200:break
 except OSError: pass
 time.sleep(.25)
else:raise SystemExit('Formal read-only backend failed to start')
PY
(
 cd server
 "$PY" -m uvicorn multi_sales_formal_readonly_gateway:create_app \
  --factory --host 127.0.0.1 --port 4291
) &
gateway_pid="$!"
echo 'Iris formal CRM-only read access: http://127.0.0.1:4291/'
echo 'Company customers are shared; all business writes and personal communications disabled.'
wait "$gateway_pid"
