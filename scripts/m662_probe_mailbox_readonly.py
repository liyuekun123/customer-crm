"""One-shot mailbox credential auth (IMAP LIST + SMTP NOOP, never sends).

For an explicit operator-run Iris compatibility check, set
LANJING_MAILHUB_M662_REAL_PROBE_ALLOWED=1 and choose the exact account.
No auto-start, no launchd, no scheduled probes, no Keychain write, no 4192.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_live_probe_m662 as PROBE


def main()->int:
    parser=argparse.ArgumentParser()
    parser.add_argument("--owner",required=True)
    parser.add_argument("--account",required=True)
    parser.add_argument("--iris-existing-keychain",action="store_true")
    parser.add_argument("--allow-auth-probe",action="store_true")
    args=parser.parse_args()
    # Never allow CRM business release toggles or process-global SMTP user
    # to be used to elevate this introspection-only subprocess.
    for k in ("MAIL_PASS","MAIL_USER","QUEUE_DB",
              "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED",
              "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED"):
        if os.environ.get(k):
            print(json.dumps({"ok":False,"reason":"unsafe_process_environment",
                              "smtp_messages_sent":0}))
            return 2
    try:
        data=PROBE.one_shot_probe(
            ROOT/"server/data/lanjing_crm.db",args.owner,args.account,
            ROOT/"runtime",existing_iris=args.iris_existing_keychain,
            enable_real=args.allow_auth_probe)
        print(json.dumps(data,ensure_ascii=False,sort_keys=True))
        return 0
    except Exception:
        # Don't echo exceptions or Keychain outputs to terminal logs.
        print(json.dumps({"ok":False,"reason":"not_authorized_or_unavailable",
                          "auth_only":True,"smtp_messages_sent":0}))
        return 1


if __name__=="__main__":
    sys.exit(main())
