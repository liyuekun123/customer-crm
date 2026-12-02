"""M6-08 review and explicitly cancel original mailbox jobs after employee suspension.

Only admin can inspect/cancel.  Originals are immutable and account-bound:
never choose Alex or any replacement mailbox, never reschedule, never create
a new draft. Cancellation requires twice-proven original remote job identity
(before/after cancel) and retains the original job id for audit. Uncertainty
does NOT change delivery state.
"""
from __future__ import annotations

import sqlite3

import multi_sales_email_dispatch as EMAIL
from db import now_str


class SuspendedJobError(ValueError):
    pass


def capture(conn: sqlite3.Connection, user_id: str) -> dict:
    """Called in same transaction as suspended employee state change."""
    rows=[dict(r) for r in conn.execute(
        """SELECT e.id,e.mailbox_account_id,e.email_mcp_msgid,e.status
           FROM email_outbox e
           WHERE e.sales_owner_user_id=?
             AND e.status IN ('scheduled','sending','delivery_unconfirmed')""",
        (user_id,),
    ).fetchall()]
    from database_access import sql_for
    for d in rows:
        conn.execute(
            sql_for(
                conn,
                sqlite="""INSERT OR IGNORE INTO email_suspended_outbox_reviews(
                     email_id,owner_user_id,mailbox_account_id,
                     original_job_id,original_status)
                   VALUES(?,?,?,?,?)""",
                pg="""INSERT INTO email_suspended_outbox_reviews(
                     email_id,owner_user_id,mailbox_account_id,
                     original_job_id,original_status)
                   VALUES(%s,%s,%s,%s,%s)
                   ON CONFLICT (email_id) DO NOTHING""",
            ),
            (d["id"],user_id,d["mailbox_account_id"],
             d["email_mcp_msgid"],d["status"]),
        )
    return {"created_or_existing":len(rows),"scheduled":sum(
        x["status"]=="scheduled" for x in rows),
        "other_uncertain":sum(x["status"]!="scheduled" for x in rows)}


def listing(conn: sqlite3.Connection, *, actor_user_id: str,
            owner_user_id: str | None = None) -> list[dict]:
    from multi_sales_onboarding import _admin
    _admin(conn,actor_user_id)
    rows=conn.execute(
        """SELECT r.email_id,r.owner_user_id,r.mailbox_account_id,
                  r.original_job_id,r.original_status,r.review_state,
                  r.remote_status,r.last_checked_at,r.explanation,r.created_at,
                  e.status AS crm_status,e.email_mcp_msgid AS current_job_id,
                  c.address_normalized AS original_sender
           FROM email_suspended_outbox_reviews r
           JOIN email_outbox e ON e.id=r.email_id
           LEFT JOIN channel_accounts c ON c.id=r.mailbox_account_id
           WHERE (CAST(? AS TEXT) IS NULL OR r.owner_user_id=?)
           ORDER BY r.created_at DESC,r.email_id""",
        (owner_user_id,owner_user_id),
    ).fetchall()
    return [dict(x) for x in rows]


def _frozen(conn, actor_user_id: str, email_id: str):
    from multi_sales_onboarding import _admin
    _admin(conn,actor_user_id)
    row=conn.execute(
        """SELECT r.*,e.status AS crm_status,e.email_mcp_msgid AS job_now,
                  e.mailbox_account_id AS mailbox_now,e.sales_owner_user_id AS owner_now,
                  u.status AS user_status
           FROM email_suspended_outbox_reviews r
           JOIN email_outbox e ON e.id=r.email_id
           JOIN crm_users u ON u.id=r.owner_user_id
           WHERE r.email_id=?""",(email_id,),
    ).fetchone()
    if not row:
        raise SuspendedJobError("Frozen job review not found")
    d=dict(row)
    if (d["user_status"]!="suspended" or not d["original_job_id"]
            or not d["mailbox_account_id"]
            or d["owner_now"]!=d["owner_user_id"]
            or d["mailbox_now"]!=d["mailbox_account_id"]
            or d["job_now"]!=d["original_job_id"]):
        raise SuspendedJobError("Original suspended user, job or mailbox identity changed")
    return d


def _remote_job_match(remote: dict, *, email_id: str, job_id: str):
    if not remote or remote.get("external_id")!=email_id:
        raise SuspendedJobError("Original remote external_id cannot be verified")
    if str(remote.get("msgid") or "")!=job_id:
        raise SuspendedJobError("Original mailbox job id cannot be verified")
    return str(remote.get("status") or "").lower()


def inspect(conn: sqlite3.Connection, *,actor_user_id: str,email_id: str,
            fetch_job=None) -> dict:
    """Read ONLY original endpoint, then log observation; no status mutation."""
    frozen=_frozen(conn,actor_user_id,email_id)
    row=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
    fetch=fetch_job or EMAIL.job
    try:
        result=fetch(conn,dict(row),email_id)
        status=_remote_job_match(result,email_id=email_id,job_id=frozen["original_job_id"])
    except Exception as exc:
        # A failed check is NOT proof that a message never sent.
        raise SuspendedJobError("Original email job inspection inconclusive") from exc
    conn.execute(
        """UPDATE email_suspended_outbox_reviews
           SET remote_status=?,last_checked_at=?,explanation=NULL WHERE email_id=?""",
        (status,now_str(),email_id),
    )
    return {"email_id":email_id,"crm_status":frozen["crm_status"],
            "original_sender_account_id":frozen["mailbox_account_id"],
            "original_job_id":frozen["original_job_id"],
            "remote_status":status,"cancelled":status=="cancelled",
            "no_outbox_change":True}


def cancel_scheduled(conn: sqlite3.Connection, *,actor_user_id: str,
                     email_id: str, confirmation: str,
                     fetch_job=None,cancel_job=None) -> dict:
    """Only explicit admin action after remote scheduled proof.

    No second dispatch, no replacement draft or auto rescheduling. Remote
    result is re-queried after cancellation. We never treat an uncertain remote
    state as a local cancellation; status stays scheduled for human review.
    """
    frozen=_frozen(conn,actor_user_id,email_id)
    if frozen["original_status"]!="scheduled" or frozen["crm_status"]!="scheduled":
        raise SuspendedJobError("Uncertain or sending jobs require read-only review")
    if frozen["review_state"]!="needs_review":
        raise SuspendedJobError("Original cancellation review already resolved")
    if confirmation!="CANCEL "+email_id:
        raise SuspendedJobError("Explicit cancellation confirmation missing")
    row=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
    source=dict(row)
    fetch=fetch_job or EMAIL.job
    cancel=cancel_job or EMAIL.cancel
    try:
        before=fetch(conn,source,email_id)
        if _remote_job_match(before,email_id=email_id,job_id=frozen["original_job_id"])!="scheduled":
            raise SuspendedJobError("Remote job is not proven scheduled; do not cancel")
        result=cancel(conn,source,frozen["original_job_id"])
        if str(result.get("status") or "").lower()!="cancelled":
            raise SuspendedJobError("Original mailbox did not confirm cancellation")
        after=fetch(conn,source,email_id)
        if _remote_job_match(after,email_id=email_id,job_id=frozen["original_job_id"])!="cancelled":
            raise SuspendedJobError("Cancellation not verified on original mailbox")
    except Exception as exc:
        raise SuspendedJobError("Original mailbox cancellation remains unconfirmed; do not change CRM status") from exc
    changed=conn.execute(
        """UPDATE email_outbox SET status='cancelled',needs_attention=0,
             updated_at=?
           WHERE id=? AND status='scheduled' AND email_mcp_msgid=?
             AND mailbox_account_id=? AND sales_owner_user_id=?""",
        (now_str(),email_id,frozen["original_job_id"],
         frozen["mailbox_account_id"],frozen["owner_user_id"]),
    ).rowcount
    if changed!=1:
        # Remote may have cancelled, but local race requires explicit reconcile.
        raise SuspendedJobError("Remote cancelled but local identity/status changed; reconcile before further action")
    conn.execute(
        """UPDATE email_suspended_outbox_reviews
           SET review_state='remote_cancelled',remote_status='cancelled',
               last_checked_at=?,resolved_by_user_id=?,resolved_at=?,explanation=?
           WHERE email_id=? AND review_state='needs_review'""",
        (now_str(),actor_user_id,now_str(),
         "Confirmed cancelled on original employee mailbox; no replacement draft",
         email_id),
    )
    return {"ok":True,"email_id":email_id,"status":"cancelled",
            "original_job_id":frozen["original_job_id"],
            "original_mailbox_account_id":frozen["mailbox_account_id"],
            "new_draft_created":False}
