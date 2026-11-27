#!/usr/bin/env python3
"""Formal Alex/Iris migration blockers, 2 read-only queue snapshots only."""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_cutover_fence_m731 as FENCE

ACCOUNTS=("mail_alex_lanjing","mail_a6e786a997ce430bb9f5")


def main():
    db=ROOT/"server/data/lanjing_crm.db"
    actors=[]
    with closing(sqlite3.connect(
            db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise RuntimeError("Production CRM integrity failed")
        for account in ACCOUNTS:
            rows=conn.execute(
                """SELECT b.user_id FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE a.id=? AND a.company_id='LANJING'
                     AND a.channel='email' AND b.active=1
                     AND b.permission='owner' AND u.status='active'""",
                (account,)).fetchall()
            if len(rows)!=1:
                raise RuntimeError("Mailbox owner ambiguous")
            actors.append((rows[0][0],account))
    report=FENCE.inspect_twice(db,ROOT/"runtime",tuple(actors))
    if (report["can_send"] is not False
            or report["can_execute_cutover"] is not False
            or report["may_stop_4192"] is not False):
        raise RuntimeError("Unsafe sender release detected")
    return report


if __name__=="__main__":
    try:print(json.dumps(main(),sort_keys=True,ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
