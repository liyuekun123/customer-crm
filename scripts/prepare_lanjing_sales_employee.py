#!/usr/bin/env python3
"""Explicit local admin terminal prep for *disabled* Lanjing staff identities.

Default action is read-only. A human with local Mac owner access must
confirm staging. Never accepts, echoes, writes or copies passwords. It
does not enable employee login, IMAP, SMTP, WA or CRM feature flags.

Usage: python scripts/prepare_lanjing_sales_employee.py check
       python scripts/prepare_lanjing_sales_employee.py stage \\
          --username salesb --name "Sales B" --email salesb@lanjingchemical.com
"""
from __future__ import annotations
import argparse
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path

HERE=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(HERE/"server"))
import multi_sales_onboarding as ONBOARD
import multi_sales_formal_readiness as FORMAL

DB=HERE/"server/data/lanjing_crm.db"


def _connect(read_only:bool) -> sqlite3.Connection:
    if not DB.is_file() or DB.is_symlink():
        raise RuntimeError("Lanjing production SQLite DB unavailable")
    meta=DB.stat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_uid!=os.getuid():
        raise RuntimeError("The CRM DB must belong to the current local Mac user")
    if read_only:
        c=sqlite3.connect(DB.as_uri()+"?mode=ro",uri=True,timeout=8)
    else:
        c=sqlite3.connect(str(DB),timeout=10)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def main(argv=None) -> int:
    parser=argparse.ArgumentParser(description="Lanjing CRM employee setup (never enables login or sending)")
    sub=parser.add_subparsers(dest="cmd",required=True)
    sub.add_parser("check",help="read-only employee connection readiness")
    sub.add_parser("readiness",help="strictly read-only formal vs pilot identity and menu check")
    stage=sub.add_parser("stage",help="stage disabled login + disabled mailbox with explicit confirmation")
    stage.add_argument("--username",required=True)
    stage.add_argument("--name",required=True)
    stage.add_argument("--email",required=True)
    args=parser.parse_args(argv)
    if args.cmd=="stage" and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("Staging requires a local interactive Mac terminal")
    if args.cmd=="readiness":
        result=FORMAL.check(DB,HERE/"server/data/lanjing_iris_readonly_pilot.db",
                            HERE/"web/index.html")
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0
    conn=_connect(args.cmd=="check")
    try:
        if args.cmd=="check":
            result=ONBOARD.preflight(conn,actor_user_id="usr_alex",
                credential_checker=ONBOARD.keychain_password_present)
            print("CRM employee preflight (READ-ONLY):",len(result["accounts"]),"staged/active employee mailboxes")
            for item in result["accounts"]:
                print(item["username"],item["mailbox"],item["status"],
                      "NOT READY" if item["blockers"] else "ready for later human acceptance",
                      ",".join(item["blockers"]))
            print("No employee activated. No mail read, sent, or account changed.")
        else:
            print("This will create a suspended employee and disabled email account ONLY.")
            print("No password, SMTP/IMAP secret, login authorization or sender activation will be added.")
            confirmation=input("Type STAGE "+args.username.strip().lower()+" to confirm: ")
            if confirmation!="STAGE "+args.username.strip().lower():
                print("Cancelled without change")
                return 1
            conn.execute("BEGIN IMMEDIATE")
            try:
                value=ONBOARD.stage(conn,actor_user_id="usr_alex",
                    username=args.username,display_name=args.name,email=args.email)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            print("STAGED:",value["username"],value["mailbox"],"status=suspended","email_enabled=false")
            print("Identity/email health and separate Mac Keychain credential still require employee authorization.")
        return 0
    finally:
        conn.close()


if __name__=="__main__":
    try:raise SystemExit(main())
    except (RuntimeError,ONBOARD.OnboardingError) as err:
        print("Employee prep failed:",str(err),file=sys.stderr)
        raise SystemExit(1)
