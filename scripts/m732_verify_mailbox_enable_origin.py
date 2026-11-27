#!/usr/bin/env python3
"""Read-only Alex/Iris new-mailbox enable provenance; no send or writes."""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mailbox_enable_history_m732 as HISTORY


def main():
    db=ROOT/"server/data/lanjing_crm.db"
    accounts=("mail_alex_lanjing","mail_a6e786a997ce430bb9f5")
    owners=[]
    with closing(sqlite3.connect(
            db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.execute("PRAGMA query_only=ON")
        if c.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise RuntimeError("Formal CRM integrity unavailable")
        for account in accounts:
            rows=c.execute(
                """SELECT b.user_id FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE a.id=? AND a.company_id='LANJING'
                   AND a.channel='email' AND b.permission='owner'
                   AND b.active=1 AND u.status='active'""",
                (account,)).fetchall()
            if len(rows)!=1:
                raise RuntimeError("Mailbox owner binding ambiguous")
            owners.append((rows[0][0],account))
    return HISTORY.inspect_pair(db,tuple(owners))


if __name__=="__main__":
    try:print(json.dumps(main(),ensure_ascii=False,sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
