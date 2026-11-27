"""Watch approved outbound rows that never crossed into scheduling.

This service creates/resolves durable notifications only. It never schedules, sends,
approves, revokes, or edits outbound content.
"""
from __future__ import annotations

import datetime
import os
from typing import Any

from db import get_conn
import notification_service as NS


VERSION = "approved-unscheduled-watchdog-v1"
GRACE_MINUTES = max(
    1, min(120, int(os.environ.get("APPROVED_UNSCHEDULED_GRACE_MINUTES", "5")))
)
_PREFIX = "approved-unscheduled:"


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
    cutoff = (current - datetime.timedelta(minutes=grace)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    items: list[dict[str, Any]] = []

    for row in conn.execute(
        """SELECT e.id,e.customer_id,c.name AS customer_name,e.task_id,
                  e.status,e.approval_status,e.approved_at,e.approved_by,
                  e.send_at_beijing,e.scheduled_at,e.sent_at,e.email_mcp_msgid,
                  e.subject,e.created_at,e.updated_at
           FROM email_outbox e
           JOIN customers c ON c.id=e.customer_id
           WHERE e.status='approved'
             AND e.approval_status='approved'
             AND e.approved_at IS NOT NULL
             AND e.approved_by IS NOT NULL
             AND e.approved_content_hash=e.content_hash
             AND e.approved_at<=?
             AND e.scheduled_at IS NULL
             AND e.sent_at IS NULL
             AND e.email_mcp_msgid IS NULL
           ORDER BY e.approved_at,e.id""",
        (cutoff,),
    ):
        item = dict(row)
        item["channel"] = "email"
        approved_at = _dt(item.get("approved_at")) or current
        item["age_minutes"] = round(
            max(0.0, (current - approved_at).total_seconds() / 60.0), 1
        )
        items.append(item)

    for row in conn.execute(
        """SELECT w.id,w.customer_id,c.name AS customer_name,w.task_id,
                  w.status,w.approval_status,w.approved_at,w.approved_by,
                  w.send_at_beijing,w.scheduled_at,w.executed_at,w.sent_event_id,
                  w.bridge_task_id,w.recipient_name,w.phone_e164,
                  w.created_at,w.updated_at
           FROM whatsapp_outbox w
           JOIN customers c ON c.id=w.customer_id
           WHERE w.status='approved'
             AND w.approval_status='approved'
             AND w.approved_at IS NOT NULL
             AND w.approved_by IS NOT NULL
             AND w.approved_content_hash=w.content_hash
             AND w.approved_at<=?
             AND w.scheduled_at IS NULL
             AND w.executed_at IS NULL
             AND w.sent_event_id IS NULL
             AND w.bridge_task_id IS NULL
           ORDER BY w.approved_at,w.id""",
        (cutoff,),
    ):
        item = dict(row)
        item["channel"] = "whatsapp"
        approved_at = _dt(item.get("approved_at")) or current
        item["age_minutes"] = round(
            max(0.0, (current - approved_at).total_seconds() / 60.0), 1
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
    """Create/resolve one durable notice per stuck approved outbound row."""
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

        channel_label = "Email" if item["channel"] == "email" else "WhatsApp"
        planned = str(item.get("send_at_beijing") or "").strip()
        body = (
            f"{channel_label} {item['id']} 已由 {item.get('approved_by') or 'user'} "
            f"于 {item.get('approved_at') or '-'} 批准，但超过 {grace} 分钟仍未进入排程。"
        )
        if planned:
            body += f" 草稿中计划时间：{planned}。"
        body += " 请人工选择排程或立即发送；系统不会自动排程或自动发送。"
        notice = NS.upsert_notification(
            conn,
            dedupe_key=key,
            kind="approved_unscheduled",
            severity="warning",
            title=f"已批准但未排程：{channel_label} {item['id']}",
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
        "auto_schedule": False,
        "auto_send": False,
    }
