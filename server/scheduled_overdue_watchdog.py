"""Detect scheduled outbound work that is overdue without a final send result.

Notification-only watchdog. It never reschedules, retries, sends, cancels, or approves.
"""
from __future__ import annotations

import datetime
import os
from typing import Any

from db import get_conn
import notification_service as NS


VERSION = "scheduled-overdue-watchdog-v1"
GRACE_MINUTES = max(
    5, min(180, int(os.environ.get("SCHEDULED_OVERDUE_GRACE_MINUTES", "15")))
)
_PREFIX = "scheduled-overdue:"


def _dt(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(str(value)[:19])
    except (TypeError, ValueError):
        return None


def _candidate_rows(
    conn,
    *,
    now: datetime.datetime | None = None,
    grace_minutes: int | None = None,
) -> list[dict[str, Any]]:
    current = now or datetime.datetime.now()
    grace = GRACE_MINUTES if grace_minutes is None else max(0, int(grace_minutes))
    cutoff = current - datetime.timedelta(minutes=grace)
    items: list[dict[str, Any]] = []

    for row in conn.execute(
        """SELECT e.id,e.customer_id,c.name AS customer_name,e.task_id,
                  e.status,e.approval_status,e.approved_at,e.approved_by,
                  e.send_at_beijing,e.scheduled_at,e.sent_at,e.email_mcp_msgid,
                  e.smtp_status,e.crm_event_id,e.needs_attention,e.error,
                  e.created_at,e.updated_at
           FROM email_outbox e
           JOIN customers c ON c.id=e.customer_id
           WHERE e.status='scheduled'
             AND e.approval_status='approved'
             AND e.sent_at IS NULL
             AND e.crm_event_id IS NULL
           ORDER BY e.send_at_beijing,e.id"""
    ):
        item = dict(row)
        planned = _dt(item.get("send_at_beijing"))
        if not planned or planned > cutoff:
            continue
        item["channel"] = "email"
        item["overdue_minutes"] = round(
            max(0.0, (current - planned).total_seconds() / 60.0), 1
        )
        items.append(item)

    for row in conn.execute(
        """SELECT w.id,w.customer_id,c.name AS customer_name,w.task_id,
                  w.status,w.approval_status,w.approved_at,w.approved_by,
                  w.send_at_beijing,w.scheduled_at,w.executed_at,w.sent_event_id,
                  w.bridge_task_id,w.extension_status,w.needs_attention,w.error,
                  w.created_at,w.updated_at
           FROM whatsapp_outbox w
           JOIN customers c ON c.id=w.customer_id
           WHERE w.status='scheduled'
             AND w.approval_status='approved'
             AND w.executed_at IS NULL
             AND w.sent_event_id IS NULL
           ORDER BY w.send_at_beijing,w.id"""
    ):
        item = dict(row)
        planned = _dt(item.get("send_at_beijing"))
        if not planned or planned > cutoff:
            continue
        item["channel"] = "whatsapp"
        item["overdue_minutes"] = round(
            max(0.0, (current - planned).total_seconds() / 60.0), 1
        )
        items.append(item)

    return items


def snapshot(
    *,
    conn=None,
    now: datetime.datetime | None = None,
    grace_minutes: int | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    own = conn is None
    conn = conn or get_conn()
    try:
        items = _candidate_rows(conn, now=now, grace_minutes=grace_minutes)
        grace = GRACE_MINUTES if grace_minutes is None else max(0, int(grace_minutes))
        return {
            "version": VERSION,
            "read_only": True,
            "grace_minutes": grace,
            "count": len(items),
            "email_count": sum(1 for x in items if x["channel"] == "email"),
            "whatsapp_count": sum(1 for x in items if x["channel"] == "whatsapp"),
            "items": items[: max(0, min(int(limit), 500))],
        }
    finally:
        if own:
            conn.close()


def reconcile(
    conn,
    *,
    now: datetime.datetime | None = None,
    grace_minutes: int | None = None,
) -> dict[str, Any]:
    active = _candidate_rows(conn, now=now, grace_minutes=grace_minutes)
    active_keys: set[str] = set()
    created: list[str] = []
    reopened: list[str] = []
    unchanged: list[str] = []
    grace = GRACE_MINUTES if grace_minutes is None else max(0, int(grace_minutes))

    for item in active:
        key = f"{_PREFIX}{item['channel']}:{item['id']}"
        active_keys.add(key)
        existing = conn.execute(
            "SELECT id,is_resolved FROM crm_notifications WHERE dedupe_key=?",
            (key,),
        ).fetchone()
        if existing and not int(existing["is_resolved"] or 0):
            unchanged.append(existing["id"])
            continue

        label = "Email" if item["channel"] == "email" else "WhatsApp"
        body = (
            f"{label} {item['id']} 计划于 {item.get('send_at_beijing') or '-'} 发送，"
            f"已超过计划时间 {item.get('overdue_minutes') or 0} 分钟且仍无最终发送结果。"
            f" Watchdog 宽限期为 {grace} 分钟。请核对外部发送系统/结果同步；"
            "系统不会自动重排、重试或重发。"
        )
        notice = NS.upsert_notification(
            conn,
            dedupe_key=key,
            kind="scheduled_overdue",
            severity="warning",
            title=f"排程已过期仍未完成：{label} {item['id']}",
            body=body,
            customer_id=item["customer_id"],
            outbox_id=item["id"],
        )
        if existing:
            reopened.append(notice.get("id"))
        else:
            created.append(notice.get("id"))

    rows = conn.execute(
        """SELECT id,dedupe_key FROM crm_notifications
           WHERE dedupe_key LIKE ? AND is_resolved=0""",
        (_PREFIX + "%",),
    ).fetchall()
    resolved: list[str] = []
    for row in rows:
        key = str(row["dedupe_key"] or "")
        if key in active_keys:
            continue
        if NS.resolve_notification(conn, key):
            resolved.append(row["id"])

    return {
        "version": VERSION,
        "active": len(active),
        "created": [x for x in created if x],
        "reopened": [x for x in reopened if x],
        "unchanged": [x for x in unchanged if x],
        "resolved": resolved,
        "auto_reschedule": False,
        "auto_retry": False,
        "auto_send": False,
    }
