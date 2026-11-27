#!/usr/bin/env python3
"""Production 4193 signed GET M726 route proof, no worker spawn or SMTP.

The new supervisor remains explicitly NOT commissioned. Both registered
owners must receive HTTP 423 and no worker side effects. Existing 4180
orchestration and real 4192/4193 mailboxes are untouched.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_supervisor_m726 as SUP


def main():
    names=(
        ("mail_alex_lanjing","alex@lanjingchemical.com"),
        ("mail_a6e786a997ce430bb9f5","iris@lanjingchemical.com"),
    )
    db=ROOT/"server/data/lanjing_crm.db"
    with closing(sqlite3.connect(
            db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as c:
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        owners={}
        for account,mail in names:
            rows=c.execute(
                """SELECT u.id FROM channel_accounts a
                   JOIN user_channel_bindings b ON b.account_id=a.id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE a.id=? AND a.address_normalized=?
                   AND a.company_id='LANJING' AND a.channel='email'
                   AND u.status='active' AND b.active=1
                   AND b.permission='owner'""",(account,mail)).fetchall()
            if len(rows)!=1:
                raise RuntimeError("Mailbox identity not unique")
            owners[account]=rows[0]["id"]
    observations={}
    with httpx.Client(trust_env=False,timeout=8) as client:
        for account,actor in owners.items():
            response=client.get(
                "http://127.0.0.1:4193"+SUP.target(account),
                headers=SUP.signed_headers(account,actor))
            if (response.status_code!=423 or
                response.json().get("status")!="supervisor_not_commissioned"):
                raise RuntimeError("Production supervisor may be enabled")
            observations[account]="signed_owner_route_disabled"
    return {"ok":True,"port":4193,
            "worker_route_registered":True,
            "production_supervisor_enabled":False,
            "worker_spawned_by_verification":False,
            "smtp_calls":0,"imap_calls":0,
            "accounts":observations}


if __name__=="__main__":
    try:print(json.dumps(main(),ensure_ascii=False,sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
