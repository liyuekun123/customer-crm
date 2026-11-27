#!/usr/bin/env python3
"""M730 future Alex/Iris Keychain ITEM EXISTENCE, never secrets or SMTP."""
from __future__ import annotations

import json
import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_commission_preflight_m730 as PRE

ACCOUNTS=("mail_alex_lanjing","mail_a6e786a997ce430bb9f5")


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--inspect-keychain-metadata",action="store_true",
                        help="opt in to item-presence lookup without reading secrets")
    options=parser.parse_args()
    db=ROOT/"server/data/lanjing_crm.db"
    owners=[]
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.execute("PRAGMA query_only=ON")
        if c.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise RuntimeError("Formal database integrity failed")
        for account in ACCOUNTS:
            rows=c.execute(
                """SELECT b.user_id FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE a.id=? AND a.company_id='LANJING'
                     AND a.channel='email' AND b.permission='owner'
                     AND b.active=1 AND u.status='active'""",(account,)).fetchall()
            if len(rows)!=1:raise RuntimeError("Mailbox owner ambiguous")
            owners.append((rows[0][0],account))
    proof=PRE.inspect_pair(
        db,ROOT/"runtime",tuple(owners),
        inspect_keychain_metadata=options.inspect_keychain_metadata)
    if proof["can_send"] or proof["ready_to_stop_4192"] or proof["keychain_secret_values_read"]:
        raise RuntimeError("Future SMTP incorrectly commissioned")
    return proof


if __name__=="__main__":
    try:print(json.dumps(main(),ensure_ascii=False,sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
