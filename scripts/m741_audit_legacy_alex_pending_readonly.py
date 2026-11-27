#!/usr/bin/env python3
"""M741: strictly read-only LIVE Alex 4192 queue/correspondence counts.

Does not open message bodies/attachments/credentials, queue, send or migrate.
No account IDs or customer email IDs are accepted from CLI arguments.
"""
from __future__ import annotations
import json
from pathlib import Path
import sqlite3
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))

import multi_sales_legacy_handoff_audit_m741 as M

ACCOUNT="mail_alex_lanjing"


def audit(root:Path=ROOT,*,queue_map=None)->dict:
    root=Path(root).resolve()
    database=root/"server/data/lanjing_crm.db"
    with sqlite3.connect(database.resolve().as_uri()+"?mode=ro",
                         uri=True,timeout=6) as conn:
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise M.LegacyQueueAuditError("CRM integrity not proven")
        binding=conn.execute(
            """SELECT b.user_id FROM user_channel_bindings b
               JOIN channel_accounts a ON a.id=b.account_id
               JOIN crm_users u ON u.id=b.user_id
               WHERE a.id=? AND a.company_id='LANJING' AND a.channel='email'
                 AND b.active=1 AND b.permission='owner' AND u.status='active'""",
            (ACCOUNT,)).fetchall()
        if len(binding)!=1:
            raise M.LegacyQueueAuditError("Legacy owner unavailable")
    result=M.inspect_readonly(
        database,root/"runtime",binding[0][0],ACCOUNT,queue_map=queue_map)
    if (result["can_send"] is not False or result["can_migrate"] is not False
            or result["legacy_writer_exclusion_acquired"] is not False):
        raise M.LegacyQueueAuditError("Live cutover permission forbidden")
    return result


if __name__=="__main__":
    try:
        if len(sys.argv)!=1:
            raise M.LegacyQueueAuditError("No production arguments permitted")
        print(json.dumps(audit(),sort_keys=True,ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        raise SystemExit(2)
