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


def recipient_replacement_active(conn, email_id,*,repository=None):
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if not store.available("crm_intake_trial_jobs"):return False
    return bool(store.replacement(email_id))


def manual_resume_allowed(conn: sqlite3.Connection, email_id: str,*,repository=None) -> bool:
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    if recipient_replacement_active(conn,email_id,repository=store):return False
    import sales_recipient_policy as PURPOSE
    mail=store.outbox(email_id)
    if mail and PURPOSE.errors(conn,dict(mail),repository=store):return False
    from qev_delivery_policy import invalid_addresses
    if store.available("crm_qev_verifications"):
        row=store.outbox(email_id)
        if row and invalid_addresses(conn,row,repository=store):return False
    latest=store.last_hold(email_id)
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
        from lanjing_generic_recipient_review import mailbox_kind
        mail=store.outbox(email_id)
        review=store.review(email_id)
        customer=store.customer_status(mail["customer_id"]) if mail else None
        existing=store.classified_contact(mail["customer_id"],str(mail["to_addr"] or "").strip().lower()) if mail else None
        is_generic_preference_hold = bool(
            mail and review and customer
            and mail["status"] in ("draft","awaiting_approval")
            and mail["approval_status"] != "approved"
            and not customer["excluded"] and not customer["merged_into"]
            and review["state"] == "research"
            and review["reason"] == "bounded_contact_research"
            and mailbox_kind(mail["to_addr"],contact=dict(existing) if existing else None) == "info"
        )
    if not (is_owner_hold or is_generic_preference_hold):
        return False
    if store.available("lanjing_generic_draft_reviews"):
        row=store.review(email_id)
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
