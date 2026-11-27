"""M6-45: two-ledger personal-mail handoff *simulation*, never a live sender.

4180's CRM and 4193's independent durable queue cannot share one SQLite
transaction. This explicitly models the crash window using a persistent
single-use intent, immutable external_id/hash, and read-before-any-retry.

All transitions are restricted to ephemeral fixture SQLite by M6-44's
guard. The transport MUST be supplied by an isolated test. No route or
background worker calls this module in the formal 4180 application.
"""
from __future__ import annotations

import sqlite3

import email_outbox_service as EOS
import multi_sales_iris_dispatch_proof as PROOF
import multi_sales_personal_lifecycle_m644 as BASE
import multi_sales_attachment_receipt_m643 as RECEIPT
from db import now_str


class HandoffError(BASE.PersonalLifecycleError):
    pass


SCHEMA="""CREATE TABLE IF NOT EXISTS personal_email_handoff_intents(
 email_id TEXT PRIMARY KEY,
 sales_owner_user_id TEXT NOT NULL,
 mailbox_account_id TEXT NOT NULL,
 approved_content_hash TEXT NOT NULL,
 send_at_beijing TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN
     ('prepared','in_flight','accepted','needs_reconcile',
      'cancel_requested','cancelled','delivery_unknown')),
 remote_msgid TEXT,
 created_at TEXT NOT NULL,
 changed_at TEXT NOT NULL
)"""


def install_fixture(conn:sqlite3.Connection):
    BASE._assert_isolated_fixture(conn)
    conn.execute(SCHEMA)


def _single(conn,uid,email_id):
    row=BASE._mine(conn,uid,email_id)
    queued=conn.execute("SELECT * FROM personal_email_synthetic_queue WHERE email_id=?",
                        (email_id,)).fetchone()
    if (not queued or queued["mailbox_account_id"]!=row["mailbox_account_id"]
        or queued["sales_owner_user_id"]!=uid
        or queued["approved_content_hash"]!=row.get("approved_content_hash")
        or queued["send_at_beijing"]!=row.get("send_at_beijing")
        or not EOS.approval_valid(row) or row.get("approved_by_user_id")!=uid
        or row["status"]!="scheduled" or queued["status"]!="scheduled"):
        raise HandoffError("Original personal approval/queue is not current")
    if RECEIPT._attachments(row):RECEIPT.verify_at_dispatch(conn,row)
    return row


def prepare(conn:sqlite3.Connection,uid:str,email_id:str):
    """Commit local immutable delivery intent BEFORE any remote interaction."""
    BASE._assert_isolated_fixture(conn)
    if conn.in_transaction:raise HandoffError("Unexpected transaction owner")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row=_single(conn,uid,email_id)
        payload=EOS.mcp_payload(row,include_schedule_time=True,conn=conn)
        payload["expected_sender"]="iris@lanjingchemical.com"
        PROOF.verify(conn,payload,mode="schedule")
        existing=conn.execute("SELECT * FROM personal_email_handoff_intents WHERE email_id=?",
                              (email_id,)).fetchone()
        if existing:
            previous=dict(existing)
            if (previous["sales_owner_user_id"]!=uid
                or previous["mailbox_account_id"]!=row["mailbox_account_id"]
                or previous["approved_content_hash"]!=row["approved_content_hash"]
                or previous["send_at_beijing"]!=row["send_at_beijing"]):
                raise HandoffError("Previously recorded intent differs from current approved mail")
            conn.commit()
            return {"ok":True,"new":False,"state":previous["state"],
                    "outbound_call_made":False}
        now=now_str()
        conn.execute("""INSERT INTO personal_email_handoff_intents
            (email_id,sales_owner_user_id,mailbox_account_id,approved_content_hash,
            send_at_beijing,state,created_at,changed_at)
            VALUES(?,?,?,?,?,'prepared',?,?)""",
            (email_id,uid,row["mailbox_account_id"],row["approved_content_hash"],
             row["send_at_beijing"],now,now))
        conn.commit()
        return {"ok":True,"new":True,"state":"prepared","outbound_call_made":False}
    except BaseException:
        conn.rollback()
        raise


def _row(conn,email_id):
    intent=conn.execute("SELECT * FROM personal_email_handoff_intents WHERE email_id=?",
                        (email_id,)).fetchone()
    if not intent:raise HandoffError("Unrecorded personal handoff is forbidden")
    return dict(intent)


def _transition(conn,email_id,expect,after,*,remote_msgid=None):
    changed=conn.execute("""UPDATE personal_email_handoff_intents
      SET state=?,remote_msgid=COALESCE(?,remote_msgid),changed_at=?
      WHERE email_id=? AND state=?""",
       (after,remote_msgid,now_str(),email_id,expect)).rowcount
    if changed!=1:raise HandoffError("Concurrent handoff transition; no retry")


def _status(job,expected):
    if job.get("status")=="not_found" and not job.get("ok"):
        return "not_found"
    if not job.get("ok"):
        return "unavailable"
    if (job.get("external_id")!=expected["email_id"]
        or job.get("request_hash")!=expected["approved_content_hash"]
        or job.get("mode") not in ("scheduled","schedule")
        or job.get("send_at_beijing")!=expected["send_at_beijing"]):
        return "conflict"
    return str(job.get("status") or "unavailable")


def handoff_once(conn:sqlite3.Connection,uid:str,email_id:str,*,bridge):
    """At most one outbound request for a fixture external_id, ever.

    `bridge` is only an isolated mock implementing query/send schedule.
    After a timeout or process crash we *only* reconcile; never call schedule
    again even if the remote temporarily says not_found.
    """
    BASE._assert_isolated_fixture(conn)
    if conn.in_transaction:raise HandoffError("Unexpected transaction owner")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row=_single(conn,uid,email_id)
        intent=_row(conn,email_id)
        if (intent["sales_owner_user_id"]!=uid
            or intent["mailbox_account_id"]!=row["mailbox_account_id"]
            or intent["approved_content_hash"]!=row["approved_content_hash"]
            or intent["send_at_beijing"]!=row["send_at_beijing"]):
            raise HandoffError("Immutable intent no longer matches approved draft")
        if intent["state"]!="prepared":
            conn.commit()
            return {"ok":True,"state":intent["state"],"new_dispatch":False,
                    "requires_reconciliation":intent["state"] not in ("accepted","cancelled")}
        _transition(conn,email_id,"prepared","in_flight")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    # Durable in_flight state now PRECEDES the first network access.
    payload=EOS.mcp_payload(row,include_schedule_time=True,conn=conn)
    payload["expected_sender"]="iris@lanjingchemical.com"
    try:
        # A status lookup is intentionally performed before any enqueue.
        previous=bridge.job(email_id)
        prior_status=_status(previous,intent)
        if prior_status!="not_found":
            state=("accepted" if prior_status in ("scheduled","pending","queued")
                   else "needs_reconcile")
            with conn:
                _transition(conn,email_id,"in_flight",state,
                            remote_msgid=previous.get("msgid") if state=="accepted" else None)
            return {"ok":True,"state":state,"new_dispatch":False,
                    "requires_reconciliation":state!="accepted"}
        posted=bridge.schedule(payload)
        # The real 4193 initial POST response omits send_at_beijing; NEVER
        # treat that limited ACK as proof of the accepted durable payload.
        # Query the full stored job and verify date, hash, ID and sender.
        if (not posted.get("ok") or posted.get("external_id")!=email_id
                or posted.get("request_hash")!=intent["approved_content_hash"]
                or not posted.get("msgid")):
            with conn:_transition(conn,email_id,"in_flight","needs_reconcile")
            return {"ok":False,"state":"needs_reconcile","new_dispatch":True,
                    "requires_reconciliation":True}
        stored=bridge.job(email_id)
        status=_status(stored,intent)
        accepted=(status in ("scheduled","pending","queued")
                  and stored.get("msgid")==posted["msgid"])
        with conn:
            _transition(conn,email_id,"in_flight","accepted" if accepted else "needs_reconcile",
                        remote_msgid=stored.get("msgid") if accepted else None)
        return {"ok":accepted,"state":"accepted" if accepted else "needs_reconcile",
                "new_dispatch":True,"requires_reconciliation":not accepted}
    except Exception:
        with conn:
            _transition(conn,email_id,"in_flight","needs_reconcile")
        return {"ok":False,"state":"needs_reconcile","new_dispatch":False,
                "requires_reconciliation":True}


def reconcile(conn:sqlite3.Connection,uid:str,email_id:str,*,bridge):
    """Read remote state without EVER invoking schedule or send."""
    BASE._assert_isolated_fixture(conn)
    row=BASE._mine(conn,uid,email_id)
    intent=_row(conn,email_id)
    if (intent["sales_owner_user_id"]!=uid or
        intent["mailbox_account_id"]!=row["mailbox_account_id"]):
        raise HandoffError("Foreign mailbox cannot be reconciled")
    try:remote=bridge.job(email_id)
    except Exception:return {"ok":False,"state":"unknown","may_retry":False}
    state=_status(remote,intent)
    result={"ok":True,"remote_state":state,"may_retry":False,
            "send_requested":False}
    if state=="cancelled" and intent["state"]=="cancel_requested":
        # Remote confirmed cancellation: only now is it safe to revoke the
        # CRM approval. If the process dies before this, the next read-only
        # reconciliation will complete the durable local cleanup.
        BASE.cancel_in_synthetic_db(conn,uid,email_id)
        with conn:_transition(conn,email_id,"cancel_requested","cancelled")
        result["local_state"]="cancelled"
    elif state in ("scheduled","pending","queued") and intent["state"] in (
        "in_flight","needs_reconcile"):
        with conn:_transition(conn,email_id,intent["state"],"accepted",
                              remote_msgid=remote.get("msgid"))
        result["local_state"]="accepted"
    elif state in ("sent","sending","failed","delivery_unknown","conflict","unavailable"):
        result["requires_manual_reconciliation"]=True
    elif state=="not_found" and intent["state"] in ("in_flight","needs_reconcile"):
        result["requires_manual_reconciliation"]=True
    return result


def request_cancel(conn:sqlite3.Connection,uid:str,email_id:str,*,bridge):
    """Cancel only after exact remote job verification; never guess a msgid.

    Unknown response stays cancel_requested and is later reconciled by GET.
    A remote send/sending state must *not* be labelled cancelled in CRM.
    """
    BASE._assert_isolated_fixture(conn)
    row=_single(conn,uid,email_id)
    intent=_row(conn,email_id)
    if (intent["state"]!="accepted"
        or intent["mailbox_account_id"]!=row["mailbox_account_id"]
        or intent["sales_owner_user_id"]!=uid):
        raise HandoffError("Unaccepted or foreign personal job cannot cancel")
    try:remote=bridge.job(email_id)
    except Exception:
        return {"ok":False,"state":"unknown","automatic_retry_allowed":False}
    if _status(remote,intent) not in ("scheduled","pending","queued") or not remote.get("msgid"):
        raise HandoffError("Remote job not confirmed pending for this exact approved version")
    if intent["remote_msgid"] and intent["remote_msgid"]!=remote["msgid"]:
        raise HandoffError("Remote message ID changed; cancel blocked")
    with conn:_transition(conn,email_id,"accepted","cancel_requested",
                          remote_msgid=remote["msgid"])
    try:
        bridge.cancel(remote["msgid"])
    except Exception:
        return {"ok":False,"state":"cancel_requested","automatic_retry_allowed":False}
    return reconcile(conn,uid,email_id,bridge=bridge)
