"""M6-50 opt-in empty-table release for the ONE Lanjing formal CRM.

This does not approve any message, dispatch, start workers, create customers,
or change existing rows. This is a deliberately separate engineering release,
not an app-startup migration. Fail closed unless the exact formal DB and Iris
outbound-disabled/empty-queue safety invariants can be demonstrated.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

import httpx

import multi_sales_attachment_receipt_m643 as ATTACH
import multi_sales_personal_handoff_m645 as HANDOFF
import multi_sales_personal_schema_m648 as SCHEMA

ROOT = Path(__file__).resolve().parent.parent
FORMAL = ROOT / "server/data/lanjing_crm.db"
IRIS_QUEUE = ROOT / "runtime/iris_email_outbox.db"
RELEASE_TOKEN = "M650_EMPTY_PERSONAL_MAIL_TABLES_ONLY"
NEW_TABLES = {
    "personal_email_attachment_receipts": ATTACH.SCHEMA,
    "personal_email_handoff_intents": HANDOFF.SCHEMA,
}


class SchemaReleaseBlocked(RuntimeError):
    pass


def _counts(conn):
    return {name:conn.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
            for name in ("customers", "email_outbox", "prospect_candidates", "quotes")}


def _tables(conn):
    """An existing table must be the EXACT expected DDL, not merely same names."""
    def canonical(sql):
        # SQLite itself strips CREATE TABLE IF NOT EXISTS in sqlite_master.
        cleaned=re.sub(r"\bIF\s+NOT\s+EXISTS\b", "",sql or "",flags=re.I)
        return "".join(cleaned.split()).casefold()
    for name, expected in NEW_TABLES.items():
        row = conn.execute("SELECT type,sql FROM sqlite_master WHERE name=?",(name,)).fetchone()
        if row is None:continue
        if row[0] != "table" or canonical(row[1]) != canonical(expected):
            raise SchemaReleaseBlocked("Unexpected personal mail table definition: " + name)
        if conn.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]:
            raise SchemaReleaseBlocked("Personal mail table already contains formal records")


def _formal_readonly_state(conn,queue_conn):
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise SchemaReleaseBlocked("CRM SQLite integrity is not clean")
    if queue_conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise SchemaReleaseBlocked("Iris queue SQLite integrity is not clean")
    mailbox = conn.execute("""SELECT id,enabled FROM channel_accounts
        WHERE company_id='LANJING' AND channel='email'
        AND address_normalized='iris@lanjingchemical.com'""").fetchall()
    if len(mailbox)!=1 or mailbox[0][1] != 0:
        raise SchemaReleaseBlocked("Iris account must remain outbound disabled")
    email_count=conn.execute("""SELECT COUNT(*) FROM email_outbox
        WHERE mailbox_account_id=? OR sales_owner_user_id IN
        (SELECT id FROM crm_users WHERE username='iris@lanjingchemical.com')""",
        (mailbox[0][0],)).fetchone()[0]
    if email_count:
        raise SchemaReleaseBlocked("Iris has formal email rows; requires independent migration")
    if queue_conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]:
        raise SchemaReleaseBlocked("Iris dedicated queue is not empty")
    _tables(conn)
    return {"iris_account_enabled":0,"iris_crm_email_count":0,
            "iris_4193_queue_count":0,"existing_business_counts":_counts(conn),
            "personal_schema":SCHEMA.inspect(conn)}


def readonly_preflight(db:Path|None=None,queue:Path|None=None):
    db=FORMAL if db is None else Path(db)
    queue=IRIS_QUEUE if queue is None else Path(queue)
    if Path(db).resolve()!=FORMAL.resolve() or Path(queue).resolve()!=IRIS_QUEUE.resolve():
        raise SchemaReleaseBlocked("Formal database and dedicated queue path mismatch")
    try:
        with sqlite3.connect(FORMAL.resolve().as_uri()+"?mode=ro",uri=True,
                             timeout=20) as conn,sqlite3.connect(IRIS_QUEUE.resolve().as_uri()+"?mode=ro",uri=True,timeout=10) as q:
            conn.execute("PRAGMA query_only=ON")
            q.execute("PRAGMA query_only=ON")
            return _formal_readonly_state(conn,q)
    except sqlite3.Error as exc:
        raise SchemaReleaseBlocked("Cannot complete the strictly read-only preflight") from exc


def _backup(src:sqlite3.Connection,dest:Path):
    with sqlite3.connect(dest) as target:
        src.backup(target)
        if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise SchemaReleaseBlocked("Pre-release SQLite backup is incomplete")
    os.chmod(dest,0o600)


def _bridge_closed():
    """Real dedicated 4193 must affirm the outbound brake, not just the DB."""
    try:
        with httpx.Client(trust_env=False,timeout=4) as http:
            response=http.get("http://127.0.0.1:4193/health")
            health=response.json()
        if (response.status_code!=200 or health.get("ok") is not True
            or health.get("company_id")!="LANJING"
            or health.get("mailbox_id")!="iris@lanjingchemical.com"
            or health.get("account_isolated") is not True
            or health.get("read_only") is not True
            or health.get("outbound_enabled") is not False):
            raise SchemaReleaseBlocked("Iris 4193 did not prove strictly read-only state")
    except (httpx.HTTPError,ValueError) as exc:
        raise SchemaReleaseBlocked("Iris 4193 health is inaccessible; release aborted") from exc


def release_empty_tables(*,token:str,backup_root:Path|None=None):
    """One-off operator invoked DDL with SQLite backup and pre/post checks.

    This call is never imported or invoked by the running CRM server. The
    command is opt-in only; no runtime variable can turn on personal dispatch.
    """
    if token!=RELEASE_TOKEN or os.environ.get("CRM_M650_EMPTY_DDL_RELEASE")!=RELEASE_TOKEN:
        raise SchemaReleaseBlocked("Explicit dedicated empty-schema release authorization required")
    before=readonly_preflight()
    _bridge_closed()
    root=Path(backup_root or ROOT/"backups")
    # A fixed destination outside the business database is mandatory.
    if root.resolve() != (ROOT/"backups").resolve():
        raise SchemaReleaseBlocked("Backup location must be the CRM backups directory")
    directory=root/("m650_empty_personal_mail_schema_"+datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    directory.mkdir(parents=True,mode=0o700,exist_ok=False)
    with sqlite3.connect(FORMAL.resolve().as_uri()+"?mode=ro",uri=True,timeout=30) as c:
        _backup(c,directory/"crm_before_empty_schema.db")
    with sqlite3.connect(IRIS_QUEUE.resolve().as_uri()+"?mode=ro",uri=True,timeout=30) as q:
        _backup(q,directory/"iris_queue_before_empty_schema.db")
    # Safety check again after backup, immediately before DDL. No customer or
    # email row updates are part of this migration.
    readonly_preflight()
    _bridge_closed()
    with sqlite3.connect(FORMAL,timeout=30,isolation_level=None) as conn:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("BEGIN IMMEDIATE")
        try:
            with sqlite3.connect(IRIS_QUEUE.resolve().as_uri()+"?mode=ro",uri=True,timeout=10) as q:
                q.execute("PRAGMA query_only=ON")
                snapshot=_formal_readonly_state(conn,q)
                if snapshot["existing_business_counts"] != before["existing_business_counts"]:
                    raise SchemaReleaseBlocked("Business counts changed during migration preflight")
                for ddl in NEW_TABLES.values():
                    conn.execute(ddl)
                _tables(conn)
                report=SCHEMA.inspect(conn)
                if not report["all_present_and_valid"]:
                    raise SchemaReleaseBlocked("Required schema failed final verification")
                if _counts(conn) != before["existing_business_counts"]:
                    raise SchemaReleaseBlocked("Business rows changed unexpectedly")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    after=readonly_preflight()
    if not after["personal_schema"]["all_present_and_valid"]:
        raise SchemaReleaseBlocked("Post-release read-only schema verification failed")
    output={"ok":True,"backup_dir":str(directory),"before":before,
            "after":after,"outbound_enabled":False,"emails_dispatched":0,
            "existing_business_rows_modified":0}
    (directory/"report.json").write_text(json.dumps(output,ensure_ascii=False,indent=2),encoding="utf-8")
    return output
