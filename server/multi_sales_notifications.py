"""M6-10 independent, owner-filtered inbox notification read receipts.

Company records remain shared and immutable for individual read actions.
Only customer-owner notifications are displayed to a sales employee; a truly
global (no customer/outbox/bounce) operational notice belongs to active admin.
An occurrence increment reopens a notification independently per employee.
"""
from __future__ import annotations

import sqlite3
from db import now_str


class PersonalNotificationError(ValueError):
    pass


VISIBILITY="""
    (
      (n.customer_id IS NOT NULL OR n.outbox_id IS NOT NULL)
      AND (n.customer_id IS NULL OR EXISTS (
           SELECT 1 FROM customers c
           WHERE c.id=n.customer_id AND c.owner_user_id=?))
      AND (n.outbox_id IS NULL OR EXISTS (
           SELECT 1 FROM email_outbox e JOIN customers c ON c.id=e.customer_id
           WHERE e.id=n.outbox_id AND c.owner_user_id=?
             AND e.sales_owner_user_id=? AND e.mailbox_account_id IS NOT NULL))
    )
    OR (
      ?='admin' AND n.customer_id IS NULL AND n.outbox_id IS NULL
      AND n.bounce_id IS NULL
    )
"""
# Parenthesized so every additional WHERE expression retains the owner restriction.
def _scope(user_id:str,role:str):
    return (user_id,user_id,user_id,role)


def _active(conn:sqlite3.Connection,user_id:str,role:str):
    row=conn.execute("SELECT role,status FROM crm_users WHERE id=?",(user_id,)).fetchone()
    if not row or row[0]!=role or row[1]!="active":
        raise PersonalNotificationError("Active signed employee is required")


def list_mine(conn:sqlite3.Connection, *,user_id:str,role:str,
              unread_only:bool=False,limit:int=100):
    _active(conn,user_id,role)
    where="("+VISIBILITY+")"
    clause=" AND COALESCE(r.seen_occurrence_count,0)<n.occurrence_count" if unread_only else ""
    rows=conn.execute(
        """SELECT n.*,c.name AS customer_name,
                  COALESCE(r.seen_occurrence_count,0) AS __seen_count,
                  r.read_at AS __personal_read_at
           FROM crm_notifications n
           LEFT JOIN customers c ON c.id=n.customer_id
           LEFT JOIN crm_notification_user_receipts r
             ON r.notification_id=n.id AND r.user_id=?
           WHERE """+where+clause+"""
           ORDER BY CASE WHEN COALESCE(r.seen_occurrence_count,0)<n.occurrence_count
                         THEN 0 ELSE 1 END,
                    n.is_resolved ASC,
                    COALESCE(n.last_occurred_at,n.updated_at,n.created_at) DESC
           LIMIT ?""",
        (user_id,*_scope(user_id,role),max(1,min(int(limit),300))),
    ).fetchall()
    visible=[]
    for r in rows:
        item=dict(r)
        seen=item.pop("__seen_count",0)
        when=item.pop("__personal_read_at",None)
        item["is_read"]=int(seen>=item["occurrence_count"])
        item["read_at"]=when if item["is_read"] else None
        visible.append(item)
    counts=conn.execute(
        """SELECT COUNT(*) AS total,
                  COALESCE(SUM(CASE WHEN COALESCE(r.seen_occurrence_count,0)
                                        <n.occurrence_count THEN 1 ELSE 0 END),0) AS unread,
                  COALESCE(SUM(CASE WHEN n.is_resolved=0 THEN 1 ELSE 0 END),0) AS open
           FROM crm_notifications n
           LEFT JOIN crm_notification_user_receipts r
             ON r.notification_id=n.id AND r.user_id=?
           WHERE """+where,
        (user_id,*_scope(user_id,role)),
    ).fetchone()
    return {"ok":True,"items":visible,"counts":dict(counts)}


def _visible_notifications(conn, user_id,role,notification_id=None,unread_only=False):
    where="("+VISIBILITY+")"
    params=[*_scope(user_id,role)]
    if notification_id is not None:
        where+=" AND n.id=?"
        params.append(notification_id)
    if unread_only:
        where+=" AND COALESCE(r.seen_occurrence_count,0)<n.occurrence_count"
    params=[user_id,*params]
    return conn.execute(
        """SELECT n.id,n.occurrence_count FROM crm_notifications n
           LEFT JOIN crm_notification_user_receipts r
             ON r.notification_id=n.id AND r.user_id=?
           WHERE """+where,
        params,
    ).fetchall()


def mark_read(conn, *,user_id:str,role:str,notification_id:str) -> bool:
    _active(conn,user_id,role)
    rows=_visible_notifications(conn,user_id,role,notification_id)
    if len(rows)!=1:
        raise PersonalNotificationError("Notification not assigned to this employee")
    _receipt(conn,notification_id,user_id,rows[0][1])
    return True


def _receipt(conn,notification_id,user_id,occurrences):
    conn.execute(
        """INSERT INTO crm_notification_user_receipts(
              notification_id,user_id,seen_occurrence_count,read_at)
           VALUES(?,?,?,?)
           ON CONFLICT(notification_id,user_id)
           DO UPDATE SET seen_occurrence_count=excluded.seen_occurrence_count,
                         read_at=excluded.read_at""",
        (notification_id,user_id,occurrences,now_str()),
    )


def mark_all_read(conn,*,user_id:str,role:str) -> int:
    _active(conn,user_id,role)
    rows=_visible_notifications(conn,user_id,role,unread_only=True)
    for r in rows:
        _receipt(conn,r[0],user_id,r[1])
    return len(rows)
