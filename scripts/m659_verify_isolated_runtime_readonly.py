"""Read-only production audit of 4193 N-account runtime identities.

No SMTP, IMAP, credential material, outbound queue mutations or employee
approval. Verify Alex's existing 4192 sender remains unaffected.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_m658 as HUB


def audit():
    path=ROOT/"server/data/lanjing_crm.db"
    with sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True) as c:
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        integrity=c.execute("PRAGMA quick_check").fetchone()[0]
        accounts=c.execute("""SELECT u.id uid,u.username,c.id account_id
           FROM crm_users u
           JOIN user_channel_bindings b ON b.user_id=u.id AND b.permission='owner'
           JOIN channel_accounts c ON c.id=b.account_id
           WHERE u.username IN ('alexli','iris@lanjingchemical.com')
           AND c.company_id='LANJING' AND c.channel='email'""").fetchall()
    result={"mode":"production_read_only","crm_integrity":integrity,
            "accounts":[],"crm_business_mutations":0,"smtp_actions":0,"imap_actions":0}
    if len(accounts)!=2:
        result["result"]="incomplete_accounts"
        return result
    with httpx.Client(base_url="http://127.0.0.1:4193",
                      follow_redirects=False,trust_env=False,timeout=8) as client:
        for a in accounts:
            endpoint=RUNTIME.target(a["account_id"])
            anonymous=client.get(endpoint)
            response=client.get(endpoint,headers=RUNTIME.signed_headers(
                a["account_id"],a["uid"]))
            data=response.json() if response.status_code==200 else {}
            ok=(anonymous.status_code==401 and response.status_code==200
                and data.get("account_id")==a["account_id"]
                and data.get("hub_port")==4193
                and data.get("runtime_state") in
                    ("unprovisioned","provisioned_inactive")
                and data.get("account_isolated") is True
                and data.get("worker_process_running") is False
                and data.get("credential_loaded") is False
                and data.get("outbound_enabled") is False
                and data.get("can_send") is False)
            result["accounts"].append({
                "username":a["username"],"http":response.status_code,
                "anonymous_http":anonymous.status_code,
                "runtime_state":data.get("runtime_state"),
                "worker_running":data.get("worker_process_running"),
                "outbound_enabled":data.get("outbound_enabled"),
                "ok":ok})
        health=client.get("/health")
        info=health.json() if health.status_code==200 else {}
        result["4193_iris_compatible"]=(health.status_code==200
            and info.get("mailbox_id")==HUB.IRIS and info.get("read_only") is True
            and info.get("outbound_enabled") is False)
    with httpx.Client(trust_env=False,timeout=8) as client:
        r=client.get("http://127.0.0.1:4192/health")
        d=r.json() if r.status_code==200 else {}
        result["4192_alex_unchanged"]=(r.status_code==200
            and d.get("mailbox_id")==HUB.LEGACY_ALEX
            and d.get("outbound_enabled") is True)
    result["result"]=("pass" if integrity=="ok"
         and result["4192_alex_unchanged"]
         and result["4193_iris_compatible"]
         and all(a["ok"] for a in result["accounts"])
         else "needs_review")
    return result


if __name__=="__main__":
    try:output=audit()
    except Exception as exc:output={
        "result":"audit_unavailable","error_type":type(exc).__name__,
        "crm_business_mutations":0,"smtp_actions":0,"imap_actions":0}
    print(json.dumps(output,ensure_ascii=False,sort_keys=True))
