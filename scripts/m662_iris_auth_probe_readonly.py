"""One-shot Iris-only Hostinger auth diagnosis. Never sends or fetches mail.

Requires an explicit --probe-iris flag. Alex 4192 is never touched.
No secrets are written to stdout, logs, command args, SQLite or environment.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/"server"))
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_auth_probe_m662 as PROBE


def run():
    db=BASE/"server/data/lanjing_crm.db"
    with sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True) as conn:
        conn.execute("PRAGMA query_only=ON")
        rows=conn.execute("""SELECT u.id,c.id FROM crm_users u
              JOIN user_channel_bindings b ON b.user_id=u.id
              JOIN channel_accounts c ON c.id=b.account_id
              WHERE u.username='iris@lanjingchemical.com'
                AND u.status='active' AND b.active=1 AND b.permission='owner'
                AND c.address_normalized='iris@lanjingchemical.com'
                AND c.company_id='LANJING' AND c.channel='email'""").fetchall()
    if len(rows)!=1:
        return {"ok":False,"error":"iris_binding_not_unique",
                "emails_sent":0,"crm_changed":False}
    actor,account=rows[0]
    spec,check=PROBE.checked_registration(db,actor,account,BASE/"runtime")
    result=PROBE.verify_one_shot(
        spec,secret_reader=PROBE.MacKeychainReader(),
        iris_compatibility=True,account_check=check)
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--probe-iris",action="store_true",required=True)
    args=parser.parse_args()
    try:result=run()
    except (PROBE.MailAuthProbeError,HUB.MailHubRegistryError,
            sqlite3.Error,OSError):
        result={"ok":False,"error":"probe_refused_or_unavailable",
                "emails_sent":0,"crm_changed":False}
    print(json.dumps(result,sort_keys=True,ensure_ascii=False))
