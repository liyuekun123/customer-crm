#!/usr/bin/env python3
"""M6-25 one-time owner-authorized formal Iris LOGIN-ONLY activation.

Never stages an account, changes an email/WA binding, enables SMTP/IMAP,
or starts a service. Makes an integrity-checked online SQLite backup first.
"""
from __future__ import annotations
import argparse
import json
import os
import sqlite3
import stat
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from contextlib import closing

ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/"server"))
import multi_sales_onboarding as ONBOARD
import multi_sales_formal_readiness as READINESS

EMAIL="iris@lanjingchemical.com"
CONFIRM="ACTIVATE CRM ONLY "+EMAIL
LOGIN_SERVICE="com.lanjing.crm.pilot.login"
DB=ROOT/"server/data/lanjing_crm.db"
PILOT=ROOT/"server/data/lanjing_iris_readonly_pilot.db"


def connect(*,readonly):
    if not DB.is_file() or DB.is_symlink():
        raise RuntimeError("Formal CRM database is missing or linked")
    info=DB.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid():
        raise RuntimeError("Formal database must belong to this Mac user")
    uri=DB.resolve().as_uri()+"?mode=ro" if readonly else str(DB)
    c=sqlite3.connect(uri,uri=readonly,timeout=20)
    c.row_factory=sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    if readonly:c.execute("PRAGMA query_only=ON")
    return c


def snapshot(conn,uid,aid):
    return {
        "mail":tuple(conn.execute(
            "SELECT enabled,verification_status,health_status,verified_at FROM channel_accounts WHERE id=?",
            (aid,)).fetchone()),
        "binding":tuple(conn.execute(
            "SELECT active,permission FROM user_channel_bindings WHERE user_id=? AND account_id=?",
            (uid,aid)).fetchone()),
        "transport":tuple(conn.execute(
            "SELECT status,transport_key,version FROM mailbox_transport_profiles WHERE mailbox_account_id=?",
            (aid,)).fetchone()),
        "customers":tuple(conn.execute(
            "SELECT owner_user_id,COUNT(*) FROM customers GROUP BY owner_user_id ORDER BY owner_user_id")),
        "outbox_count":conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],
    }


def main(argv=None):
    p=argparse.ArgumentParser()
    p.add_argument("--confirm",required=True,
                   help="Exact owner approval: ACTIVATE CRM ONLY iris@lanjingchemical.com")
    args=p.parse_args(argv)
    if args.confirm!=CONFIRM:
        raise RuntimeError("Explicit, exact administrator approval is required")
    if not ONBOARD.keychain_password_present(EMAIL,service=LOGIN_SERVICE):
        raise RuntimeError("Independent Iris login credential not present in Keychain")
    with closing(connect(readonly=True)) as conn:
        if conn.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise RuntimeError("Formal database quick_check failed")
        matches=conn.execute(
            """SELECT u.id,u.status,u.role,c.id AS aid FROM crm_users u
               JOIN user_channel_bindings b ON b.user_id=u.id
               JOIN channel_accounts c ON c.id=b.account_id
               WHERE u.username=? AND c.address_normalized=?
                 AND c.company_id='LANJING' AND c.channel='email'""",
            (EMAIL,EMAIL)).fetchall()
        if len(matches)!=1 or matches[0]["status"]!="suspended" or matches[0]["role"]!="sales":
            raise RuntimeError("Expected exactly one previously staged, suspended Iris identity")
        uid,aid=matches[0]["id"],matches[0]["aid"]
        baseline=snapshot(conn,uid,aid)
        if baseline["mail"][0]!=0 or baseline["mail"][1]!="unverified" or baseline["binding"][0]!=0:
            raise RuntimeError("Iris personal channel is not in expected disabled staging state")
        label=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d_%H%M%S")
        target_dir=ROOT/"backups"/("multi_sales_m6_25_crm_only_"+label)
        target_dir.mkdir(mode=0o700,parents=True,exist_ok=False)
        target=target_dir/"lanjing_before_iris_crm_only.db"
        oldmask=os.umask(0o077)
        try:
            with sqlite3.connect(target) as backup:
                conn.backup(backup)
                if backup.execute("PRAGMA integrity_check").fetchone()[0]!="ok":
                    raise RuntimeError("Backup integrity_check failed")
        finally:
            os.umask(oldmask)
    with closing(connect(readonly=False)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if snapshot(conn,uid,aid)!=baseline:
                raise RuntimeError("Identity or company baseline changed during backup; refusing activation")
            result=ONBOARD.activate_crm_only(conn,actor_user_id="usr_alex",
                user_id=uid,account_id=aid,confirmation=args.confirm,
                credential_checker=lambda username:ONBOARD.keychain_password_present(
                    username,service=LOGIN_SERVICE))
            if snapshot(conn,uid,aid)!=baseline:
                raise RuntimeError("CRM-only activation unexpectedly changed customer or channel state")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    report=READINESS.check(DB,PILOT,ROOT/"web/index.html")
    if (report["formal_iris_status"]!="active" or report["formal_mailbox_enabled"]
            or not report["original_feature_inventory_unchanged"]):
        raise RuntimeError("After-commit readiness invariant failed; inspect backup immediately")
    print(json.dumps({"ok":True,"status":"active","backup":str(target),
          "formal_iris_id":uid,"email_enabled":False,"whatsapp_enabled":False,
          "business_write_enabled":False,"customers":report["company_customers"],
          "owner_counts":report["owner_counts"],"email_outbox_count":report["email_outbox_count"],
          "original_menus":report["original_menus"],
          "original_tool_submodules":report["original_tool_submodules"]},
          ensure_ascii=False,indent=2))


if __name__=="__main__":
    try:main()
    except (RuntimeError,sqlite3.Error,ONBOARD.OnboardingError) as error:
        print("CRM-only activation blocked:",error,file=sys.stderr)
        raise SystemExit(1)
