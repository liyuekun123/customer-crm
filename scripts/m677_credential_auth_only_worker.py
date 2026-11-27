"""One-shot employee IMAP/SMTP AUTH diagnostic, NEVER email delivery.

Invoked only by the authenticated administrator gateway after a confirmed
same-origin request; it never starts with the background CRM/scheduler.
Uses the employee's exact independent Keychain descriptor, not legacy
Alex/Iris service credentials. Never fetches emails, enqueues or sends.
No password, mailbox contents or SMTP transcript are printed.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_admin_m677 as ADMIN
import multi_sales_mail_hub_auth_gate_m675 as GATE
import multi_sales_mail_hub_auth_m662 as AUTH
import multi_sales_mail_hub_readiness_m674 as READINESS


def run(account_id:str):
    db=ROOT/"server/data/lanjing_crm.db"
    spec=ADMIN.require_spec(db,ROOT/"runtime",account_id)
    if ADMIN.metadata_status(spec)!="present":
        return {"ok":False,"imap_authenticated":False,
                "smtp_authenticated":False,"reason":"credential_missing",
                "outbound_enabled":False}
    # Single-use child process only, not a global release flag.
    os.environ[READINESS.METADATA_GATE]="1"
    os.environ[GATE.AUTH_ONLY_GATE]="1"
    result=GATE.verify_auth_only_in_short_lived_process(
        db,ROOT/"runtime",spec.owner_user_id,spec.account_id,
        confirmed=True,
        metadata_reader=READINESS.MetadataOnlyReader(),
        password_reader=AUTH.MacKeychainReader(),
        auth_factory=AUTH.HostingerAuthOnlyFactory())
    return {"ok":bool(result.get("imap_authenticated") and
                       result.get("smtp_authenticated")),
            "imap_authenticated":bool(result.get("imap_authenticated")),
            "smtp_authenticated":bool(result.get("smtp_authenticated")),
            "outbound_enabled":False,"mail_sent":False}


if __name__=="__main__":
    try:
        if len(sys.argv)!=2:
            raise ValueError("Account selector is required")
        value=run(sys.argv[1])
    except Exception:
        value={"ok":False,"imap_authenticated":False,
               "smtp_authenticated":False,"reason":"auth_unavailable",
               "outbound_enabled":False}
    print(json.dumps(value,sort_keys=True))
    raise SystemExit(0 if value["ok"] else 2)
