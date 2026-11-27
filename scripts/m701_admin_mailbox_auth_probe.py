"""Single-shot AUTH-only credential probe, never fetch or send any email."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_admin_mailbox_m701 as ADMIN
import multi_sales_mail_hub_credential_m662 as CREDENTIAL


def run(account_id):
    db=ROOT/"server/data/lanjing_crm.db"
    root=ROOT/"runtime"
    before=ADMIN.staged_spec(db,root,account_id,allow_enrolled=True)
    secret=CREDENTIAL.KeychainReader().read(before)
    try:result=CREDENTIAL.AuthOnlyConnections().probe(before,secret)
    finally:del secret
    after=ADMIN.staged_spec(db,root,account_id,allow_enrolled=True)
    if before!=after:raise ValueError("mailbox identity changed during authentication")
    return {"ok":result["ok"],
            "imap_authenticated":result["imap_authenticated"],
            "smtp_authenticated":result["smtp_authenticated"],
            "outbound_enabled":False,"messages_fetched":0,
            "messages_sent":0}


if __name__=="__main__":
    try:
        if len(sys.argv)!=2:raise ValueError("wrong account")
        answer=run(sys.argv[1])
    except Exception:
        answer={"ok":False,"imap_authenticated":False,
                "smtp_authenticated":False,"outbound_enabled":False}
    print(json.dumps(answer,sort_keys=True))
    raise SystemExit(0 if answer["ok"] else 2)
