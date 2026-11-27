"""Offline durable per-account queue, backed by M6-63 CRM handoff evidence.

Separate synthetic SQLite queue per mailbox. Only a proven, signed CRM
handoff can create a job. No SMTP send, no fallback to another mailbox.
Receipts are MACed only after durable COMMIT; a lost reply is reconciled
through the signed status action, never by blindly re-enqueueing to send.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import multi_sales_mail_hub_handoff_m663 as HANDOFF
import multi_sales_mail_hub_protocol_m664 as PROTOCOL
import multi_sales_mail_hub_runtime_m659 as RUNTIME


class HandoffLedgerError(ValueError):
    pass


SCHEMA="""CREATE TABLE IF NOT EXISTS m664_offline_handoffs(
 slot TEXT NOT NULL,
 email_id TEXT NOT NULL,
 account_id TEXT NOT NULL,
 owner_user_id TEXT NOT NULL,
 sender TEXT NOT NULL,
 approved_hash TEXT NOT NULL,
 send_at_beijing TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('queued','cancelled','delivery_unknown')),
 revision INTEGER NOT NULL CHECK(revision>=1),
 PRIMARY KEY(slot,email_id)
)"""


def install_synthetic_queue(conn:sqlite3.Connection,spec:RUNTIME.RuntimeSpec):
    if not spec.sender.endswith("@example.test"):
        raise HandoffLedgerError("Only fictional queues can be installed")
    conn.execute(SCHEMA)
    if conn.execute("SELECT count(*) FROM m664_offline_handoffs WHERE slot<>?",
                    (spec.slot,)).fetchone()[0]:
        raise HandoffLedgerError("Different mailbox job found in this queue")


def _source(conn,spec,data,*,cancel=False):
    try:
        with sqlite3.connect(
              Path(conn).resolve().as_uri()+"?mode=ro",
              uri=True,timeout=5) as crm:
            crm.row_factory=sqlite3.Row
            crm.execute("PRAGMA query_only=ON")
            row=crm.execute("""SELECT e.mailbox_account_id,e.sales_owner_user_id,
                  e.approved_content_hash,e.send_at_beijing,
                  h.mailbox_account_id AS h_account,
                  h.sales_owner_user_id AS h_owner,
                  h.approved_content_hash AS h_hash,
                  h.send_at_beijing AS h_when,h.state
                  FROM email_outbox e JOIN personal_email_handoff_intents h
                  ON h.email_id=e.id WHERE e.id=?""",
                  (data["email_id"],)).fetchone()
            if not row:
                raise HandoffLedgerError("Original handoff not found")
            r=dict(row)
            if (r["mailbox_account_id"]!=spec.account_id or
                r["sales_owner_user_id"]!=spec.owner_user_id or
                r["h_account"]!=spec.account_id or
                r["h_owner"]!=spec.owner_user_id or
                r["approved_content_hash"]!=data["approved_hash"] or
                r["h_hash"]!=data["approved_hash"] or
                r["send_at_beijing"]!=data["send_at_beijing"] or
                r["h_when"]!=data["send_at_beijing"] or
                (cancel and r["state"]!="cancel_requested")):
                raise HandoffLedgerError("CRM handoff differs from signed worker")
    except (OSError,sqlite3.Error) as exc:
        raise HandoffLedgerError("CRM handoff ledger unavailable") from exc


def _get(queue,spec,data):
    row=queue.execute("""SELECT * FROM m664_offline_handoffs
        WHERE slot=? AND email_id=?""",(spec.slot,data["email_id"])).fetchone()
    if row is None:
        return None
    # sqlite3.Row is not required: private queue uses explicit PRAGMA only.
    keys=("slot","email_id","account_id","owner_user_id","sender",
          "approved_hash","send_at_beijing","state","revision")
    r=dict(zip(keys,row))
    if (r["slot"]!=spec.slot or
        r["account_id"]!=spec.account_id or
        r["owner_user_id"]!=spec.owner_user_id or
        r["sender"]!=spec.sender or
        r["approved_hash"]!=data["approved_hash"] or
        r["send_at_beijing"]!=data["send_at_beijing"]):
        raise HandoffLedgerError("Existing immutable job conflicts with request")
    return r


def handle(queue:sqlite3.Connection,spec:RUNTIME.RuntimeSpec,
           crm_database:Path,signed:dict)->dict:
    """Commit before a signed no-send receipt. Caller is synthetic OS worker."""
    data=PROTOCOL.verify(spec,signed)
    operation=data["op"]
    if operation=="enqueue":
        try:
            HANDOFF.verify_readonly(
                crm_database,spec,data["email_id"],
                data["approved_hash"],data["send_at_beijing"])
        except HANDOFF.HandoffProofError as exc:
            raise HandoffLedgerError("Current human handoff not authorized") from exc
    else:
        _source(crm_database,spec,data,cancel=operation=="cancel")
    queue.execute("BEGIN IMMEDIATE")
    try:
        current=_get(queue,spec,data)
        if operation=="enqueue":
            if current is None:
                queue.execute("""INSERT INTO m664_offline_handoffs VALUES
                      (?,?,?,?,?,?,?,'queued',1)""",
                      (spec.slot,data["email_id"],spec.account_id,
                       spec.owner_user_id,spec.sender,
                       data["approved_hash"],data["send_at_beijing"]))
                state="queued";revision=1;replay=False
            else:
                state=current["state"];revision=current["revision"]
                replay=True
        elif current is None:
            raise HandoffLedgerError("No durable job to reconcile")
        elif operation=="cancel":
            if current["state"]=="queued":
                queue.execute("""UPDATE m664_offline_handoffs
                  SET state='cancelled',revision=revision+1
                  WHERE slot=? AND email_id=? AND state='queued'""",
                  (spec.slot,data["email_id"]))
                state="cancelled";revision=current["revision"]+1;replay=False
            elif current["state"]=="cancelled":
                state="cancelled";revision=current["revision"];replay=True
            else:
                raise HandoffLedgerError("Unknown delivery cannot be cancelled blindly")
        elif operation=="uncertain":
            # Simulates an unconfirmed physical-send window in test only.
            # Never report SMTP success or retry this job automatically.
            if current["state"]=="queued":
                queue.execute("""UPDATE m664_offline_handoffs
                  SET state='delivery_unknown',revision=revision+1
                  WHERE slot=? AND email_id=? AND state='queued'""",
                  (spec.slot,data["email_id"]))
                state="delivery_unknown";revision=current["revision"]+1
                replay=False
            elif current["state"]=="delivery_unknown":
                state="delivery_unknown";revision=current["revision"]
                replay=True
            else:
                raise HandoffLedgerError("Cancelled job cannot become unknown delivery")
        else:
            state=current["state"];revision=current["revision"];replay=True
        queue.commit()
    except BaseException:
        queue.rollback()
        raise
    # If CRM approval changes while a two-ledger write is in progress,
    # do not report the queue accepted as safe to send. Never retry blindly.
    if operation=="enqueue" and state=="queued":
        try:
            HANDOFF.verify_readonly(
                crm_database,spec,data["email_id"],
                data["approved_hash"],data["send_at_beijing"])
        except HANDOFF.HandoffProofError as exc:
            # Revocation can race the private queue COMMIT. Quarantine the
            # durable job before denying the acknowledgement. It will never
            # become eligible again through a replay of this old email ID.
            queue.execute("BEGIN IMMEDIATE")
            try:
                queue.execute("""UPDATE m664_offline_handoffs
                    SET state='cancelled',revision=revision+1
                    WHERE slot=? AND email_id=? AND state='queued'""",
                    (spec.slot,data["email_id"]))
                queue.commit()
            except BaseException:
                queue.rollback()
                raise
            raise HandoffLedgerError(
                "CRM approval changed after queue commit; quarantined") from exc
    return PROTOCOL.receipt(spec,data,state=state,revision=revision,replay=replay)
