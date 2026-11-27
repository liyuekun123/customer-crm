"""Persistent in-app CRM notifications with stable de-duplication keys."""
from __future__ import annotations

import hashlib
from typing import Any

from db import now_str
import alert_policy as ALERT_POLICY


def _notification_id(dedupe_key: str) -> str:
    digest = hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()[:20]
    return f"NTF-{digest}"


def upsert_notification(
    conn,
    *,
    dedupe_key: str,
    kind: str,
    severity: str,
    title: str,
    body: str = "",
    customer_id: str | None = None,
    outbox_id: str | None = None,
    bounce_id: str | None = None,
) -> dict[str, Any]:
    """Create or re-alert one logical notification.

    A repeated occurrence reopens the same notification and increments occurrence_count
    instead of creating noisy duplicates.
    """
    key = str(dedupe_key or "").strip()
    if not key:
        raise ValueError("notification dedupe_key is required")
    policy = ALERT_POLICY.classify(kind, severity)
    severity = policy["severity"]
    if policy["action"] == "suppress":
        now = now_str()
        existing = conn.execute(
            "SELECT * FROM crm_notifications WHERE dedupe_key=?", (key,)
        ).fetchone()
        if existing and not int(existing["is_resolved"] or 0):
            conn.execute(
                """UPDATE crm_notifications
                   SET is_resolved=1,resolved_at=?,updated_at=?
                   WHERE dedupe_key=?""",
                (now, now, key),
            )
        return {
            "id": existing["id"] if existing else None,
            "dedupe_key": key,
            "kind": kind,
            "severity": severity,
            "suppressed": True,
            "is_resolved": 1,
            "alert_policy": policy,
        }
    now = now_str()
    existing = conn.execute(
        "SELECT * FROM crm_notifications WHERE dedupe_key=?", (key,)
    ).fetchone()
    if existing:
        conn.execute(
            """UPDATE crm_notifications
               SET kind=?, severity=?, title=?, body=?,
                   customer_id=COALESCE(?, customer_id),
                   outbox_id=COALESCE(?, outbox_id),
                   bounce_id=COALESCE(?, bounce_id),
                   is_read=0, read_at=NULL,
                   is_resolved=0, resolved_at=NULL,
                   occurrence_count=occurrence_count+1,
                   last_occurred_at=?, updated_at=?
               WHERE dedupe_key=?""",
            (
                kind, severity, title, body,
                customer_id, outbox_id, bounce_id,
                now, now, key,
            ),
        )
    else:
        conn.execute(
            """INSERT INTO crm_notifications
               (id,kind,severity,title,body,customer_id,outbox_id,bounce_id,dedupe_key,
                is_read,read_at,is_resolved,resolved_at,occurrence_count,
                last_occurred_at,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,0,NULL,0,NULL,1,?,?,?)""",
            (
                _notification_id(key), kind, severity, title, body,
                customer_id, outbox_id, bounce_id, key,
                now, now, now,
            ),
        )
    row = conn.execute(
        "SELECT * FROM crm_notifications WHERE dedupe_key=?", (key,)
    ).fetchone()
    return dict(row)


def resolve_notification(conn, dedupe_key: str) -> bool:
    """Mark an active issue as recovered while preserving it for audit."""
    now = now_str()
    cur = conn.execute(
        """UPDATE crm_notifications
           SET is_resolved=1, resolved_at=?, updated_at=?
           WHERE dedupe_key=? AND is_resolved=0""",
        (now, now, dedupe_key),
    )
    return bool(cur.rowcount)


def resolve_notifications_by_prefix(conn, dedupe_prefix: str) -> int:
    """Resolve active notifications whose stable dedupe key belongs to one issue family."""
    prefix = str(dedupe_prefix or "")
    if not prefix:
        return 0
    now = now_str()
    cur = conn.execute(
        """UPDATE crm_notifications
           SET is_resolved=1,resolved_at=?,updated_at=?
           WHERE dedupe_key LIKE ? AND is_resolved=0""",
        (now, now, prefix.replace("%", "\\%") + "%"),
    )
    return int(cur.rowcount or 0)


def mark_read(conn, notification_id: str) -> bool:
    now = now_str()
    cur = conn.execute(
        """UPDATE crm_notifications
           SET is_read=1, read_at=?, updated_at=?
           WHERE id=?""",
        (now, now, notification_id),
    )
    return bool(cur.rowcount)


def mark_all_read(conn) -> int:
    now = now_str()
    cur = conn.execute(
        """UPDATE crm_notifications
           SET is_read=1, read_at=?, updated_at=?
           WHERE is_read=0""",
        (now, now),
    )
    return int(cur.rowcount or 0)
