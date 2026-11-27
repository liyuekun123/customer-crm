#!/bin/bash
# NOT an internet-facing gateway. A separate local canary, port 4294 only.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd -P)"
export PYTHONPATH="$ROOT/server${PYTHONPATH:+:$PYTHONPATH}"
unset CRM_GATEWAY_PASSWORD CRM_GATEWAY_SESSION_SECRET
test -f "$ROOT/server/data/lanjing_crm.db" || exit 78
test -x "$ROOT/.venv/bin/python" || exit 78

# Do not overwrite or stop any of the active 4180, 4181, 4192, 4290, 4291.
"$ROOT/.venv/bin/python" - <<'PY'
import socket
with socket.socket() as s:
    if s.connect_ex(('127.0.0.1',4294))==0:
        raise SystemExit('M6-39 canary 4294 already occupied; refusing to overwrite')
PY

exec "$ROOT/.venv/bin/python" -m uvicorn \
  multi_sales_unified_entrypoint_m639:create_app --factory \
  --host 127.0.0.1 --port 4294 --timeout-graceful-shutdown 5
