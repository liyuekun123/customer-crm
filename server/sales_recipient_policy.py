"""Owner rule: shared sales desks are not proactive development recipients.

An archived SENT message is not customer consent or a buyer reply. Only a
real, applied inbound message from the same address/customer/account can
authorize a reply exception. No wording analysis or provider calls.
"""
from __future__ import annotations
from email.utils import getaddresses
import sqlite3
import lanjing_contact_priority as PRIORITY

REASON="sales_referral_prohibited"
MESSAGE="销售/出口/营销及明确非采购用途（投资者关系、财务、招聘等）邮箱禁止主动开发或无回复跟进；请研究合适采购/技术联系人"

def sales_address(conn,customer_id,address,contact=None,*,repository=None):
    address=str(address or "").strip().casefold()
    if not address:return False
    if PRIORITY.classification({"email":address})in ("sales_department","unsuitable"):return True
    if contact and str(contact.get("email") or "").strip().casefold()==address:
        if PRIORITY.classification(contact)in ("sales_department","unsuitable"):return True
    if conn is not None and customer_id:
        try:
            from approval_evidence_repository import EvidenceRepository
            store=repository or EvidenceRepository(conn)
            return any(PRIORITY.classification(dict(r)) in ("sales_department","unsuitable")
                       for r in store.recipient_contacts(customer_id,address))
        except sqlite3.OperationalError:
            return False
    return False

def actual_reply(conn,row,address,*,repository=None):
    if not row.get("reply_to_inbound_id") or not str(row.get("in_reply_to") or "").strip().strip("<>"):return False
    try:
        from approval_evidence_repository import EvidenceRepository
        raw=(repository or EvidenceRepository(conn)).inbound_parent(row["reply_to_inbound_id"])
        if not raw:return False
        inbound=dict(raw)
        if not (inbound.get("kind")=="reply" and inbound.get("match_status")=="applied"
                and inbound.get("customer_id")==row.get("customer_id")
                and str(inbound.get("from_addr") or "").strip().casefold()==str(address or "").strip().casefold()
                and str(inbound.get("message_id") or "").strip().strip("<>").casefold()==str(row.get("in_reply_to") or "").strip().strip("<>").casefold()
                and (not row.get("contact_id") or row.get("contact_id")==inbound.get("contact_id"))
                and inbound.get("received_at_bj")
                and not inbound.get("ai_ignored_at")):return False
        # Current employee account must agree with physically received mail.
        if row.get("mailbox_account_id")!=inbound.get("mailbox_account_id"):return False
        return True
    except (sqlite3.Error,TypeError,ValueError):return False

def errors(conn,row,*,repository=None):
    addresses=[a.casefold() for _,a in getaddresses([str(row.get("to_addr") or ""),str(row.get("cc") or "")]) if a]
    return [MESSAGE+": "+a for a in dict.fromkeys(addresses)
            if sales_address(conn,row.get("customer_id"),a,repository=repository) and not actual_reply(conn,row,a,repository=repository)]

def log_pre_provider(conn,*,lane,customer_id=None,contact_id=None,task_id=None,email_id=None):
    import ai_mail_validation_log as LOG
    LOG.record(conn,lane=lane,stage="pre_provider",reasons=[REASON],
               customer_id=customer_id,contact_id=contact_id,task_id=task_id,email_id=email_id,calls=[])


def reconcile_proactive_pending(conn,*,only_id=None):
    """No send, no approval and no recipient switch. Keep archived parents.
    Existing first-touch sales hold/replacement ledger remains authoritative.
    """
    from db import now_str
    import services as SV
    import email_followup_service as FOLLOWUP
    rows=[dict(r) for r in conn.execute(
        "SELECT * FROM email_outbox WHERE status IN ('draft','awaiting_approval','approved','scheduled','sending')"
        +(" AND id=?" if only_id else ""), (only_id,) if only_id else ())]
    report={"scanned":len(rows),"blocked":[],"held":[],"research":[],"protected":[]}
    for row in rows:
        if not errors(conn,row):continue
        report["blocked"].append(row["id"])
        task_raw=conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",
                              (row.get("task_id"),row.get("customer_id"))).fetchone()
        task=dict(task_raw) if task_raw else {}
        # Existing first-touch path maintains its own replacement ledger.
        # It cannot cover a draft with a parent or a sales CC.
        if (task.get("task_type")=="first_touch" and row.get("status")=="awaiting_approval"
                and not row.get("in_reply_to") and not row.get("reply_to_inbound_id")
                and not row.get("cc") and sales_address(conn,row.get("customer_id"),row.get("to_addr"))
                and not only_id):
            continue
        if (row.get("status") not in ("draft","awaiting_approval") or row.get("approval_status")=="approved"
                or any(row.get(k) for k in ("approved_at","approved_content_hash","scheduled_at","sent_at","smtp_message_id","email_mcp_msgid","crm_event_id"))):
            report["protected"].append(row["id"]);continue
        # A persisted handoff has its own reconciliation owner.
        from multi_sales_original_draft_m632 import _has_personal_handoff
        if _has_personal_handoff(conn,row["id"]):
            report["protected"].append(row["id"]);continue
        if not row.get("review_held_at"):
            stamp=now_str()
            n=conn.execute("""UPDATE email_outbox SET review_held_at=?,updated_at=?
                WHERE id=? AND content_hash=? AND review_held_at IS NULL
                AND status IN ('draft','awaiting_approval') AND approval_status!='approved'
                AND approved_at IS NULL AND scheduled_at IS NULL AND sent_at IS NULL""",
                (stamp,stamp,row["id"],row.get("content_hash"))).rowcount
            if n!=1:report["protected"].append(row["id"]);continue
            SV.log_change(conn,"email_outbox",row["id"],"review_held_at",None,stamp,
                          actor="sales_recipient_policy",reason=MESSAGE+"；保持原线程，不批准或发送")
            report["held"].append(row["id"])
        if task.get("status")=="open" and task.get("task_type") in ("no_reply_followup","lanjing_development_followup"):
            if FOLLOWUP._research_first_task(conn,task,REASON,{}):
                report["research"].append(task["id"])
    return report
