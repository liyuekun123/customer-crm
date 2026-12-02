"""Single authoritative owner for no-reply cadence across CRM engines.

Ownership is based on *real send provenance*, not the presence/order of generated
Tasks. Do not silently promote prospects to a faster cadence. A scheduled or
approved existing follow-up keeps its owner until that commitment resolves.
This module never sends, approves or schedules any messages.
"""
from __future__ import annotations

import json
from db import now_str
import services as SV

GENERIC_TYPES = ("no_reply_followup", "low_frequency_review")
LANJING_TYPE = "lanjing_development_followup"
TYPES = (*GENERIC_TYPES, LANJING_TYPE)
LANJING_SENT_WORKFLOW = "lanjing-development-activation-v1"
GENERIC_NOTE = "【系统节奏任务 customer-cadence-v2】"


def is_machine_cadence(task):
    kind = str(task.get("task_type") or "")
    note = str(task.get("note") or "")
    return (kind in GENERIC_TYPES and note.startswith(GENERIC_NOTE)) or (
        kind == LANJING_TYPE and "[first_touch=" in note and ";step=" in note
    )


def task_owner(task_type):
    if task_type == LANJING_TYPE:
        return "lanjing"
    if task_type in GENERIC_TYPES:
        return "generic"
    return None


def source_owner(conn, customer_id):
    """The launch cohort uses Lanjing D5/D12/D21; other history stays generic.

    A verified sent EmailOutbox with an activation workflow marker is required.
    No AI assessment, prose inference or customer type reclassification here.
    """
    rows = conn.execute(
        """SELECT id,ai_metadata_json FROM email_outbox
           WHERE customer_id=? AND status='sent' AND sent_at IS NOT NULL
           ORDER BY sent_at DESC,id DESC""", (customer_id,)
    ).fetchall()
    for row in rows:
        try:
            meta = json.loads(row["ai_metadata_json"] or "{}")
        except (ValueError, TypeError):
            continue
        if isinstance(meta, dict) and meta.get("workflow") == LANJING_SENT_WORKFLOW:
            return {"owner":"lanjing","reason":"real_lanjing_activation_send","source_outbox_id":row["id"]}
    return {"owner":"generic","reason":"existing_generic_customer_cadence","source_outbox_id":None}


def _protected_outbox(conn, customer_id):
    """Honor a human-approved/outbound commitment instead of overriding it."""
    return conn.execute(
        """SELECT e.id,e.task_id,e.status,t.task_type
           FROM email_outbox e JOIN tasks t ON t.id=e.task_id
           WHERE e.customer_id=? AND t.status='open'
             AND t.task_type IN ('no_reply_followup','low_frequency_review',
                                 'lanjing_development_followup')
             AND e.status IN ('approved','scheduled','sending','delivery_unconfirmed')
           ORDER BY CASE e.status WHEN 'sending' THEN 0 WHEN 'scheduled' THEN 1
                      WHEN 'delivery_unconfirmed' THEN 2 ELSE 3 END,
                    e.created_at,e.id LIMIT 1""",
        (customer_id,)
    ).fetchone()


def decision(conn, customer_id):
    cust = conn.execute(
        "SELECT id,status,excluded,merged_into FROM customers WHERE id=?",
        (customer_id,)
    ).fetchone()
    if not cust or cust["excluded"] or cust["merged_into"]:
        return {"owner":None,"reason":"customer_missing_or_excluded"}
    if str(cust["status"] or "") in ("暂停","不再开发","无效联系人"):
        return {"owner":None,"reason":"customer_suppressed"}
    # Any active commercial deal is event-driven; follow-up cadence must not
    # generate new no-reply messages over a live quote/sample opportunity.
    opp = conn.execute(
        """SELECT id FROM sales_opportunities WHERE customer_id=?
           AND stage NOT IN ('won','lost') LIMIT 1""",(customer_id,)
    ).fetchone()
    if opp:
        return {"owner":None,"reason":"active_commercial_opportunity","opportunity_id":opp["id"]}
    committed = _protected_outbox(conn, customer_id)
    if committed:
        return {"owner":task_owner(committed["task_type"]),
                "reason":"existing_human_approved_commitment",
                "protected_email_id":committed["id"]}
    # This is a *new* follow-up decision. A real recent reply supersedes
    # no-reply cadence; the normal reply-routing engine owns the next action.
    import customer_cadence_service as CCS
    history = CCS._outbound_history(conn, customer_id)
    if history and CCS._reliable_reply_after(conn, customer_id, history.get("last_at")):
        return {"owner":None,"reason":"customer_replied_after_last_send"}
    if conn.execute(
        """SELECT 1 FROM email_inbound WHERE customer_id=?
           AND match_status='applied' AND kind='reply' LIMIT 1""",
        (customer_id,)
    ).fetchone():
        return {"owner":None,"reason":"verified_inbound_reply"}
    import lanjing_bounce_cadence_reconcile as BOUNCE
    if BOUNCE.latest_sent_bounced(conn,customer_id):
        return {"owner":None,"reason":"latest_outbound_bounced"}
    return source_owner(conn, customer_id)


def can_generate(conn, customer_id, task_type):
    target = task_owner(task_type)
    if target is None:
        return True
    return decision(conn, customer_id).get("owner") == target


def reconcile(conn, *, dry_run=True, actor="cadence_policy_owner_v1"):
    """Close conflicting UNEXECUTED system Tasks; never mutate transport jobs.

    If one task is human-edited, approved, claimed or already dispatching,
    surface a protected exception rather than silently dropping the decision.
    Migration keeps full Tasks, change log and all sent/approved mail.
    """
    rows = conn.execute(
        """SELECT t.* FROM tasks t WHERE t.status='open'
             AND t.task_type IN ('no_reply_followup','low_frequency_review',
                                 'lanjing_development_followup')
             ORDER BY t.customer_id,t.id"""
    ).fetchall()
    grouped={}
    for raw in rows:
        t=dict(raw)
        if is_machine_cadence(t):
            grouped.setdefault(t["customer_id"],[]).append(t)
    result = {"checked_customers":len(grouped),"overlap_customers":0,
              "retired":[],"protected":[],"owner_counts":{},
              "dry_run":bool(dry_run)}
    for cid,tasks in grouped.items():
        d=decision(conn,cid)
        owner=d.get("owner")
        result["owner_counts"][str(owner)]=result["owner_counts"].get(str(owner),0)+1
        if len({task_owner(t["task_type"]) for t in tasks})>1:
            result["overlap_customers"]+=1
        for t in tasks:
            if task_owner(t["task_type"])==owner:
                continue
            tid=t["id"]
            mails=[dict(x) for x in conn.execute(
                "SELECT id,status,approval_status,approved_at,scheduled_at,sent_at,email_mcp_msgid,review_held_at FROM email_outbox WHERE task_id=?",
                (tid,)
            )]
            protected_reason=None
            if (t.get("claimed_by") or t.get("processing_state") in ("claimed","running","sending")
                    or str(t.get("worker_state") or "") in ("claimed","running")):
                protected_reason="worker_running"
            elif any(m["status"] not in ("cancelled","failed","draft","awaiting_approval") or
                    m["approved_at"] or m["scheduled_at"] or m["sent_at"] or
                    m["email_mcp_msgid"] for m in mails):
                protected_reason="approval_or_transport_commitment"
            elif any(m["status"] in ("draft","awaiting_approval") for m in mails):
                protected_reason="unapproved_draft_needs_manual_review"
            elif conn.execute(
                """SELECT 1 FROM change_log WHERE entity='tasks' AND entity_id=?
                   AND actor IN ('web','user') LIMIT 1""",(tid,)
            ).fetchone():
                protected_reason="manually_modified_task"
            if protected_reason:
                result["protected"].append({"customer_id":cid,"task_id":tid,
                                            "reason":protected_reason,
                                            "owner":owner})
                continue
            result["retired"].append({"customer_id":cid,"task_id":tid,
                                      "task_type":t["task_type"],"owner":owner,
                                      "reason":d["reason"]})
            if dry_run:
                continue
            state="cadence_owner_superseded" if owner else "cadence_replaced_by_reply_or_opportunity"
            cur=conn.execute(
                """UPDATE tasks SET status='cancelled',processing_state=?,
                   worker_state='cancelled',next_worker_at=NULL,updated_at=?,
                   note=COALESCE(note,'')||?
                   WHERE id=? AND status='open'""",
                (state,now_str(),
                 "\n【统一节奏归属】关闭重复的未执行系统任务；保留历史。权威归属："
                 +str(owner)+"；依据："+str(d["reason"]),tid)
            )
            if cur.rowcount != 1:
                raise RuntimeError("cadence_reconciliation_task_changed:"+tid)
            SV.log_change(
                conn,"tasks",tid,"status","open","cancelled",
                reason=f"同客户只保留一条生效无回复节奏，owner={owner}；{d['reason']}；"
                       "无已批准排程和外发修改",actor=actor)
    return result
