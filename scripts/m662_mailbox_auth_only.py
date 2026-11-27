"""Manual-only 4193 per-account Hostinger authentication diagnostic.

This CLI DOES NOT run on daemon startup, does NOT send or download email and
does NOT modify the CRM, Iris queue, Alex 4192 or credential Keychain.
Requires an explicit local command to execute.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/"server"))
import multi_sales_mail_hub_auth_m662 as AUTH


def main(argv=None):
    parser=argparse.ArgumentParser(description="4193 AUTH-only diagnostic")
    parser.add_argument("--account-id",required=True)
    parser.add_argument("--owner-user-id",required=True)
    parser.add_argument("--confirm-auth-only",action="store_true")
    args=parser.parse_args(argv)
    if not args.confirm_auth_only:
        parser.error("Use --confirm-auth-only to perform a live AUTH-only probe")
    if sys.platform!="darwin":
        parser.error("Only supported on the CRM Mac")
    try:
        result=AUTH.diagnose(BASE/"server/data/lanjing_crm.db",
            args.owner_user_id,args.account_id,BASE/"runtime",confirmed=True)
    except (AUTH.AuthDiagnosticError,ValueError,OSError) as exc:
        # No secret, exception string, server greeting or SMTP response leak.
        result={"ok":False,"reason":"mailbox_auth_only_unavailable",
                "error_type":type(exc).__name__,"mail_sent":False,
                "crm_changed":False,"outbound_enabled":False}
    print(json.dumps(result,sort_keys=True,ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__=="__main__":raise SystemExit(main())
