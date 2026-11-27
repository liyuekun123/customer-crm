#!/bin/bash
# M6-18 Iris real-company CRM read-only gateway, loopback only.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd -P)"
PY="$ROOT/.venv/bin/python"
IDENTITY="$ROOT/server/data/lanjing_iris_readonly_pilot.db"
LIVE="$ROOT/server/data/lanjing_crm.db"
if [[ ! -x "$PY" || ! -f "$IDENTITY" || ! -f "$LIVE" ]]; then
 echo "独立登录数据库或正式 CRM 尚未就绪，拒绝启动。" >&2; exit 1
fi
for pair in "com.lanjing.crm.pilot.login|iris@lanjingchemical.com" \
            "com.lanjing.crm.pilot.session|session"; do
 IFS='|' read -r service account <<< "$pair"
 /usr/bin/security find-generic-password -s "$service" -a "$account" >/dev/null 2>&1 || {
  echo "Iris 独立 Keychain 密钥未配置，拒绝启动。" >&2; exit 1
 }
done
unset CRM_GATEWAY_PASSWORD CRM_GATEWAY_SESSION_SECRET
export CRM_IRIS_LIVE_READONLY_ENABLED=1
export CRM_IRIS_IDENTITY_DB="$IDENTITY"
export CRM_GATEWAY_SESSION_COOKIE="lanjing_live_ro_session_v1"
export CRM_GATEWAY_UPSTREAM="http://127.0.0.1:4290"
export CRM_GATEWAY_KEYCHAIN_SERVICE="com.lanjing.crm.pilot.login"
export CRM_GATEWAY_SESSION_KEYCHAIN_SERVICE="com.lanjing.crm.pilot.session"
export CRM_GATEWAY_SESSION_KEYCHAIN_ACCOUNT="session"
export CRM_MULTI_USER_AUTH=0

"$PY" - <<'PY'
import socket
for port in (4290,4291):
 with socket.socket() as s:
  s.settimeout(1)
  if s.connect_ex(("127.0.0.1",port))==0:
   raise SystemExit(f"Port {port} already occupied")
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
 "$PY" -m uvicorn multi_sales_live_readonly_entrypoint:create_readonly_app \
  --factory --host 127.0.0.1 --port 4290
) &
backend_pid="$!"

"$PY" - <<'PY'
import urllib.request,time
op=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for _ in range(40):
 try:
  with op.open("http://127.0.0.1:4290/health",timeout=1) as r:
   if r.status==200:break
 except OSError:pass
 time.sleep(.25)
else:raise SystemExit("Iris read-only backend failed to start")
PY

(
 cd server
 "$PY" -m uvicorn multi_sales_live_readonly_gateway:create_app \
  --factory --host 127.0.0.1 --port 4291
) &
gateway_pid="$!"

echo "Iris 正式客户数据只读入口：http://127.0.0.1:4291/"
echo "登录邮箱：iris@lanjingchemical.com（使用原密码）"
echo "共享客户目录读取真实澜晶 CRM；当前没有为 Iris 分配客户。"
echo "不能编辑、审批、发送或开发客户；Ctrl+C 结束本机服务。"
echo "Alex 原 CRM、自动运营和发信服务完全不变。"
wait "$gateway_pid"
