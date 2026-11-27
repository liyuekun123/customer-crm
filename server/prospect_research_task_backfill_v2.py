"""Idempotent, research-only recovery for previously admitted prospects.

No contacts, customer identity, approvals, outbound records, or scheduling are
modified. Run preview first; caller must explicitly request apply on the
approved CRM database. This is independent of the autonomous model rollout.
"""
from __future__ import annotations

from db import IdGen, now_str
from importers import common as C

ACTION = ("背调：核实企业业务、产品类别和采购机会；补充官网证据，"
          "确定可验证的联系人及下一步开发策略（未经审批不得发送）")
V2_TASK_TYPE = 'prospect_business_research_v2'
LEGACY_FIRST_ID = 'TSK-1166'
LEGACY_LAST_ID = 'TSK-1189'


def migrate_legacy_backfill(conn, *, apply: bool = False) -> dict:
    """Exact 24-task transition, preserving completed contact discoveries."""
    rows = [dict(x) for x in conn.execute(
        """SELECT t.id,t.customer_id,t.status,t.task_type,c.source_primary
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.id BETWEEN ? AND ? AND t.action=?
             AND c.source_primary='Prospect Discovery' ORDER BY t.id""",
        (LEGACY_FIRST_ID, LEGACY_LAST_ID, ACTION),
    )]
    if len(rows) != 24:
        raise RuntimeError('legacy migration expects exactly 24 known tasks')
    to_convert = [x for x in rows if x['status']=='open' and x['task_type']!=V2_TASK_TYPE]
    to_create = [x for x in rows if x['status']=='done' and not conn.execute(
        "SELECT 1 FROM tasks WHERE customer_id=? AND task_type=?",
        (x['customer_id'], V2_TASK_TYPE),
    ).fetchone()]
    report = {'found':len(rows), 'to_convert':len(to_convert),
              'to_create':len(to_create), 'preserve_completed':sum(
                  x['status']=='done' for x in rows)}
    if not apply:
        return {'mode':'preview', **report}
    conn.execute('SAVEPOINT prospect_v2_legacy_migration')
    try:
        for x in to_convert:
            conn.execute(
                """UPDATE tasks SET task_type=?,processing_state='research_due',
                   inferred_task_type=NULL,due_date=?,is_send=0,
                   requires_approval=0,updated_at=?
                   WHERE id=? AND status='open'""",
                (V2_TASK_TYPE, now_str()[:10], now_str(), x['id']),
            )
        for x in to_create:
            tid = IdGen(conn,'tasks','TSK').next()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,status,
                   task_type,processing_state,is_send,requires_approval,created_at,updated_at)
                   VALUES(?,?,?,?,'open',?,'research_due',0,0,?,?)""",
                (tid,x['customer_id'],ACTION,now_str()[:10],V2_TASK_TYPE,
                 now_str(),now_str()),
            )
        conn.execute('RELEASE SAVEPOINT prospect_v2_legacy_migration')
    except Exception:
        conn.execute('ROLLBACK TO SAVEPOINT prospect_v2_legacy_migration')
        conn.execute('RELEASE SAVEPOINT prospect_v2_legacy_migration')
        raise
    return {'mode':'applied',**report,
            'converted':len(to_convert),'created':len(to_create),
            'outbound_created':0,'completed_contact_records_preserved':True}


def candidates(conn, *, limit: int = 500, since: str = '2026-11-13') -> list[dict]:
    return [dict(row) for row in conn.execute(
        """SELECT c.id,c.name,c.status,c.created_at
           FROM customers c
           WHERE c.source_primary='Prospect Discovery'
             AND c.status='待背调'
             AND c.created_at>=?
             AND NOT EXISTS (
               SELECT 1 FROM tasks t WHERE t.customer_id=c.id AND t.status='open')
             AND NOT EXISTS (
               SELECT 1 FROM email_outbox o WHERE o.customer_id=c.id
                 AND o.status NOT IN ('cancelled','failed'))
             AND NOT EXISTS (
               SELECT 1 FROM whatsapp_outbox w WHERE w.customer_id=c.id
                 AND w.status NOT IN ('cancelled','failed'))
           ORDER BY c.created_at,c.id LIMIT ?""", (since, max(0, min(limit, 500)),)
    )]


def recover(conn, *, apply: bool = False, limit: int = 500,
            since: str = '2026-11-13') -> dict:
    pending = candidates(conn, limit=limit, since=since)
    if not apply:
        return {"mode": "preview", "eligible_count": len(pending),
                "customer_ids": [x['id'] for x in pending], "created": 0}
    created = []
    conn.execute("SAVEPOINT prospect_research_task_v2")
    try:
        for customer in pending:
            # Recheck in this transaction in case the caller's connection
            # observed a concurrent worker task after the initial snapshot.
            if conn.execute(
                "SELECT 1 FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",
                (customer['id'],),
            ).fetchone():
                continue
            tid = C.add_task(conn, IdGen(conn, 'tasks', 'TSK'), customer['id'],
                             action=ACTION, due_date=now_str()[:10])
            if not tid:
                raise RuntimeError('research task creation failed for '+customer['id'])
            conn.execute(
                """UPDATE tasks SET task_type='prospect_business_research_v2',
                   processing_state='research_due',is_send=0,requires_approval=0
                   WHERE id=?""", (tid,),
            )
            created.append({'customer_id': customer['id'], 'task_id': tid})
        conn.execute("RELEASE SAVEPOINT prospect_research_task_v2")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT prospect_research_task_v2")
        conn.execute("RELEASE SAVEPOINT prospect_research_task_v2")
        raise
    return {"mode": "applied", "eligible_count": len(pending),
            "created": len(created), "tasks": created,
            "outbound_created": 0, "auto_approved": False}
