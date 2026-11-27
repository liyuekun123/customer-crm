#!/usr/bin/env python3
"""Read-only 4193 M722 disabled-route proof; no IMAP read and NO SMTP send.

Constructs a correctly HMAC-authenticated fake nonce request for each real
registered owner. Expected HTTP 423 proves the account-scoped shadow route
is loaded but cannot call either physical mailbox. Never prints any secret.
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
import multi_sales_mail_hub_imap_m722 as HUB
import multi_sales_imap_attestation_m710 as SIGN


def main():
    data=ROOT/"server/data/lanjing_crm.db"
    accounts=(
        ("mail_alex_lanjing","alex@lanjingchemical.com"),
        ("mail_a6e786a997ce430bb9f5","iris@lanjingchemical.com"),
    )
    with closing(sqlite3.connect(
            data.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        resolved=[]
        for account,email in accounts:
            rows=conn.execute(
                """SELECT u.id FROM channel_accounts c
                   JOIN user_channel_bindings b ON b.account_id=c.id
                   JOIN crm_users u ON u.id=b.user_id
                   WHERE c.id=? AND c.address_normalized=? AND
                     c.company_id='LANJING' AND c.channel='email'
                     AND b.active=1 AND b.permission='owner'
                     AND u.status='active'""",(account,email)).fetchall()
            if len(rows)!=1:
                raise RuntimeError("M722 mailbox ownership preflight failed")
            resolved.append((account,rows[0]["id"]))
    observations={}
    with httpx.Client(timeout=8,trust_env=False) as client:
        for account,actor in resolved:
            payload={"folder":"INBOX","after_uid":0,"limit":1,
                     "receipt_nonce":SIGN.nonce()}
            body=json.dumps(payload).encode()
            path=HUB.target(account,"replies")
            headers=HUB.signed_headers(account,actor,"replies",body)
            response=client.post("http://127.0.0.1:4193"+path,
                                 content=body,headers={
                                     **headers,"content-type":"application/json"})
            if (response.status_code!=423 or
                    response.json().get("status")!="shadow_not_commissioned"):
                raise RuntimeError(
                    "M722 shadow route is not safely disabled for "+account)
            observations[account]="authenticated_read_only_shadow_disabled"
    return {"ok":True,"port":4193,"shadow_active":False,
            "smtp_unchanged":True,"imap_scans_performed":0,
            "accounts":observations}


if __name__=="__main__":
    try:print(json.dumps(main(),ensure_ascii=False,sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__},
                         sort_keys=True))
        sys.exit(2)
