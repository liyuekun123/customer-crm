"""Iris isolated mailbox AUTH readiness, strictly read-only and no secrets.

No Keychain query, IMAP or SMTP. Reports exactly what is NOT verified.
Checks formal 4192/4193 health, independent 4193 disabled queue
and per-account credential descriptor, never the credential value.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_commission_m670 as C
import multi_sales_mail_hub_readiness_m674 as AUTH


def _health(port):
    if port not in (4192,4193):
        raise AUTH.ReadinessError("Only official mail service health allowed")
    try:
        with httpx.Client(timeout=4,trust_env=False,
                          follow_redirects=False) as client:
            result=client.get(f"http://127.0.0.1:{port}/health")
        if result.status_code!=200:
            raise AUTH.ReadinessError("Bound mail service not healthy")
        return result.json()
    except (httpx.HTTPError,ValueError):
        raise AUTH.ReadinessError("Bound mail service health unavailable") from None


def audit():
    crm=ROOT/"server/data/lanjing_crm.db"
    actor,account=C.exact_owner_account(crm,C.IRIS)
    current=AUTH.inspect_readonly(crm,ROOT/"runtime",actor,account)
    alex=_health(4192)
    iris=_health(4193)
    if (alex.get("mailbox_id")!="alex@lanjingchemical.com"
        or alex.get("outbound_enabled") is not True
        or iris.get("mailbox_id")!=C.IRIS
        or iris.get("read_only") is not True
        or iris.get("outbound_enabled") is not False
        or iris.get("m671_enqueue_release_enabled") is not False
        or iris.get("m670_smtp_release_enabled") is not False):
        raise AUTH.ReadinessError("Mail service identity or safety gate invalid")
    return {**current,"legacy_4192_untouched":True,
            "legacy_4193_outbound_disabled":True,
            "per_account_credential_auth_ready":False,
            "real_probe_performed":False,
            "real_smtp_actions":0,"real_imap_actions":0,
            "all_mail_writes":0}


if __name__=="__main__":
    try:
        result=audit()
    except (AUTH.ReadinessError,C.CommissionAuditError,OSError):
        result={"ok":False,"reason":"readiness_unavailable",
                "can_send":False,"real_probe_performed":False,
                "all_mail_writes":0}
    print(json.dumps(result,ensure_ascii=False,sort_keys=True))
    raise SystemExit(0 if result["ok"] else 1)
