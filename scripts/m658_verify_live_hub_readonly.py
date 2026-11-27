"""Read-only live 4193 multi-mailbox hub verification. Never sends or syncs.

No business mutations, no keys/passwords/tokens in output, no SMTP or IMAP.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))

import multi_sales_mail_hub_m658 as HUB


def audit():
    database=ROOT/"server/data/lanjing_crm.db"
    report={"mode":"read_only","mail_sent":False,"crm_business_mutations":0}
    with sqlite3.connect(database.resolve().as_uri()+"?mode=ro",uri=True) as db:
        db.row_factory=sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        report["crm_integrity"]=db.execute("PRAGMA quick_check").fetchone()[0]
        actors=db.execute("""SELECT u.id uid,u.username,c.id aid,
                  c.address_normalized address
             FROM crm_users u
             JOIN user_channel_bindings b ON b.user_id=u.id AND b.permission='owner'
             JOIN channel_accounts c ON c.id=b.account_id
             WHERE u.username IN ('alexli','iris@lanjingchemical.com')
               AND c.company_id='LANJING' AND c.channel='email'""").fetchall()
        if len(actors)!=2:
            return {**report,"result":"account_mapping_incomplete"}
    with httpx.Client(base_url="http://127.0.0.1:4193",
                      timeout=10,trust_env=False,follow_redirects=False) as web:
        health=web.get("/health")
        report["4193_health_http"]=health.status_code
        if health.status_code!=200:return {**report,"result":"4193_unavailable"}
        legacy=health.json()
        report["iris_compatibility_healthy"]=(legacy.get("ok") is True
            and legacy.get("mailbox_id")==HUB.IRIS
            and legacy.get("outbound_enabled") is False)
        report["4193_legacy_read_only"]=legacy.get("read_only")
        statuses=[]
        for row in actors:
            url=HUB.target(row["aid"])
            anonymous=web.get(url)
            signed=HUB.signed_headers(row["aid"],row["uid"])
            response=web.get(url,headers=signed)
            own=(response.json() if response.status_code==200 else {})
            expected_state=("legacy_4192_not_migrated"
                            if row["username"]=="alexli" else
                            "iris_compatibility_worker")
            statuses.append({
                "account":row["username"],
                "anonymous_http":anonymous.status_code,
                "signed_http":response.status_code,
                "recognized":own.get("hub_registered") is True,
                "compatibility_mode":own.get("compatibility_mode"),
                "read_only":own.get("read_only"),
                "outbound_enabled":own.get("outbound_enabled"),
                "queue_slot":own.get("queue_slot"),
                "pass":(anonymous.status_code==401 and response.status_code==200
                        and own.get("compatibility_mode")==expected_state
                        and own.get("read_only") is True
                        and own.get("outbound_enabled") is False
                        and own.get("can_send") is False)
            })
        report["accounts"]=[{k:v for k,v in s.items() if k!="queue_slot"}
                            for s in statuses]
        report["queues_distinct"]=(len({s["queue_slot"] for s in statuses})==2
                                   and all(len(s["queue_slot"] or "")==64 for s in statuses))
    with httpx.Client(timeout=7,trust_env=False) as web:
        alex=web.get("http://127.0.0.1:4192/health")
        report["4192_health_http"]=alex.status_code
        report["4192_alex_unchanged"]=(alex.status_code==200
            and alex.json().get("mailbox_id")==HUB.LEGACY_ALEX
            and alex.json().get("outbound_enabled") is True)
    report["result"]=("pass" if report["crm_integrity"]=="ok"
        and report["iris_compatibility_healthy"]
        and report["queues_distinct"]
        and report["4192_alex_unchanged"]
        and all(s["pass"] for s in statuses) else "needs_review")
    return report


if __name__=="__main__":
    try:result=audit()
    except Exception as exc:
        result={"result":"audit_unavailable","error_type":type(exc).__name__,
                "mail_sent":False,"crm_business_mutations":0}
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))
