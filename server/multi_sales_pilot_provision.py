"""M6-15: provision authorized Iris read-only pilot in an isolated SQLite file.

Nothing from production database is copied. This creates only harmless fake
customer rows to demonstrate owner isolation; it never sets login passwords,
SMTP/IMAP credentials, verification status, signatures, or outbound permissions.

Usage (from repo root, no real CRM process changes):
  .venv/bin/python server/multi_sales_pilot_provision.py

The script refuses production DB paths and never replaces an existing file.
"""
from __future__ import annotations
import json
import os
import sqlite3
import sys
from pathlib import Path

from multi_sales_pilot_app import _safe_path

ROOT=Path(__file__).resolve().parent.parent
DEFAULT_PATH=ROOT/"server"/"data"/"lanjing_iris_readonly_pilot.db"
IRIS_EMAIL="iris@lanjingchemical.com"
IRIS_USERNAME=IRIS_EMAIL
IRIS_DISPLAY="iris"
IRIS_USER_ID="usr_iris_pilot"
IRIS_MAIL_ID="mail_iris_pilot"
FAKE_OWNER_ID="usr_shadow_pilot"
FAKE_OWNER_USERNAME="owner.demo@lanjing.invalid"
# Never insert any real customer/company contact into a trial database.
FAKE_CUSTOMERS=(
    ("PILOT-IRIS-001","试用客户 A（虚构）","Demo","usr_iris_pilot"),
    ("PILOT-IRIS-002","试用客户 B（虚构）","Demo","usr_iris_pilot"),
    ("PILOT-OTHER-001","隔离测试客户（虚构）","Demo","usr_shadow_pilot"),
)


def provision(target:Path=DEFAULT_PATH,*,allow_existing:bool=False)->dict:
    target=Path(target).expanduser().resolve()
    allowed_parent=(ROOT/"server"/"data").resolve()
    # Never write files in unexpected directories or to a symlink/production DB.
    if target.parent!=allowed_parent or target.name!="lanjing_iris_readonly_pilot.db":
        raise ValueError("Provisioning allowed only for the fixed isolated pilot path")
    if target.exists():
        _safe_path(str(target))
        if not allow_existing:
            raise FileExistsError("Pilot DB already exists; refusing overwrite")
    oldmask=os.umask(0o077)
    try:
        conn=sqlite3.connect(target)
    finally:
        os.umask(oldmask)
    try:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='customers'").fetchone():
            if not allow_existing:
                raise RuntimeError("Existing DB not authorized")
        else:
            import db
            db.init_db(conn)
        alex=conn.execute("SELECT id FROM crm_users WHERE id='usr_alex'").fetchone()
        # Keep Alex bootstrap as staging admin, with zero real customer records.
        if not alex:
            raise RuntimeError("Missing expected fresh schema bootstrap")
        for uid,login,display in (
            (IRIS_USER_ID,IRIS_USERNAME,IRIS_DISPLAY),
            (FAKE_OWNER_ID,FAKE_OWNER_USERNAME,"demo"),
        ):
            row=conn.execute("SELECT id,username,display_name FROM crm_users WHERE id=?",(uid,)).fetchone()
            if row:
                if row["username"]!=login or row["display_name"]!=display:
                    raise RuntimeError("Pilot account drift; refusing silent identity overwrite")
            else:
                conn.execute(
                    """INSERT INTO crm_users(id,username,display_name,role,status,
                                              credential_ref,session_version)
                       VALUES(?,?,?,'sales','active',NULL,1)""",(uid,login,display))
        existing=conn.execute("SELECT id,address_normalized,enabled,verification_status"
                              " FROM channel_accounts WHERE id=?",(IRIS_MAIL_ID,)).fetchone()
        if existing:
            if (existing["address_normalized"]!=IRIS_EMAIL or existing["enabled"]
                    or existing["verification_status"]!="unverified"):
                raise RuntimeError("Unexpected pre-existing Iris pilot mailbox state")
        else:
            conn.execute(
                """INSERT INTO channel_accounts(id,company_id,channel,
                   address_normalized,display_name,verification_status,enabled)
                   VALUES(?,'LANJING','email',?,?,'unverified',0)""",
                (IRIS_MAIL_ID,IRIS_EMAIL,IRIS_DISPLAY))
        conn.execute(
            """INSERT OR IGNORE INTO user_channel_bindings(
                user_id,account_id,permission,is_default,active)
               VALUES(?,?,'owner',1,1)""",(IRIS_USER_ID,IRIS_MAIL_ID))
        for cid,name,country,owner in FAKE_CUSTOMERS:
            original=conn.execute("SELECT name,owner_user_id FROM customers WHERE id=?",(cid,)).fetchone()
            if original:
                if original["name"]!=name or original["owner_user_id"]!=owner:
                    raise RuntimeError("Demo customer drift")
                continue
            conn.execute(
                "INSERT INTO customers(id,name,country,owner_user_id) VALUES(?,?,?,?)",
                (cid,name,country,owner))
        # Completely reject accidental intake of production clients.
        if conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0]!=len(FAKE_CUSTOMERS):
            raise RuntimeError("Pilot customer source is no longer empty/fake-only")
        if conn.execute("SELECT COUNT(*) FROM crm_users").fetchone()[0]!=3:
            raise RuntimeError("Unexpected pilot users")
        if conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]:
            raise RuntimeError("Pilot must not contain any outbound mail")
        # M6-16 demo lists can be safely revalidated without resetting them.
        # Any unrecognized contact/task/quote/event must still fail closed.
        import multi_sales_pilot_demo_seed as DEMO
        DEMO.validate_existing_demo(conn)
        conn.commit()
        quick=conn.execute("PRAGMA quick_check").fetchone()[0]
        if quick!="ok":raise RuntimeError("Pilot SQLite integrity failed")
        return {
            "ok":True,"db":str(target),"login_email":IRIS_USERNAME,
            "display_name":IRIS_DISPLAY,"iris_customers":2,
            "other_demo_customers":1,"email_send_enabled":False,
            "email_mcp_configured":False,"login_password_configured":False,
            "real_customers_copied":0,"sqlite_integrity":quick,
        }
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def main():
    if len(sys.argv)>1:
        raise SystemExit("Usage: python server/multi_sales_pilot_provision.py")
    out=provision(allow_existing=DEFAULT_PATH.exists())
    print(json.dumps(out,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
