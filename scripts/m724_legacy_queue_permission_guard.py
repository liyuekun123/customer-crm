#!/usr/bin/env python3
"""M724 legacy physical queue chmod guard; --check default, --apply explicit.

For known Lanjing queue files only. Service user must be the current file
owner; no jobs may be pending. No SMTP, IMAP, Keychain or CRM writes.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_mail_hub_permissions_m724 as GUARD


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--apply",action="store_true",
                        help="Owner-only chmod 0600 for BOTH proven queues")
    parser.add_argument("--account",choices=("alex","iris","all"),
                        default="all",
                        help="Audit/harden independently when the other queue has a live job")
    args=parser.parse_args()
    queues=GUARD.known_queues()
    if args.account!="all":
        address=args.account+"@lanjingchemical.com"
        queues={address:queues[address]}
    # Check ALL paths before changing either one. Never change a queue if
    # the other is pending, damaged or owned by another OS user.
    previews={account:GUARD.preflight(path,expected=path)
              for account,path in queues.items()}
    if args.apply:
        results={account:GUARD.harden(path,expected=path)
                 for account,path in queues.items()}
    else:
        results={account:{
            "records_preserved":x["record_count"],
            "queue_mode_private":not x["needs_mode_hardening"],
            "needs_mode_hardening":x["needs_mode_hardening"],
            "changed_files":0,
        } for account,x in previews.items()}
    # Do not expose physical queue paths or send/recipient metadata.
    return {"ok":True,"mode":"owner_chmod_only" if args.apply else "check",
            "smtp_attempts":0,"queue_content_changes":0,
            "accounts":results}


if __name__=="__main__":
    try:print(json.dumps(main(),ensure_ascii=False,sort_keys=True))
    except GUARD.QueuePermissionError as exc:
        print(json.dumps({"ok":False,"error":str(exc)},ensure_ascii=False))
        sys.exit(2)
