"""M6-44 transactional PERSONAL email approval and queue-state simulator.

IMPORTANT: This module is deliberately NOT mounted as a production route.
Iris 4193 is not commissioned. These state transitions are enabled ONLY in
temporary fictional SQLite tests, without any SMTP/Email MCP side effects.
The real preflight, immutable sender and personal attachment receipt are
reused to prove that later production integration can be atomic and scoped.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import email_outbox_service as EOS
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_original_approval_m634 as APPROVAL
import multi_sales_attachment_receipt_m643 as RECEIPT
import multi_sales_mailbox as MAIL
from db import now_str


class PersonalLifecycleError(RuntimeError):
    pass


SYNTHETIC_SCHEMA="""CREATE TABLE IF NOT EXISTS personal_email_synthetic_queue(
 email_id TEXT PRIMARY KEY,
 mailbox_account_id TEXT NOT NULL,
 sales_owner_user_id TEXT NOT NULL,
 approved_content_hash TEXT NOT NULL,
 send_at_beijing TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('scheduled','claimed','delivery_unknown','cancelled')),
 created_at TEXT NOT NULL,
 changed_at TEXT NOT NULL
)"""


def _assert_isolated_fixture(conn:sqlite3.Connection):
    """Always fail closed on a real CRM DB, even if test flags are forged."""
    if os.environ.get("CRM_TEST_MODE")!="1":
        raise PersonalLifecycleError("Personal lifecycle is not production commissioned")
    files=[str(r[2] or "") for r in conn.execute("PRAGMA database_list")]
    formal=(Path(__file__).resolve().parent/"data/lanjing_crm.db").resolve()
    if not files or any(not p or Path(p).resolve()==formal for p in files):
        raise PersonalLifecycleError("Personal lifecycle cannot touch formal CRM")
    # The synthetic fixture DB must be isolated; never attach the formal DB.
    if any("lanjing_crm.db" in Path(p).name for p in files):
        raise PersonalLifecycleError("Personal lifecycle fixture cannot be formal-like")


def install_synthetic_tables(conn:sqlite3.Connection):
    _assert_isolated_fixture(conn)
    RECEIPT.install_for_synthetic_test(conn)
    conn.execute(SYNTHETIC_SCHEMA)


def _mine(conn,uid,email_id):
    row,_=DRAFT._mine(conn,uid,email_id)
    if row["mailbox_account_id"] is None or row["sales_owner_user_id"]!=uid:
        raise PersonalLifecycleError("Personal mailbox owner mismatch")
    if MAIL.validate_outbox_account(conn,row)["address_normalized"]!="iris@lanjingchemical.com":
        raise PersonalLifecycleError("Only independently verified Iris mailbox is supported")
    return row


def _require_review(result:dict,expected_hash:str):
    if (not result.get("business_checks_passed") or
            result.get("content_hash")!=expected_hash or
            result.get("blocking_reasons")):
        raise PersonalLifecycleError("Original CRM approval gates have not passed")


def approve_in_synthetic_db(conn:sqlite3.Connection,uid:str,email_id:str,
                            expected_hash:str,*,human_confirmed:bool,
                            inspector:Callable|None=None):
    """Atomic outbox human approval + immutable attachment digest receipt.

    `inspector` is injectable only for isolated tests. The real service
    always defaults to APPROVAL.inspect and must pass every policy family.
    """
    _assert_isolated_fixture(conn)
    if not human_confirmed or len(expected_hash)!=64:
        raise PersonalLifecycleError("Explicit human confirmation and exact preview hash required")
    if conn.in_transaction:
        raise PersonalLifecycleError("Unexpected transaction ownership")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row=_mine(conn,uid,email_id)
        if (row["status"] not in ("draft","awaiting_approval") or
              row.get("approval_status")=="approved" or row.get("approved_content_hash")
              or row.get("review_held_at")):
            raise PersonalLifecycleError("Only current, unapproved personal drafts can be reviewed")
        digest=EOS.compute_content_hash(row)
        if row.get("content_hash")!=digest or expected_hash!=digest:
            raise PersonalLifecycleError("Draft changed since human preview")
        checked=(inspector or APPROVAL.inspect)(conn,uid,email_id,expected_hash)
        _require_review(checked,digest)
        now=now_str()
        changed=conn.execute("""UPDATE email_outbox SET
            status='approved',approval_status='approved',approved_at=?,
            approved_by_user_id=?,approved_by=?,approved_content_hash=?,
            updated_at=?
            WHERE id=? AND sales_owner_user_id=? AND mailbox_account_id=?
              AND status IN ('draft','awaiting_approval')
              AND (approval_status IS NULL OR approval_status!='approved')
              AND approved_content_hash IS NULL
              AND content_hash=? AND review_held_at IS NULL""",
           (now,uid,uid,digest,now,email_id,uid,row["mailbox_account_id"],digest)).rowcount
        if changed!=1:
            raise PersonalLifecycleError("Current personal approval state changed")
        approved=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone())
        frozen=None
        if RECEIPT._attachments(approved):
            frozen=RECEIPT.freeze_after_human_approval(conn,approved,uid)
            RECEIPT.verify_at_dispatch(conn,approved)
        conn.commit()
        return {"ok":True,"email_id":email_id,"content_hash":digest,
                "approved_by_user_id":uid,"attachment_receipt":frozen,
                "email_sent":False,"transport_called":False}
    except BaseException:
        conn.rollback()
        raise


def schedule_in_synthetic_db(conn:sqlite3.Connection,uid:str,email_id:str,
                             approved_hash:str,*,allow_schedule:Callable|None=None):
    """Idempotent local queue marker. NEVER reaches 4193 or the Alex worker."""
    _assert_isolated_fixture(conn)
    if conn.in_transaction:raise PersonalLifecycleError("Unexpected transaction ownership")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row=_mine(conn,uid,email_id)
        if (row.get("approval_status")!="approved" or not row.get("approved_at")
            or row.get("approved_by_user_id")!=uid or row.get("review_held_at")
            or row.get("approved_content_hash")!=approved_hash
            or row.get("content_hash")!=approved_hash
            or EOS.compute_content_hash(row)!=approved_hash):
            raise PersonalLifecycleError("Expired or missing personal approval")
        when=str(row.get("send_at_beijing") or "")
        try:planned=datetime.fromisoformat(when.replace("T"," "))
        except ValueError as exc:
            raise PersonalLifecycleError("Invalid approved sending time") from exc
        if not when or planned.tzinfo is not None or planned<=datetime.now()+timedelta(minutes=1):
            raise PersonalLifecycleError("Scheduled local time must be unambiguous and future")
        if allow_schedule is None:
            import email_local_hours_policy as HOURS
            errors=HOURS.plan_errors(conn,row,"schedule")
            if errors:raise PersonalLifecycleError("; ".join(errors))
        elif not allow_schedule(conn,row):
            raise PersonalLifecycleError("Customer-local work hours rejected")
        if RECEIPT._attachments(row):RECEIPT.verify_at_dispatch(conn,row)
        exists=conn.execute("SELECT * FROM personal_email_synthetic_queue WHERE email_id=?",
                            (email_id,)).fetchone()
        if exists:
            old=dict(exists)
            if (old["status"]!="scheduled" or old["mailbox_account_id"]!=row["mailbox_account_id"]
                or old["sales_owner_user_id"]!=uid or old["approved_content_hash"]!=approved_hash
                or old["send_at_beijing"]!=when):
                raise PersonalLifecycleError("Existing queue item differs or was revoked")
            conn.commit()
            return {"ok":True,"changed":False,"email_sent":False}
        now=now_str()
        changed=conn.execute("""UPDATE email_outbox SET status='scheduled',
             scheduled_at=?, updated_at=?,transport_job_account_id=?
             WHERE id=? AND status='approved' AND approval_status='approved'
               AND approved_content_hash=? AND sales_owner_user_id=?""",
             (now,now,row["mailbox_account_id"],email_id,approved_hash,uid)).rowcount
        if changed!=1:raise PersonalLifecycleError("Email approval or scheduling changed")
        conn.execute("""INSERT INTO personal_email_synthetic_queue
            (email_id,mailbox_account_id,sales_owner_user_id,approved_content_hash,
              send_at_beijing,status,created_at,changed_at)
            VALUES(?,?,?,?,?,'scheduled',?,?)""",
           (email_id,row["mailbox_account_id"],uid,approved_hash,when,now,now))
        conn.commit()
        return {"ok":True,"changed":True,"email_sent":False}
    except BaseException:
        conn.rollback()
        raise


def cancel_in_synthetic_db(conn:sqlite3.Connection,uid:str,email_id:str):
    """Revoke *both* local queue claim and durable human approval atomically."""
    _assert_isolated_fixture(conn)
    if conn.in_transaction:raise PersonalLifecycleError("Unexpected transaction ownership")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row=_mine(conn,uid,email_id)
        queued=conn.execute("SELECT * FROM personal_email_synthetic_queue WHERE email_id=?",
                            (email_id,)).fetchone()
        if not queued or queued["status"]!="scheduled" or row["status"]!="scheduled":
            raise PersonalLifecycleError("Missing or already claimed queue item; cannot silently cancel")
        now=now_str()
        conn.execute("UPDATE personal_email_synthetic_queue SET status='cancelled',changed_at=? WHERE email_id=?",
                     (now,email_id))
        changed=conn.execute("""UPDATE email_outbox SET status='awaiting_approval',
            approval_status='revoked',approved_content_hash=NULL,
            approved_by_user_id=NULL,approved_at=NULL,scheduled_at=NULL,updated_at=?
            WHERE id=? AND sales_owner_user_id=? AND status='scheduled'""",
            (now,email_id,uid)).rowcount
        if changed!=1:raise PersonalLifecycleError("Owner or scheduled state changed")
        conn.commit()
        return {"ok":True,"approval_revoked":True,"email_sent":False,
                "requires_new_review":True}
    except BaseException:
        conn.rollback()
        raise


def claim_due_in_synthetic_db(conn:sqlite3.Connection,uid:str,email_id:str,
                              *,current_beijing:str):
    """Simulate EXACTLY ONE worker claim; never initiates an SMTP request.

    A previously claimed or unknown-delivery job MUST NOT be retried merely
    because the scheduled time has passed. Recovery must independently
    reconcile the mailbox and durable Message-ID in a later stage.
    """
    _assert_isolated_fixture(conn)
    try:now=datetime.fromisoformat(current_beijing.replace("T"," "))
    except ValueError as exc:raise PersonalLifecycleError("Invalid claim timestamp") from exc
    if now.tzinfo is not None:raise PersonalLifecycleError("Claim time must be Beijing-local")
    if conn.in_transaction:raise PersonalLifecycleError("Unexpected transaction ownership")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row=_mine(conn,uid,email_id)
        queue=conn.execute("SELECT * FROM personal_email_synthetic_queue WHERE email_id=?",
                           (email_id,)).fetchone()
        if not queue or queue["status"]!="scheduled" or row.get("status")!="scheduled":
            raise PersonalLifecycleError("Only a uniquely queued, unclaimed email can be claimed")
        when=datetime.fromisoformat(queue["send_at_beijing"].replace("T"," "))
        if now<when:raise PersonalLifecycleError("Customer-local planned time not reached")
        if (queue["mailbox_account_id"]!=row.get("mailbox_account_id") or
            queue["sales_owner_user_id"]!=uid or
            queue["approved_content_hash"]!=row.get("approved_content_hash") or
            queue["send_at_beijing"]!=row.get("send_at_beijing") or
            not EOS.approval_valid(row) or row.get("approved_by_user_id")!=uid or
            row.get("transport_job_account_id")!=row.get("mailbox_account_id")):
            raise PersonalLifecycleError("Durable queue differs from human-approved version")
        if RECEIPT._attachments(row):RECEIPT.verify_at_dispatch(conn,row)
        changed=conn.execute("""UPDATE personal_email_synthetic_queue
           SET status='claimed',changed_at=?
           WHERE email_id=? AND status='scheduled' AND sales_owner_user_id=?
             AND approved_content_hash=?""",
           (now_str(),email_id,uid,row["approved_content_hash"])).rowcount
        if changed!=1:raise PersonalLifecycleError("Queue claim lost to another worker")
        updated=conn.execute("""UPDATE email_outbox SET status='sending',updated_at=?
             WHERE id=? AND status='scheduled' AND sales_owner_user_id=?
               AND approved_content_hash=?""",
             (now_str(),email_id,uid,row["approved_content_hash"])).rowcount
        if updated!=1:raise PersonalLifecycleError("Outbox ownership changed during claim")
        conn.commit()
        return {"ok":True,"email_id":email_id,"claimed":True,
                "mailbox_account_id":row["mailbox_account_id"],
                "approved_content_hash":row["approved_content_hash"],
                "smtp_attempted":False,"external_send":False}
    except BaseException:
        conn.rollback()
        raise


def record_delivery_unknown_in_synthetic_db(conn:sqlite3.Connection,uid:str,email_id:str):
    """No blind retry after ambiguous remote transport outcome."""
    _assert_isolated_fixture(conn)
    if conn.in_transaction:raise PersonalLifecycleError("Unexpected transaction ownership")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row=_mine(conn,uid,email_id)
        queue=conn.execute("SELECT * FROM personal_email_synthetic_queue WHERE email_id=?",
                           (email_id,)).fetchone()
        if not queue or queue["status"]!="claimed" or row["status"]!="sending":
            raise PersonalLifecycleError("Only a claimed personal mail can become unknown delivery")
        conn.execute("UPDATE personal_email_synthetic_queue SET status='delivery_unknown',changed_at=? WHERE email_id=?",
                     (now_str(),email_id))
        changed=conn.execute("""UPDATE email_outbox SET
            status='delivery_unconfirmed',needs_attention=1,updated_at=?
            WHERE id=? AND sales_owner_user_id=? AND status='sending'""",
            (now_str(),email_id,uid)).rowcount
        if changed!=1:raise PersonalLifecycleError("Email state changed during unknown delivery")
        conn.commit()
        return {"ok":True,"requires_human_reconciliation":True,
                "automatic_retry_allowed":False,"smtp_attempted":False}
    except BaseException:
        conn.rollback()
        raise
