#!/usr/bin/env python3
"""Explicit local maintenance CLI to bind already-running 4192 inbound-only.

--check is fully read-only; --activate is a deliberate, single-account
registry update only. Does not import email worker, read IMAP or change
customers, approval, SMTP, scheduled messages, or cursors.
"""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_legacy_mailbox_binding_m713 as BIND

DB=ROOT/"server/data/lanjing_crm.db"


def main():
    parser=argparse.ArgumentParser()
    choice=parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--check",action="store_true")
    choice.add_argument("--activate",action="store_true")
    args=parser.parse_args()
    if args.check:
        with sqlite3.connect(DB.resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as conn:
            conn.execute("PRAGMA query_only=ON")
            result=BIND.inspect(conn)
    else:
        with sqlite3.connect(DB,timeout=5) as conn:
            conn.execute("BEGIN IMMEDIATE")
            actor=conn.execute("""SELECT b.user_id FROM channel_accounts c
              JOIN user_channel_bindings b ON b.account_id=c.id AND b.active=1
              JOIN crm_users u ON u.id=b.user_id AND u.status='active'
              WHERE c.company_id='LANJING' AND c.channel='email'
                AND c.address_normalized=? AND b.permission='owner'
                AND u.role='admin'""",(BIND.MAILBOX,)).fetchall()
            if len(actor)!=1:
                raise BIND.LegacyBindingRefused("Unique owner administrator unavailable")
            result=BIND.activate(conn,actor_user_id=actor[0][0])
            conn.commit()
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))


if __name__=="__main__":
    main()
