"""M6-48 exact 4193 cancellation receipt => one atomic local CRM rollback.

Only fictional SQLite writes are implemented. The formal 4180 endpoint is
NOT mounted; no real employee queue is populated or cancelled. The real
4193 cancellation route already exists, but must have an explicit durable
cancel_requested intent and independent signed receipt before this function.
"""
from __future__ import annotations

import sqlite3

import email_outbox_service as EOS
import multi_sales_mailbox as MAIL
import multi_sales_personal_lifecycle_m644 as BASE
from db import now_str


class CancelFinalizationError(BASE.PersonalLifecycleError):
    pass


def confirm_cancelled_in_synthetic_db(conn:sqlite3.Connection,uid:str,email_id:str,
                                       receipt:dict):
    """Revoke CRM approval only after exact signed remote receipt says cancelled.

    `receipt` is already obtained through M6-46's HMAC-signed, owner-scoped
    4193 job reader; this layer rechecks all immutable business evidence.
    """
    BASE._assert_isolated_fixture(conn)
    if conn.in_transaction:
        raise CancelFinalizationError('Unexpected transaction owner')
    conn.execute('BEGIN IMMEDIATE')
    try:
        out=conn.execute('SELECT * FROM email_outbox WHERE id=? AND sales_owner_user_id=?',
                         (email_id,uid)).fetchone()
        record=conn.execute('SELECT * FROM personal_email_handoff_intents WHERE email_id=?',
                            (email_id,)).fetchone()
        if not out or not record:
            raise CancelFinalizationError('Missing employee email or immutable cancellation intent')
        row,h=dict(out),dict(record)
        mailbox=MAIL.bound_mailbox(conn,uid,row['mailbox_account_id'],for_reconcile=True)
        if (mailbox['address_normalized']!='iris@lanjingchemical.com'
            or mailbox['endpoint']!='http://127.0.0.1:4193'
            or h['state']!='cancel_requested'
            or h['sales_owner_user_id']!=uid
            or h['mailbox_account_id']!=row['mailbox_account_id']
            or not h['remote_msgid']
            or not h['approved_content_hash']
            or h['approved_content_hash']!=row['approved_content_hash']
            or h['send_at_beijing']!=row['send_at_beijing']
            or row['approval_status']!='approved' or row['status']!='scheduled'
            or not EOS.approval_valid(row)):
            raise CancelFinalizationError('Original human approval and cancellation intent do not match')
        if (receipt.get('ok') is not True
            or receipt.get('external_id')!=email_id
            or receipt.get('request_hash')!=h['approved_content_hash']
            or receipt.get('send_at_beijing')!=h['send_at_beijing']
            or receipt.get('msgid')!=h['remote_msgid']
            or receipt.get('mode')!='scheduled'
            or receipt.get('status')!='cancelled'
            or receipt.get('sent_at') or receipt.get('smtp_message_id')):
            raise CancelFinalizationError('Remote 4193 did not prove exact cancellation')
        stamp=now_str()
        changed=conn.execute('''UPDATE email_outbox SET
            status='awaiting_approval',approval_status='revoked',
            approved_at=NULL,approved_by_user_id=NULL,approved_by=NULL,
            approved_content_hash=NULL,scheduled_at=NULL,
            transport_job_account_id=NULL,updated_at=?
            WHERE id=? AND sales_owner_user_id=? AND status='scheduled'
              AND approval_status='approved' AND approved_content_hash=?''',
            (stamp,email_id,uid,h['approved_content_hash'])).rowcount
        if changed!=1:
            raise CancelFinalizationError('Approval already changed; cancellation needs review')
        # Avoid rewriting the original attachment approval receipt: it is
        # immutable audit evidence. Re-approval requires a NEW outbox ID.
        changed=conn.execute('''UPDATE personal_email_handoff_intents
            SET state='cancelled',changed_at=?
            WHERE email_id=? AND state='cancel_requested'
              AND approved_content_hash=? AND remote_msgid=?''',
            (stamp,email_id,h['approved_content_hash'],h['remote_msgid'])).rowcount
        if changed!=1:
            raise CancelFinalizationError('Cancellation intent already changed')
        # Synthetic fixture may also contain M6-44's staging queue; ensure
        # it is not incorrectly left in pending state after the same commit.
        has_stage=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='personal_email_synthetic_queue'").fetchone()
        if has_stage:
            conn.execute("UPDATE personal_email_synthetic_queue SET status='cancelled',changed_at=? WHERE email_id=? AND status='scheduled'",
                         (stamp,email_id))
        conn.commit()
        return {'ok':True,'status':'cancelled','approval_revoked':True,
                'new_draft_id_required':True,'sent':False}
    except BaseException:
        conn.rollback()
        raise
