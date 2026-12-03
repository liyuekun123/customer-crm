"""Read-only operational health for revoked cadence email drafts.

No provider calls, no mutations, no emails. A future due task is not counted
as an outage; an overdue eligible follow-up without a successor is surfaced
for the CRM's existing maintenance/alert workflow. Only verified task/outbox
relationships count, never a UI assertion.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo
import sqlite3


def _dt(raw):
    try:
        return datetime.fromisoformat(str(raw or "")[:19])
    except (ValueError,TypeError):
        return None


def snapshot(conn:sqlite3.Connection,*,as_of:str | None=None,
             owner_user_id:str | None=None,limit:int=80)->dict:
    current=_dt(as_of) if as_of is not None else datetime.now(
        ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    if current is None:
        raise ValueError("Invalid as_of timestamp")
    rows=conn.execute(
        """SELECT e.id AS cancelled_email_id,e.task_id,e.customer_id,
                  e.send_at_beijing,t.id AS live_task_id,
                  t.status AS task_status,t.due_date,t.next_worker_at,
                  t.processing_state,c.owner_user_id
           FROM email_outbox e
           JOIN customers c ON c.id=e.customer_id
           LEFT JOIN tasks t ON t.id=e.task_id AND t.customer_id=e.customer_id
           WHERE e.status='cancelled' AND e.approval_status='revoked'
             AND e.task_id IS NOT NULL
             AND (t.task_type='no_reply_followup' OR t.id IS NULL)
             AND (CAST(? AS TEXT) IS NULL OR c.owner_user_id=?)
             AND NOT EXISTS (
                 SELECT 1 FROM email_outbox newer
                 WHERE newer.task_id=e.task_id
                   AND newer.status='cancelled' AND newer.approval_status='revoked'
                   AND (newer.created_at>e.created_at OR
                        (newer.created_at=e.created_at AND newer.id>e.id))
             )
           ORDER BY COALESCE(t.due_date,e.send_at_beijing),e.task_id
           LIMIT ?""",
        (owner_user_id,owner_user_id,max(1,min(limit,500))),
    ).fetchall()
    output=[]; counts={
        "future":0,"replacement_active":0,"overdue_without_replacement":0,
        "task_closed_or_paused":0,"task_missing":0,
    }
    for record in rows:
        d=dict(record)
        successors=conn.execute(
            """SELECT id,status,approval_status FROM email_outbox
               WHERE task_id=? AND id<>?
                 AND status IN ('draft','awaiting_approval','scheduled','sending',
                                'sent','delivery_unconfirmed')
               ORDER BY updated_at DESC,id DESC LIMIT 1""",
            (d["task_id"],d["cancelled_email_id"]),
        ).fetchone()
        if successors:
            label="replacement_active"
        elif not d["live_task_id"]:
            label="task_missing"
        elif d["task_status"]!="open":
            label="task_closed_or_paused"
        else:
            due=_dt(d["next_worker_at"] or d["due_date"])
            label="overdue_without_replacement" if due is None or due<=current else "future"
        counts[label]+=1
        output.append({
            "task_id":d["task_id"],"cancelled_email_id":d["cancelled_email_id"],
            "due_at":d["next_worker_at"] or d["due_date"],
            "task_status":d["task_status"],"assessment":label,
            "replacement_email_id":successors["id"] if successors else None,
        })
    return {
        "ok":True,"checked":len(rows),"as_of":current.strftime("%Y-%m-%d %H:%M:%S"),
        "counts":counts,"needs_attention":counts["overdue_without_replacement"]
                                     +counts["task_missing"],
        "items":output,
        "read_only":True,
        "note":"No draft generation or sends; future tasks are not overdue",
    }
