"""Reversible customer-timeline archive for *proven* invalid Agent task loops.

Never delete tasks or change_log. Only historical auto-materialized company
research tasks that were wrongly marked done because a prior reply existed
may be archived. Active tasks and any externally linked actions are excluded.
"""
from __future__ import annotations

import json

from db import now_str

ARCHIVE_REASON = (
    "V3商机背调被历史邮件回复错误关闭的重复循环；"
    "从客户时间线归档，原始任务和审计数据保留"
)


def eligible(conn, *, customer_id: str, opportunity_id: str) -> list[dict]:
    """Closed, specific, auditable false-completion loop tasks only."""
    return [dict(row) for row in conn.execute(
        """SELECT t.id,t.customer_id,t.opportunity_id,t.action,t.status,
                  t.task_type,t.created_at,t.done_at
           FROM tasks t
           WHERE t.customer_id=? AND t.opportunity_id=?
             AND t.task_type='opportunity_research_company'
             AND t.status='done' AND t.processing_state='done'
             AND t.is_send=0 AND t.action='补齐公司与应用背调'
             AND t.event_id IS NULL AND t.source_event_id IS NULL
             AND t.sent_event_id IS NULL AND t.source_task_id IS NULL
             AND t.note LIKE '%materializer_version=opportunity-task-materializer-v1%'
             AND t.note LIKE '%materialized_action=research_company%'
             AND EXISTS (
               SELECT 1 FROM change_log log
                WHERE log.entity='tasks' AND log.entity_id=t.id
                  AND log.field='status' AND log.actor='task_worker'
                  AND log.reason LIKE 'General Task Worker：客户已真实回复%'
             )
             AND NOT EXISTS(SELECT 1 FROM email_outbox e WHERE e.task_id=t.id)
             AND NOT EXISTS(SELECT 1 FROM whatsapp_outbox w WHERE w.task_id=t.id)
             AND NOT EXISTS(SELECT 1 FROM task_gates g WHERE g.task_id=t.id)
             AND NOT EXISTS(SELECT 1 FROM p1_verifications p WHERE p.task_id=t.id)
             AND NOT EXISTS(SELECT 1 FROM tasks child WHERE child.source_task_id=t.id)
             AND NOT EXISTS(
                SELECT 1 FROM task_timeline_archive a WHERE a.task_id=t.id
             )
           ORDER BY t.created_at,t.id""",
        (customer_id,opportunity_id),
    )]


def archive(conn, *, customer_id: str, opportunity_id: str,
            actor: str = "operator", dry_run: bool = True) -> dict:
    """Archive only proven invalid loops; caller owns transaction/commit.

    Archive records are individual, reversible references; original tasks
    and immutable audit rows remain untouched.
    """
    opportunity=conn.execute(
        "SELECT customer_id FROM sales_opportunities WHERE id=?",
        (opportunity_id,),
    ).fetchone()
    if opportunity is None or opportunity["customer_id"]!=customer_id:
        raise ValueError("商机与客户关联不一致，禁止归档")
    candidates=eligible(conn,customer_id=customer_id,opportunity_id=opportunity_id)
    before=conn.execute(
        "SELECT COUNT(*) FROM task_timeline_archive WHERE customer_id=? AND opportunity_id=?",
        (customer_id,opportunity_id),
    ).fetchone()[0]
    if dry_run or not candidates:
        return {
            "ok":True,"dry_run":dry_run,"eligible":len(candidates),
            "archived_new":0,"archived_total":before,
            "candidate_ids":[x["id"] for x in candidates],
            "deleted_tasks":0,"sent":False,
        }
    at=now_str()
    for task in candidates:
        evidence={
            "rule":"misclosed_opportunity_research_company_reply_loop_v1",
            "original_action":task["action"],
            "original_status":task["status"],
            "created_at":task["created_at"],
            "done_at":task["done_at"],
            "audit_retained":True,
        }
        conn.execute(
            """INSERT INTO task_timeline_archive(
                 task_id,customer_id,opportunity_id,reason,evidence_json,
                 archived_at,archived_by)
               VALUES(?,?,?,?,?,?,?)""",
            (
                task["id"],customer_id,opportunity_id,ARCHIVE_REASON,
                json.dumps(evidence,ensure_ascii=False),at,actor,
            ),
        )
    return {
        "ok":True,"dry_run":False,"eligible":len(candidates),
        "archived_new":len(candidates),
        "archived_total":before+len(candidates),
        "candidate_ids":[x["id"] for x in candidates],
        "deleted_tasks":0,"sent":False,
    }
