"""Restore autonomous preparation after a human rejects an initial draft.

Deletion invalidates review; it never overrides historic suppression or
authorizes recipient selection, approval, transport, or sending.
"""
from __future__ import annotations
import json
from db import now_str

REVIEW_WORKFLOWS={"lanjing-development-activation-v1",
                  "selected_legacy_first_touch_v1"}
QUEUE="lanjing_development_activate"


def restore_task(conn,task_id,source_id):
    row=conn.execute(
        "SELECT id,customer_id,status,task_type FROM tasks WHERE id=?",
        (task_id,)).fetchone()
    if not row or row["status"]!="open" or row["task_type"] not in (
        "first_touch",QUEUE):
        return False
    cid=row["customer_id"]
    if not conn.execute(
        "SELECT 1 FROM lanjing_history_links WHERE lanjing_customer_id=?",
        (cid,)).fetchone():
        return False
    if conn.execute(
        "SELECT 1 FROM customers WHERE id=? AND "
        "(excluded=1 OR COALESCE(merged_into,'')<>'')",(cid,)).fetchone():
        return False
    from lanjing_initial_outreach_service import (
        _has_touch,_has_customer_inbound,_active_draft,
    )
    if (_has_touch(conn,cid) or _has_customer_inbound(conn,cid)
            or _active_draft(conn,cid)):
        return False
    stamp=now_str()
    count=conn.execute(
        """UPDATE tasks SET task_type=?,processing_state='needs_contact_replacement',
           status='open',kind='action',is_send=0,requires_approval=1,
           due_date=?,next_worker_at=NULL,attempt_index=0,
           action='核验历史最佳采购联系人并由AI生成新编号首封待审稿',
           updated_at=?,note=COALESCE(note,'')||?
           WHERE id=? AND status='open' AND task_type IN ('first_touch',?)""",
        (QUEUE,stamp,stamp,
         "\n用户删除原首封审核稿 "+source_id+
         "，旧版批准失效；自动重新核验，不改变历史禁发及MX限制。",
         task_id,QUEUE)).rowcount
    return bool(count)


def restore_intake_trial(conn,row):
    """Reopen a rejected UNSENT Customer Intake first-touch for fresh AI.

    The rejected draft itself must remain as a CANCELLED audit row (never
    hard-deleted) so the next EML number cannot reuse the rejected ID.
    """
    cid=str(row.get("customer_id") or "")
    eid=str(row.get("id") or "")
    task_id=str(row.get("task_id") or "")
    trial=conn.execute(
        """SELECT stage,outbox_id FROM crm_intake_trial_jobs
           WHERE customer_id=?""",(cid,)).fetchone()
    if not trial or trial["outbox_id"]!=eid or trial["stage"]!="awaiting_approval":
        return {"requeued":False,"reason":"intake_trial_not_awaiting_this_draft"}
    customer=conn.execute(
        "SELECT id,excluded,status,merged_into FROM customers WHERE id=?",
        (cid,)).fetchone()
    if not customer or customer["excluded"] or customer["merged_into"] or customer["status"]!="待开发":
        return {"requeued":False,"reason":"customer_not_eligible"}
    task=conn.execute(
        "SELECT id,status,task_type,customer_id FROM tasks WHERE id=?",
        (task_id,)).fetchone()
    if not task or task["customer_id"]!=cid or task["status"]!="open" or task["task_type"]!="first_touch":
        return {"requeued":False,"reason":"original_review_task_changed"}
    if conn.execute(
        """SELECT 1 FROM email_outbox WHERE customer_id=? AND id<>?
           AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
           LIMIT 1""",(cid,eid)).fetchone():
        return {"requeued":False,"reason":"another_active_outbox_exists"}
    # The delete/soft-cancel service has already cancelled the source draft
    # in the SAME transaction; never reopen while old review is active.
    old=conn.execute("SELECT status,approval_status,sent_at FROM email_outbox WHERE id=?",
                     (eid,)).fetchone()
    if not old or old["status"]!="cancelled" or old["sent_at"]:
        return {"requeued":False,"reason":"deleted_draft_not_cancelled"}
    stamp=now_str()
    changed=conn.execute(
        """UPDATE crm_intake_trial_jobs
           SET stage='manual_first_touch_authorized',attempts=0,next_attempt_at=?,
               last_error='owner_deleted_first_touch_generate_fresh_ai',
               contact_id=NULL,outbox_id=NULL,updated_at=?
           WHERE customer_id=? AND stage='awaiting_approval' AND outbox_id=?""",
        (stamp,stamp,cid,eid)).rowcount
    if changed!=1:
        return {"requeued":False,"reason":"trial_state_changed"}
    conn.execute(
        """UPDATE tasks SET status='done',kind='waiting',
           processing_state='owner_deleted_review_requeued',
           done_at=?,updated_at=?,note=COALESCE(note,'')||?
           WHERE id=? AND customer_id=? AND status='open'""",
        (stamp,stamp,"\n用户删除未批准首封 "+eid+
         "；已撤销旧审核，新草稿须重新AI生成和本人审批。",task_id,cid))
    import services as AUDIT
    AUDIT.log_change(conn,"crm_intake_trial_jobs",cid,
        "owner_deleted_review_requeued",eid,"manual_first_touch_authorized",
        reason="本人删除未批准首封后恢复完整证据/联系人筛选和AI Provider生成；无审批/无发送",
        actor="owner_deleted_first_touch_recovery")
    return {"requeued":True,"workflow":"intake_first_touch",
            "customer_id":cid,"new_review_required":True,"sent":False}


def owner_requested_review_slot(conn,customer_id,task_id,source_id):
    """One narrow review-backlog exception after owner deletes an intake EML.

    Does NOT authorize SMTP, scheduling, approval, or unsupported recipients.
    The old revoked EML and task as well as the explicit requeue audit must
    match this customer. A second active draft defeats this exception.
    """
    if not source_id or not task_id:return False
    old=conn.execute(
        """SELECT e.customer_id,e.status,e.approval_status,e.sent_at,
                  e.approved_at,e.smtp_message_id,e.task_id AS prior_task
           FROM email_outbox e WHERE e.id=? AND e.customer_id=?""",
        (source_id,customer_id)).fetchone()
    if not old or (old["status"],old["approval_status"])!=("cancelled","revoked"):
        return False
    if old["sent_at"] or old["approved_at"] or old["smtp_message_id"]:
        return False
    if not conn.execute(
        """SELECT 1 FROM change_log
           WHERE entity='crm_intake_trial_jobs' AND entity_id=?
             AND field='owner_deleted_review_requeued'
             AND old_value=? AND actor='owner_deleted_first_touch_recovery'
           LIMIT 1""",(customer_id,source_id)).fetchone():
        return False
    trial=conn.execute(
        "SELECT stage,outbox_id FROM crm_intake_trial_jobs WHERE customer_id=?",
        (customer_id,)).fetchone()
    if (not trial or trial["stage"]!="manual_first_touch_authorized"
            or trial["outbox_id"]):
        return False
    old_task=conn.execute(
        "SELECT status,processing_state FROM tasks WHERE id=?",
        (old["prior_task"],)).fetchone()
    if (not old_task or (old_task["status"],old_task["processing_state"])!=
            ("done","owner_deleted_review_requeued")):
        return False
    fresh_task=conn.execute(
        "SELECT status,customer_id,task_type FROM tasks WHERE id=?",
        (task_id,)).fetchone()
    if (not fresh_task or fresh_task["customer_id"]!=customer_id
            or fresh_task["task_type"]!="first_touch" or fresh_task["status"]!="open"):
        return False
    if conn.execute(
        """SELECT 1 FROM email_outbox WHERE customer_id=? AND id<>?
           AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
           LIMIT 1""",(customer_id,source_id)).fetchone():
        return False
    if conn.execute(
        """SELECT 1 FROM change_log WHERE entity='email_outbox'
           AND field='owner_deleted_first_touch_review_cap_exception'
             AND old_value=? LIMIT 1""",(source_id,)).fetchone():
        return False
    return True


def on_deleted(conn,row):
    if row.get("status") not in ("draft","awaiting_approval"):
        return {"requeued":False,"reason":"not_unapproved"}
    if row.get("approval_status")=="approved":
        return {"requeued":False,"reason":"already_approved"}
    try:metadata=json.loads(row.get("ai_metadata_json") or "{}")
    except (TypeError,ValueError):metadata={}
    if isinstance(metadata,dict) and metadata.get("workflow")=="lanjing-intake-timeboxed-first-touch-v1":
        return restore_intake_trial(conn,row)
    if not isinstance(metadata,dict) or metadata.get("workflow") not in REVIEW_WORKFLOWS:
        return {"requeued":False,"reason":"not_retained_first_touch"}
    task=conn.execute("SELECT customer_id,task_type FROM tasks WHERE id=?",
                      (row.get("task_id"),)).fetchone()
    if not task or task["customer_id"]!=row.get("customer_id"):
        return {"requeued":False,"reason":"task_not_matched"}
    done=restore_task(conn,row["task_id"],row["id"])
    return {"requeued":done,"task_id":row["task_id"] if done else None,
            "state":"needs_contact_replacement" if done else "blocked_by_existing_state",
            "new_approval_required":True,"sent":False}
