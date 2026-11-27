"""Retire obsolete pre-sales identity chores without deleting audit history.

Invoked only by Lanjing's existing background remediation worker. Ordinary
inbound RFQ, quote and feedback no longer require corporate-registry proof.
Does not modify customers, contacts, orders, communications or safety policy.
"""
from __future__ import annotations

import json

from db import now_str
import services as SV

VERSION = "lanjing-obsolete-presales-identity-cleanup-v1"
LEGACY_COUNTRY = "lanjing_existing_country_research"
LEGACY_ENTITY = "lanjing_existing_entity_check"
LEGACY_OPPORTUNITY = (
    "opportunity_commercial_identity_gate",
    "opportunity_research_dependency",
)
ARCHIVE_REASON = "旧版售前公司主体/目的地核实任务已停用；客户时间线不再显示，原始数据和审计保留"


def _obsolete(row: dict) -> bool:
    kind = str(row.get("task_type") or "")
    action = str(row.get("action") or "")
    note = str(row.get("note") or "")
    if kind == LEGACY_COUNTRY:
        return action == "核实存量客户所在国家及法律主体（官网/官方登记证据）"
    if kind == LEGACY_ENTITY:
        return action == "核实洛可历史合并主体与澜晶主档对应关系"
    if kind in LEGACY_OPPORTUNITY:
        return note.startswith("【V3 Opportunity Task v1】")
    # Archive closed, auto-generated research clutter from the old identity
    # loop, including the aborted and already-completed steps on the screenshot.
    return (
        kind == "opportunity_research_company"
        and row.get("status") in {"cancelled", "done"}
        and note.startswith("【V3 Opportunity Task v1】")
        and (
            action == "补齐公司与应用背调"
            or action.startswith("核实新询盘AI背调：企业主体与最终目的地")
        )
    )


def apply(conn, *, limit=350, actor="lanjing_policy_cleanup_worker") -> dict:
    """Bounded, idempotent background cleanup. Caller owns the transaction."""
    rows = [dict(r) for r in conn.execute(
        """SELECT t.* FROM tasks t
           WHERE t.is_send=0 AND t.task_type IN (
             'lanjing_existing_country_research',
             'lanjing_existing_entity_check',
             'opportunity_commercial_identity_gate',
             'opportunity_research_dependency',
             'opportunity_research_company')
             AND (t.task_type<>'opportunity_research_company'
                  OR t.action='补齐公司与应用背调'
                  OR t.action LIKE '核实新询盘AI背调：企业主体与最终目的地%')
             AND NOT EXISTS (SELECT 1 FROM task_timeline_archive a
                             WHERE a.task_id=t.id)
           ORDER BY CASE WHEN t.status='open' THEN 0 ELSE 1 END,
                    t.created_at,t.id LIMIT ?""",
        (max(0,min(int(limit),600)),)
    )]
    retired=0
    archived=0
    skipped=0
    stamp=now_str()
    for row in rows:
        if not _obsolete(row):
            skipped+=1
            continue
        task_id=row["id"]
        if (row.get("claimed_by")
            or row.get("event_id") or row.get("sent_event_id")
            or conn.execute(
                "SELECT 1 FROM email_outbox WHERE task_id=? UNION "
                "SELECT 1 FROM whatsapp_outbox WHERE task_id=? LIMIT 1",
                (task_id,task_id)
            ).fetchone()):
            skipped+=1
            continue
        if row["status"]=="open":
            # Do not silently cancel a genuinely owner-edited task.
            if conn.execute(
                """SELECT 1 FROM change_log
                   WHERE entity='tasks' AND entity_id=?
                     AND actor IN ('web','human','user')
                     AND changed_at>=? LIMIT 1""",
                (task_id,row.get("created_at") or ""),
            ).fetchone():
                skipped+=1
                continue
            changed=conn.execute(
                """UPDATE tasks SET status='cancelled',processing_state='idle',
                   worker_state='cancelled',done_at=?,updated_at=?,
                   next_worker_at=NULL WHERE id=? AND status='open'
                   AND claimed_by IS NULL AND is_send=0""",
                (stamp,stamp,task_id),
            )
            if changed.rowcount!=1:
                skipped+=1
                continue
            SV.log_change(conn,"tasks",task_id,"status","open","cancelled",
                actor=actor,reason=ARCHIVE_REASON)
            retired+=1
        evidence = {
            "version":VERSION,
            "original_status":row["status"],
            "original_task_type":row["task_type"],
            "original_action":row["action"],
            "created_at":row.get("created_at"),
            "audit_retained":True,
            "deleted":False,
        }
        conn.execute(
            """INSERT INTO task_timeline_archive
               (task_id,customer_id,opportunity_id,reason,
                evidence_json,archived_at,archived_by)
               VALUES(?,?,?,?,?,?,?)""",
            (task_id,row["customer_id"],row.get("opportunity_id") or "",
             ARCHIVE_REASON,json.dumps(evidence,ensure_ascii=False),
             stamp,actor),
        )
        archived+=1
    return {"ok":True,"version":VERSION,"changed":bool(retired or archived),
            "cancelled":retired,"archived":archived,"skipped":skipped,
            "deleted":0,"sent":False}
