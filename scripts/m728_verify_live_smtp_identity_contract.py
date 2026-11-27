#!/usr/bin/env python3
"""M728 formal Alex/Iris future credential identity, strict SQLite READ ONLY.

Never reads current or future credentials, SMTP password, MIME, customer
message, or Keychain item. Does not connect to any host or initialize a
mail queue. This is NOT an SMTP readiness grant.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_smtp_contract_m728 as SMTP

ACCOUNTS=("mail_alex_lanjing","mail_a6e786a997ce430bb9f5")


def main():
    db=ROOT/"server/data/lanjing_crm.db"
    with closing(sqlite3.connect(
            db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        actors=[]
        for account in ACCOUNTS:
            records=c.execute(
                """SELECT b.user_id FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE a.id=? AND a.channel='email'
                     AND a.company_id='LANJING'
                     AND b.active=1 AND b.permission='owner'
                     AND u.status='active'""",(account,)).fetchall()
            if len(records)!=1:
                raise RuntimeError("Formal mailbox has ambiguous owner")
            actors.append((records[0]["user_id"],account))
    proof=SMTP.inspect_pair_readonly(db,ROOT/"runtime",tuple(actors))
    if (proof.get("can_send") is not False
            or proof.get("smtp_connections_opened")!=0
            or proof.get("credential_values_read") is not False
            or proof.get("physical_4192_retired") is not False
            or not proof.get("unique_credential_references")):
        raise RuntimeError("Future SMTP contract cannot be trusted")
    # Keep actual descriptor fields private to the local process; output
    # only account IDs and anonymous fingerprints for comparison.
    return proof


if __name__=="__main__":
    try:print(json.dumps(main(),sort_keys=True,ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
