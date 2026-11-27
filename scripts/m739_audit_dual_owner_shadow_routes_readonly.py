#!/usr/bin/env python3
"""M739 read-only dual-owner routing and legacy handoff blockers.

No mail, SMTP, queue writes, password/ciphertext opens, Keychain or services.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_hub_route_readiness_m739 as M739

ACCOUNTS=("mail_alex_lanjing","mail_a6e786a997ce430bb9f5")


def audit(root:Path=ROOT,*,physical_map=None)->dict:
    root=Path(root).resolve()
    db=root/"server"/"data"/"lanjing_crm.db"
    with sqlite3.connect(db.resolve().as_uri()+"?mode=ro",
                         uri=True,timeout=6) as conn:
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise M739.RouteReadinessRefused("Formal CRM integrity failed")
        bindings=[]
        for account in ACCOUNTS:
            owners=conn.execute(
                """SELECT b.user_id FROM user_channel_bindings b
                   JOIN channel_accounts a ON a.id=b.account_id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE a.id=? AND a.company_id='LANJING'
                     AND a.channel='email' AND b.permission='owner'
                     AND b.active=1 AND u.status='active'""",
                (account,)).fetchall()
            if len(owners)!=1:
                raise M739.RouteReadinessRefused("Formal owner is ambiguous")
            bindings.append((owners[0][0],account))
    result=M739.inspect_pair(
        db,root/"runtime",tuple(bindings),
        physical_map=physical_map,metadata_only=True)
    if (result["can_send"] is not False or
            result["can_switch_transport"] is not False or
            result["physical_4192_retired"] is not False or
            result["profile_blob_opened_for_diagnostic"] is not False):
        raise M739.RouteReadinessRefused("Read-only cutover safety check failed")
    return result


if __name__=="__main__":
    try:print(json.dumps(audit(),sort_keys=True,ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
