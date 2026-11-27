#!/bin/bash
# Read-only readiness checks. Never sends email or restarts services.
set -u
cd "$(dirname "$0")/.." || exit 2
printf 'LJ-03 preflight (no send, no restart)\n'
.venv/bin/python - <<'PY'
from pathlib import Path
import stat
p=Path('../luoke-email-mcp/.env.lanjing.private')
print('private_config:', 'present' if p.is_file() else 'MISSING — run interactive mailbox setup')
if p.is_file():
 print('permissions_0600:', stat.S_IMODE(p.stat().st_mode)==0o600)
 from dotenv import dotenv_values
 cfg=dotenv_values(p)
 print('exact_sender:', cfg.get('MAIL_USER')=='alex@lanjingchemical.com')
 print('separate_queue:', bool(cfg.get('QUEUE_DB')) and 'lanjing_outbox.db' in cfg.get('QUEUE_DB',''))
print('live_CRM_status_API: check separately after controlled deployment')
PY
curl --max-time 3 -s -o /dev/null -w 'live_CRM_lanjing_status_http: %{http_code}\n' http://127.0.0.1:4180/api/lanjing/status || true
