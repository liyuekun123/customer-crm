"""M6-75 one-account macOS Keychain *metadata* presence check.

Never reads a password: no -w/-g Keychain flags, no IMAP or SMTP.
This command only reports present/missing/unknown and never authorizes
outbound. The current formal owner, frozen queue and legacy mail services
are verified before checking the separately named Iris employee item.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_commission_m670 as COMMISSION
import multi_sales_mail_hub_readiness_m674 as READINESS
import multi_sales_mail_hub_auth_gate_m675 as GATE
from m674_iris_readonly_auth_readiness import audit as preflight


def run(*,check_metadata=False):
    health=preflight()
    if not check_metadata:
        return {**health,"metadata_check_performed":False,
                "auth_attempted":False}
    crm=ROOT/"server/data/lanjing_crm.db"
    owner,account=COMMISSION.exact_owner_account(crm,COMMISSION.IRIS)
    # This flag is scoped to this short-lived command and authorizes metadata
    # only, never actual password retrieval or a mail-provider connection.
    os.environ[READINESS.METADATA_GATE]="1"
    result=GATE.inspect_metadata_only(
        crm,ROOT/"runtime",owner,account,
        metadata_reader=READINESS.MetadataOnlyReader(),confirmed=True)
    return {**health,**result,
            "metadata_check_performed":True,
            "auth_attempted":False,
            "per_account_credential_auth_ready":False,
            "legacy_4192_untouched":True,
            "legacy_4193_outbound_disabled":True,
            "password_read":False,
            "smtp_messages_sent":0}


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    operations=parser.add_mutually_exclusive_group(required=True)
    operations.add_argument("--preflight",action="store_true")
    operations.add_argument("--check-metadata",action="store_true")
    args=parser.parse_args()
    try:
        result=run(check_metadata=args.check_metadata)
    except (READINESS.ReadinessError,GATE.AdmissionRefused,
            COMMISSION.CommissionAuditError,OSError,ValueError):
        result={"ok":False,"metadata_check_performed":False,
                "keychain_metadata":"unknown","password_read":False,
                "auth_attempted":False,"can_send":False}
    print(json.dumps(result,sort_keys=True,ensure_ascii=False))
    raise SystemExit(0 if result.get("ok") else 1)
