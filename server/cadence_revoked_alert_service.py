"""M6-12 bounded, idempotent alerts for overdue revoked follow-up drafts.

Only inserts/resolves crm_notifications; never operates on customers, tasks,
email_outbox, external providers, or sender accounts. A grace period avoids
false alarms while the normal background worker retries generation.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import cadence_revoked_monitor as MONITOR
import notification_service as NOTIFICATIONS

PREFIX = "cadence:revoked_missing:"
KIND = "cadence_followup_draft_missing"
GRACE_MINUTES = 60
LIMIT = 500


def reconcile(conn, *, as_of: str | None = None) -> dict:
    now = MONITOR._dt(as_of) if as_of is not None else datetime.now(
        ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    if now is None:
        raise ValueError("Bad Beijing local timestamp")
    result = MONITOR.snapshot(
        conn, as_of=now.strftime("%Y-%m-%d %H:%M:%S"),limit=LIMIT)
    current={}
    for row in result["items"]:
        if row["assessment"] not in {"overdue_without_replacement", "task_missing"}:
            continue
        due=MONITOR._dt(row["due_at"])
        if due is None:
            # Unknown due time requires manual diagnostics; no guessing.
            continue
        if now < due + timedelta(minutes=GRACE_MINUTES):
            continue
        task_id=row["task_id"]
        customer=conn.execute(
            """SELECT e.customer_id
               FROM email_outbox e JOIN customers c ON c.id=e.customer_id
               WHERE e.id=?""",(row["cancelled_email_id"],),
        ).fetchone()
        if customer:
            current[PREFIX+task_id]=(row,customer[0])
    created=0
    existing=0
    for key,(item,customer_id) in current.items():
        prev=conn.execute(
            "SELECT is_resolved FROM crm_notifications WHERE dedupe_key=?",(key,),
        ).fetchone()
        if prev is not None and not prev[0]:
            existing+=1
            continue
        NOTIFICATIONS.upsert_notification(
            conn,dedupe_key=key,kind=KIND,severity="warning",
            title="跟进任务到期仍缺少待审核邮件",
            body=("到期的跟进任务尚未产生新的有效审核邮件。"
                  "请核对任务生成门禁和原邮箱状态；系统不会自动发送。"),
            customer_id=customer_id)
        created+=1
    resolved=0
    # A scan at LIMIT could be truncated. Never resolve unobserved items,
    # since they may still require attention.
    if result["checked"]<LIMIT:
        old=conn.execute(
            """SELECT dedupe_key FROM crm_notifications
               WHERE kind=? AND is_resolved=0""",(KIND,),
        ).fetchall()
        for r in old:
            if r[0] not in current:
                if NOTIFICATIONS.resolve_notification(conn,r[0]):
                    resolved+=1
    return {"ok":True,"checked":result["checked"],"due_unrecovered":len(current),
            "created":created,"unchanged":existing,"resolved":resolved,
            "scan_complete":result["checked"]<LIMIT,
            "auto_draft_created":False,"messages_sent":False}
