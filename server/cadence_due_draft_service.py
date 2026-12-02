"""Retire machine-created email approval drafts built BEFORE cadence due time.

Task stays scheduled for its due date; original draft stays in audit as cancelled.
Never touches approved/scheduled/sending/sent, human edited or manually timed mail.
"""
from __future__ import annotations

from db import now_str
import services as SV

MARKER = "【系统节奏任务 customer-cadence-v2】"
CADENCE_TYPES = {"no_reply_followup", "lanjing_development_followup"}


def system_cadence(task):
    kind = str(task.get("task_type") or "")
    note = str(task.get("note") or "")
    return (kind == "no_reply_followup" and note.startswith(MARKER)) or (
        kind == "lanjing_development_followup" and
        "[first_touch=" in note and ";step=" in note
    )


def retract_premature(conn, *, as_of=None, dry_run=True, actor="cadence_due_only"):
    now = str(as_of or now_str())[:16]
    result = {"checked": 0, "retracted": [], "protected": [], "dry_run": bool(dry_run)}
    rows = conn.execute(
        """SELECT e.*,t.status task_status,t.kind task_kind,t.task_type,
                  t.note task_note,t.due_date,t.processing_state,
                  t.claimed_by,t.lease_until
           FROM email_outbox e JOIN tasks t ON t.id=e.task_id
           WHERE e.status IN ('draft','awaiting_approval')
             AND e.approval_status='awaiting_approval'
             AND t.status='open' AND t.due_date > ?
           ORDER BY e.id""",
        (now,),
    ).fetchall()
    for row in rows:
        mail = dict(row)
        result["checked"] += 1
        task = {"task_type":mail["task_type"], "note":mail["task_note"]}
        if not system_cadence(task):
            continue
        eid, tid = mail["id"], mail["task_id"]
        if (mail.get("approved_at") or mail.get("scheduled_at")
                or mail.get("sent_at") or mail.get("email_mcp_msgid")
                or mail.get("smtp_message_id")
                or mail.get("claimed_by")):
            result["protected"].append({"email_id":eid,"reason":"approval_dispatch_or_claim"})
            continue
        manual = conn.execute(
            """SELECT 1 FROM change_log WHERE entity='email_outbox'
               AND entity_id=? AND actor IN ('web','user')
               AND field NOT IN ('review_held_at') LIMIT 1""",
            (eid,),
        ).fetchone()
        if manual or mail.get("review_held_at"):
            result["protected"].append({"email_id":eid,"reason":"manual_edit_or_hold"})
            continue
        result["retracted"].append({"email_id":eid,"task_id":tid,"due_date":mail["due_date"]})
        if dry_run:
            continue
        stamp = now_str()
        cur = conn.execute(
            """UPDATE email_outbox SET status='cancelled',
                   approval_status='revoked',
                   needs_attention=0,
                   error='系统草稿提前生成，已撤回；到期日重新核验客户回复与商机后再生成',
                   updated_at=?
               WHERE id=? AND status IN ('draft','awaiting_approval')
                 AND approval_status='awaiting_approval'
                 AND approved_at IS NULL AND scheduled_at IS NULL
                 AND sent_at IS NULL AND email_mcp_msgid IS NULL
                 AND smtp_message_id IS NULL""",
            (stamp,eid),
        )
        if cur.rowcount != 1:
            raise RuntimeError("premature_draft_state_changed:" + eid)
        SV.log_change(
            conn,"email_outbox",eid,"status",mail["status"],"cancelled",
            reason=f"客户跟进仅到期生成：{mail['due_date']} 前保留任务但撤回未批准自动草稿",
            actor=actor,
        )
        generation = conn.execute(
            "SELECT id,status FROM email_followup_generation WHERE outbox_id=?",
            (eid,),
        ).fetchone()
        if generation:
            conn.execute(
                """UPDATE email_followup_generation SET
                   status='blocked',block_reason='deferred_until_cadence_due',
                   outbox_id=NULL,updated_at=? WHERE id=? AND outbox_id=?""",
                (stamp,generation["id"],eid),
            )
            SV.log_change(
                conn,"email_followup_generation",generation["id"],"status",
                generation["status"],"blocked",
                reason=f"{eid} 生成过早，待到期重验再生成；历史建议保留",
                actor=actor,
            )
        state_after = ("awaiting_sent_followup_review"
                       if mail["task_type"] == "lanjing_development_followup"
                       else "idle")
        conn.execute(
            """UPDATE tasks SET processing_state=?,worker_state='pending',
                   next_worker_at=CASE
                       WHEN COALESCE(next_worker_at,'')='' OR next_worker_at < due_date
                       THEN due_date ELSE next_worker_at END,
                   updated_at=?
               WHERE id=? AND status='open'""",
            (state_after,stamp,tid),
        )
    return result
