#!/bin/bash
# Local-only Iris pilot; two independent loopback servers.
# No production LaunchAgent, SMTP/IMAP, WhatsApp or acquisition affected.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd -P)"
DB="$ROOT/server/data/lanjing_iris_readonly_pilot.db"
PY="$ROOT/.venv/bin/python"

if [[ ! -f "$DB" || ! -x "$PY" ]]; then
  echo "请先执行：.venv/bin/python server/multi_sales_pilot_provision.py" >&2
  exit 1
fi
for entry in "com.lanjing.crm.pilot.login|iris@lanjingchemical.com" \
             "com.lanjing.crm.pilot.session|session"; do
  service="$(printf '%s' "$entry" | cut -d'|' -f1)"
  account="$(printf '%s' "$entry" | cut -d'|' -f2)"
  if ! /usr/bin/security find-generic-password -s "$service" -a "$account" >/dev/null 2>&1; then
    echo "缺少独立试用凭据，请先运行：bash scripts/set_iris_pilot_keychain.sh" >&2
    exit 1
  fi
done

unset CRM_GATEWAY_PASSWORD CRM_GATEWAY_SESSION_SECRET
export CRM_MULTI_PILOT_ENABLED=1
export CRM_MULTI_PILOT_DB="$DB"
export CRM_DB="$DB"
export CRM_GATEWAY_SESSION_KEYCHAIN_SERVICE="com.lanjing.crm.pilot.session"
export CRM_GATEWAY_SESSION_KEYCHAIN_ACCOUNT="session"
export CRM_GATEWAY_KEYCHAIN_SERVICE="com.lanjing.crm.pilot.login"
export CRM_GATEWAY_SESSION_COOKIE="lanjing_pilot_session_v1"
export CRM_GATEWAY_UPSTREAM="http://127.0.0.1:4280"
export CRM_MULTI_USER_AUTH=1

"$PY" - <<'PY'
import socket
for port in (4280,4281):
 with socket.socket() as s:
  s.settimeout(1)
  if s.connect_ex(('127.0.0.1',port))==0:
   raise SystemExit(f'试用端口 {port} 已被占用，拒绝启动')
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

echo "启动只读试用内部端：127.0.0.1:4280"
(
 cd server
 "$PY" -m uvicorn multi_sales_pilot_entrypoint:create_app --factory \
  --host 127.0.0.1 --port 4280
) &
backend_pid="$!"

"$PY" - <<'PY'
import time,urllib.request
op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for attempt in range(36):
 try:
  with op.open('http://127.0.0.1:4280/health',timeout=1) as r:
   if r.status==200:break
 except OSError:
  pass
 time.sleep(.25)
else: raise SystemExit('内部试用业务端启动失败')
PY

echo "启动独立登录网关：127.0.0.1:4281"
(
 cd server
 "$PY" -m uvicorn multi_sales_pilot_gateway:create_app --factory \
  --host 127.0.0.1 --port 4281
) &
gateway_pid="$!"

echo "Mac 浏览器试用地址：http://localhost:4281/_auth/login"
echo "登录邮箱：iris@lanjingchemical.com"
echo "只读虚构客户演示；Ctrl+C 停止。正式 CRM 不受影响。"
wait "$gateway_pid"
