"""M6-70 production admission audit: no Keychain, IMAP, SMTP or writes.

Run from the CRM project root via the CRM venv. GET requests only to
127.0.0.1:4193 /health. Neither executes nor restarts production services.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_commission_m670 as M670


def _health(port:int):
    if port!=4193:
        raise M670.CommissionAuditError("Only Iris loopback health allowed")
    with httpx.Client(timeout=4,trust_env=False,
                      follow_redirects=False) as client:
        response=client.get("http://127.0.0.1:4193/health")
    if response.status_code!=200:
        raise M670.CommissionAuditError("4193 health not readable")
    return response.json()


def main():
    db=ROOT/"server/data/lanjing_crm.db"
    entries={}
    for email in (M670.IRIS,M670.LEGACY_ALEX):
        actor,account_id=M670.exact_owner_account(db,email)
        entries[email]=M670.audit_account(
            db,ROOT/"runtime",ROOT,actor,account_id,
            health_reader=_health)
    return {"ok":True,"mode":"production_readonly",
            "accounts":entries,"real_mail_actions":0,
            "keychain_reads":0,"crm_business_mutations":0,
            "real_release_authorized":False}


if __name__=="__main__":
    try:
        result=main()
    except (M670.CommissionAuditError,OSError,ValueError):
        result={"ok":False,"mode":"production_readonly",
                "error":"bounded_audit_unavailable","real_mail_actions":0,
                "keychain_reads":0,"crm_business_mutations":0}
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))
    raise SystemExit(0 if result["ok"] else 1)
