"""Repair false email review states and confirmed older human draft deletions.

The source mail and original restrictions are authoritative. Repair never
sends, approves, schedules, or lifts contact suppressions.
"""
from __future__ import annotations
from datetime import datetime, timedelta
from db import now_str
import lanjing_deleted_first_touch_recovery as DELETED

VERSION="retained-lifecycle-reconciliation-v1"


def _active(conn,cid,tid):
    return conn.execute("""SELECT id,status FROM email_outbox
        WHERE customer_id=? AND task_id=? AND status IN
        ('draft','awaiting_approval','approved','scheduled','sending','sent','dispatching',
         'delivery_unconfirmed') LIMIT 1""",(cid,tid)).fetchone()


def _other_business(conn,cid,tid):
    return conn.execute("""SELECT id,status FROM email_outbox
        WHERE customer_id=? AND (task_id IS NULL OR task_id<>?)
        AND status IN ('draft','awaiting_approval','approved','scheduled','sent',
                       'dispatching','delivery_unconfirmed')
        ORDER BY created_at DESC LIMIT 1""",(cid,tid)).fetchone()


def restore_auto_cancelled_approved_task(conn, row):
    """Repair only the false lifecycle cancellation of this very approved EML.

    Must be called inside the authenticated, owner-scoped human schedule
    transaction, BEFORE all other unchanged dispatch guards. Any later
    failure rolls back the restoration. This never schedules or sends.
    """
    if not row.get("task_id") or row.get("status")!="approved" or (
        row.get("approval_status")!="approved" or not row.get("approved_at")
        or not row.get("approved_content_hash")
        or row.get("approved_content_hash")!=row.get("content_hash")
    ):
        return False
    task=conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",
                      (row["task_id"],row["customer_id"])).fetchone()
    if not task:
        return False
    task=dict(task)
    if (task["status"]!="cancelled"
        or task["processing_state"]!="superseded_by_existing_outbox"
        or task["task_type"]!="first_touch"
        or "旧假待审任务关闭" not in str(task.get("note") or "")
        or task.get("done_at") or task.get("sent_event_id")
        or task.get("claimed_by")):
        return False
    # No competing unsent draft/queue or other active EML bound to this task.
    other=conn.execute("""SELECT 1 FROM email_outbox WHERE customer_id=?
         AND id<>? AND status IN ('draft','awaiting_approval','approved',
          'scheduled','sending','dispatching','delivery_unconfirmed')
         LIMIT 1""",(row["customer_id"],row["id"])).fetchone()
    siblings=conn.execute("""SELECT COUNT(*) FROM email_outbox
         WHERE task_id=? AND customer_id=? AND status IN
         ('draft','awaiting_approval','approved','scheduled','sending',
          'dispatching','delivery_unconfirmed')""",
         (row["task_id"],row["customer_id"])).fetchone()[0]
    if other or siblings!=1:
        return False
    stamp=now_str()
    changed=conn.execute("""UPDATE tasks SET status='open',
        processing_state='approved_waiting_manual_dispatch',
        kind='waiting',is_send=0,updated_at=?,
        note=COALESCE(note,'')||?
        WHERE id=? AND customer_id=? AND status='cancelled'
          AND processing_state='superseded_by_existing_outbox'""",
        (stamp,"\nCRM修复：原待审邮件已获人工批准；旧对账误关闭该关联任务，"
         "现仅恢复待确认派发状态，未自动定时或发信。",
         row["task_id"],row["customer_id"])).rowcount
    if changed==1:
        from services import log_change
        log_change(conn,"tasks",row["task_id"],"status",
                   "cancelled","open",
                   reason="恢复已批准邮件关联任务：旧生命周期对账漏识别 approved",
                   actor="owner_schedule_recovery",
                   evidence={"email_id":row["id"],
                             "approved_content_hash":row["approved_content_hash"],
                             "no_queue_or_smtp":True})
    return changed==1


def reconcile(conn,*,apply=False,limit=45):
    stamp=now_str()
    cutoff=(datetime.fromisoformat(stamp)-timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
    outcomes=[]
    rows=conn.execute("""SELECT t.id,t.customer_id,t.action,t.updated_at,
                                t.processing_state,
                                c.status customer_stage,c.excluded,c.merged_into
        FROM tasks t JOIN customers c ON c.id=t.customer_id
        WHERE t.task_type='first_touch' AND t.status='open'
          AND t.processing_state IN
          ('awaiting_email_approval','approved_waiting_manual_dispatch')
          AND t.created_at<=?
        ORDER BY t.id LIMIT ?""",(cutoff,max(0,min(limit,250)))).fetchall()
    for r in rows:
        t=dict(r);tid=t["id"];cid=t["customer_id"]
        linked=_active(conn,cid,tid)
        if linked:
            state=linked["status"]
            if state in ("awaiting_approval","draft"):
                continue
            if state=="approved":
                decision="approved_waiting_manual_dispatch"
                replacement="approved_waiting_manual_dispatch"
                task_status="open"
            elif state=="scheduled":
                decision="already_scheduled_not_waiting_for_approval"
                replacement="awaiting_scheduled_send"
                task_status="open"
            elif state=="sent":
                decision="already_sent_not_waiting_for_approval"
                replacement="done"
                task_status="done"
            elif state=="delivery_unconfirmed":
                decision="existing_delivery_unconfirmed_no_retry"
                replacement="needs_human"
                task_status="open"
            else:
                decision="existing_dispatch_in_progress"
                replacement="awaiting_dispatch_confirmation"
                task_status="open"
            if state=="approved" and t["processing_state"]==replacement:
                continue
            outcomes.append({"task_id":tid,"customer_id":cid,
                             "decision":decision,"outbox_id":linked["id"]})
            if apply:
                conn.execute("""UPDATE tasks SET processing_state=?,
                    status=?,kind='waiting',is_send=0,updated_at=?,
                    note=COALESCE(note,'')||? WHERE id=?
                    AND status='open' AND processing_state IN
                    ('awaiting_email_approval','approved_waiting_manual_dispatch')""",
                    (replacement,task_status,stamp,
                     "\nCRM对账：邮件 "+linked["id"]+" 已进入 "+state+
                     "；不再显示为可审批邮件，不自动重建或发送。",tid))
            continue
        if _other_business(conn,cid,tid):
            decision="other_active_or_sent"
        elif t["excluded"] or t["merged_into"] or t["customer_stage"]=="暂停":
            decision="customer_suppressed"
        elif conn.execute("SELECT 1 FROM lanjing_history_links "
                          "WHERE lanjing_customer_id=?",(cid,)).fetchone():
            decision="requeue_contact_preflight"
        else:
            decision="unlinked_identity_review"
        outcomes.append({"task_id":tid,"customer_id":cid,"decision":decision})
        if not apply:continue
        if decision=="requeue_contact_preflight":
            if DELETED.restore_task(conn,tid,"orphaned_missing_approval"):
                continue
            decision="failed_safe_preflight"
        if decision=="other_active_or_sent":
            conn.execute("""UPDATE tasks SET status='cancelled',
                processing_state='superseded_by_existing_outbox',
                is_send=0,updated_at=?,note=COALESCE(note,'')||?
                WHERE id=? AND status='open'""",
                (stamp,"\n已有真实邮件/触达；旧假待审任务关闭。",tid))
        else:
            conn.execute("""UPDATE tasks SET processing_state='needs_human',
                kind='action',is_send=0,requires_approval=0,
                updated_at=?,note=COALESCE(note,'')||?
                WHERE id=? AND status='open'""",
                (stamp,"\n自动对账发现待审任务无实际邮件；原因："+decision+
                 "。保留禁联/暂停及原审批失效，禁止盲目编稿。",tid))

    # A previous reconciliation changed the machine state but left its
    # customer-visible "审核..." action and requires_approval=1 untouched.
    # Such rows are still shown as false approval work in Today/Workbench.
    stale=conn.execute("""SELECT t.id,t.customer_id,t.action,t.requires_approval,
               t.kind,t.is_send,t.processing_state,c.status customer_stage
          FROM tasks t JOIN customers c ON c.id=t.customer_id
         WHERE t.status='open' AND t.task_type='first_touch'
           AND t.processing_state='needs_human'
           AND t.action<>'核对历史明确转介的采购联系人和旧联系限制'
           AND (t.requires_approval=1 OR t.action LIKE '审核%邮件%'
                OR t.kind='waiting')
         ORDER BY t.id LIMIT ?""",(max(0,min(limit,250)),)).fetchall()
    for raw in stale:
        t=dict(raw)
        has_live=conn.execute("""SELECT 1 FROM email_outbox
            WHERE task_id=? AND status IN ('draft','awaiting_approval',
                                          'approved','scheduled','sending')
            LIMIT 1""",(t["id"],)).fetchone()
        if has_live:continue
        uncertain=conn.execute("""SELECT id FROM email_outbox
            WHERE task_id=? AND status='delivery_unconfirmed' LIMIT 1""",
            (t["id"],)).fetchone()
        label=("核实邮件投递结果，不得重复发送" if uncertain else
               "核实客户暂停或禁联状态，暂不编稿" if t["customer_stage"] in
               ("暂停","不再开发","无效联系人") else
               "核实联系人或历史限制后再决定是否编稿")
        outcomes.append({"task_id":t["id"],"customer_id":t["customer_id"],
                         "decision":"repair_stale_human_review_label",
                         "has_uncertain_delivery":bool(uncertain)})
        if apply:
            conn.execute("""UPDATE tasks SET action=?,requires_approval=0,
                 kind='action',is_send=0,updated_at=? WHERE id=?
                 AND status='open' AND processing_state='needs_human'""",
                 (label,stamp,t["id"]))

    old=conn.execute("""SELECT t.id,t.customer_id,t.updated_at,c.name
        FROM tasks t JOIN customers c ON c.id=t.customer_id
        JOIN lanjing_history_links h ON h.lanjing_customer_id=c.id
        WHERE t.task_type='first_touch' AND t.status='open'
          AND t.processing_state='needs_human'
          AND t.action='核对历史明确转介的采购联系人和旧联系限制'
          AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
        ORDER BY t.id LIMIT ?""",(max(0,min(limit,80)),)).fetchall()
    for r in old:
        t=dict(r)
        name=str(t["name"] or "").strip()
        if len(name)<6:continue
        deleted=conn.execute("""SELECT entity_id,changed_at FROM change_log
             WHERE entity='email_outbox' AND actor='web'
               AND field='deleted' AND changed_at>=?
               AND lower(old_value) LIKE ?
             ORDER BY changed_at DESC LIMIT 1""",
             (t["updated_at"],"%"+name.lower()+"%")).fetchone()
        if not deleted:continue
        if (_active(conn,t["customer_id"],t["id"])
                or _other_business(conn,t["customer_id"],t["id"])):continue
        outcomes.append({"task_id":t["id"],"customer_id":t["customer_id"],
                         "decision":"confirmed_prior_review_deletion"})
        if apply:DELETED.restore_task(conn,t["id"],deleted["entity_id"])
    if apply and outcomes:conn.commit()
    return {"ok":True,"version":VERSION,"inspected":len(rows)+len(old),
            "issues":len(outcomes),"items":outcomes,
            "applied":apply,"created_mail":False,"sent":False}
