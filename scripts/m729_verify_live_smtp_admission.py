#!/usr/bin/env python3
"""Read-only formal SMTP migration blockers for exactly Alex and Iris.

No real MIME/body/attachment, Keychain, SMTP socket, IMAP, customer
research, queue claim or CRM write. It cannot grant sending rights.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_admission_m729 as ADMISSION

ACCOUNTS=("mail_alex_lanjing","mail_a6e786a997ce430bb9f5")


def main():
    db=ROOT/"server/data/lanjing_crm.db"
    actors={}
    with closing(sqlite3.connect(
            db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise RuntimeError("Production CRM integrity invalid")
        for account in ACCOUNTS:
            rows=conn.execute(
                """SELECT b.user_id FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE a.id=? AND a.channel='email' AND a.company_id='LANJING'
                     AND b.active=1 AND b.permission='owner'
                     AND u.status='active'""",(account,)).fetchall()
            if len(rows)!=1:
                raise RuntimeError("Formal unique mailbox owner unavailable")
            actors[account]=rows[0][0]
    reports={}
    for account,actor in actors.items():
        report=ADMISSION.inspect_account_readonly(
            db,ROOT/"runtime",actor,account)
        if (report.get("ok") is not True
                or report.get("can_send") is not False
                or report.get("approved_for_migration") is not False
                or report.get("smtp_messages_sent")!=0
                or report.get("mail_secrets_read") is not False):
            raise RuntimeError("A future mail worker was incorrectly released")
        reports[account]=report
    return {"ok":True,"mode":"strict_production_readonly",
            "mailboxes_checked":len(reports),
            "real_smtp_operations":0,"real_imap_operations":0,
            "production_mail_mutations":0,
            "can_send":False,"accounts":reports}


if __name__=="__main__":
    try:print(json.dumps(main(),ensure_ascii=False,sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
