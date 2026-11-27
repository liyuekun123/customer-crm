"""Authoritative manual-review resume eligibility for suspended draft emails.

A worker/security hold is not a request to manually re-approve the same old
recipient. Only an explicitly user-originated manual hold can be resumed via
the old human review endpoint; all other cases need a separately validated
replacement draft. Do not alter the persistent EML status or audit.
"""
from __future__ import annotations

import sqlite3


MANUAL_HOLD_PREFIXES = (
    "人工挂起待审核",
    "人工挂起待审",
    "本人挂起待审",
)


def recipient_replacement_active(conn, email_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='crm_intake_trial_jobs'").fetchone():return False
    return bool(conn.execute("SELECT 1 FROM crm_intake_trial_jobs WHERE outbox_id=? AND stage='named_priority_redraft'",(email_id,)).fetchone())


def manual_resume_allowed(conn: sqlite3.Connection, email_id: str) -> bool:
    if recipient_replacement_active(conn,email_id):return False
    from qev_delivery_policy import invalid_addresses,available
    if available(conn):
        row=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
        if row and invalid_addresses(conn,row):return False
    latest = conn.execute(
        """SELECT actor,reason FROM change_log
           WHERE entity='email_outbox' AND entity_id=?
             AND field='review_held_at'
             AND new_value IS NOT NULL AND trim(new_value)<>''
           ORDER BY id DESC LIMIT 1""",
        (email_id,),
    ).fetchone()
    if not latest:
        return False
    source = dict(latest)
    reason = str(source.get("reason") or "").strip()
    actor = str(source.get("actor") or "").strip()
    is_owner_hold = (
        (actor in ("web","usr_alex") or actor.startswith("usr_"))
        and reason.startswith(MANUAL_HOLD_PREFIXES)
    )
    # Ordinary info/enquiry cold drafts are paused for contact *preference*
    # research, not for bounced/forbidden recipients. The owner can explicitly
    # resume review while leaving approval and send gates independent.
    is_generic_preference_hold = False
    if actor == "lanjing_generic_review_worker" and reason.startswith(
        "低优先级通用邮箱稿进入限时联系人复查"
    ):
        from lanjing_generic_recipient_review import mailbox_kind_for_customer
        mail = conn.execute(
            """SELECT customer_id,to_addr,status,approval_status
               FROM email_outbox WHERE id=?""", (email_id,)
        ).fetchone()
        review = conn.execute(
            """SELECT state,reason FROM lanjing_generic_draft_reviews
               WHERE email_id=?""", (email_id,)
        ).fetchone()
        customer = (conn.execute(
            "SELECT excluded,merged_into FROM customers WHERE id=?",
            (mail["customer_id"],)
        ).fetchone() if mail else None)
        is_generic_preference_hold = bool(
            mail and review and customer
            and mail["status"] in ("draft","awaiting_approval")
            and mail["approval_status"] != "approved"
            and not customer["excluded"] and not customer["merged_into"]
            and review["state"] == "research"
            and review["reason"] == "bounded_contact_research"
            and mailbox_kind_for_customer(
                conn,mail["customer_id"],mail["to_addr"]) == "info"
        )
    if not (is_owner_hold or is_generic_preference_hold):
        return False
    has_reviews=bool(conn.execute("""SELECT 1 FROM sqlite_master
        WHERE type='table' AND name='lanjing_generic_draft_reviews'""").fetchone())
    if has_reviews:
        row=conn.execute(
            "SELECT state,reason FROM lanjing_generic_draft_reviews WHERE email_id=?",
            (email_id,),
        ).fetchone()
        if row and (row["reason"] == "sales_referral_prohibited"
                    or row["state"] == "waiting_qualified_contact"):
            return False
    return True


def record_manual_resume(conn: sqlite3.Connection, email_id: str,
                         previous_hold: str, stamp: str) -> None:
    """Persist the owner's deliberate generic override for both mail APIs.

    Only the exact matching in-progress preference-review ledger can change.
    The original email remains unapproved and unscheduled.
    """
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='lanjing_generic_draft_reviews'"
    ).fetchone():
        return
    conn.execute(
        """UPDATE lanjing_generic_draft_reviews
           SET state='released', reason='human_manual_resume',updated_at=?
           WHERE email_id=? AND held_at=? AND state='research'
             AND reason='bounded_contact_research'""",
        (stamp, email_id, previous_hold),
    )
