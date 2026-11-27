"""M6-11 independently owned push devices and business-source routing.

No privilege is inferred from a device endpoint or alert title. Personal
push uses trusted signed user, frozen mailbox and current customer owner.
Legacy unbound subscriptions and unsupported sources are never routed in
multi-user mode. This module NEVER sends Web Push or changes customer state.
"""
from __future__ import annotations

import sqlite3
import alert_policy as ALERT_POLICY


class PushScopeError(ValueError):
    pass


def multi_mode() -> bool:
    import os
    return os.environ.get("CRM_MULTI_USER_AUTH") == "1"


def push_scoped_mode() -> bool:
    """Scope Web Push without enabling unrelated legacy M2 API guards."""
    import os
    return multi_mode() or os.environ.get('CRM_WEB_PUSH_SCOPED') == '1'


def actor(conn: sqlite3.Connection, user_id: str, role: str):
    row = conn.execute("SELECT role,status FROM crm_users WHERE id=?", (user_id,)).fetchone()
    if not row or row[0] != role or row[1] != "active":
        raise PushScopeError("Active signed employee required")
    return role


def owner_of_subscription(conn, endpoint: str):
    return conn.execute("SELECT user_id,enabled FROM web_push_subscriptions WHERE endpoint=?",
                        (str(endpoint or "").strip(),)).fetchone()


def validate_subscription_change(conn, endpoint: str, user_id: str, role: str, *,
                                 registering: bool):
    actor(conn,user_id,role)
    old = owner_of_subscription(conn,endpoint)
    if old is not None and old[0] != user_id:
        # A legacy unbound endpoint is not evidence of ownership.
        raise PushScopeError("Device endpoint belongs to another or unbound identity")
    if not registering and not old:
        raise PushScopeError("Employee does not own this push subscription")
    return True


def source_visible(conn, user_id: str, source_key: str) -> bool:
    """Recheck current owner BOTH when queuing and immediately before send."""
    u = conn.execute("SELECT role,status FROM crm_users WHERE id=?", (user_id,)).fetchone()
    if not u or u[1] != "active":
        return False
    state = conn.execute(
        "SELECT category,source_ref,active FROM web_push_alert_state WHERE source_key=?",
        (source_key,),
    ).fetchone()
    if not state or not state[2]:
        return False
    cat,ref = state[0],state[1]
    if cat == 'test' and ref == user_id and source_key.startswith(
            'test:user:'+user_id+':'):
        return True
    if source_key == "approval:email:"+str(ref) and cat == "approval":
        return bool(conn.execute(
            """SELECT 1 FROM email_outbox e
               JOIN customers c ON c.id=e.customer_id
               JOIN user_channel_bindings b
                 ON b.account_id=e.mailbox_account_id
               JOIN channel_accounts a ON a.id=b.account_id
               WHERE e.id=? AND e.status IN ('draft','awaiting_approval')
                 AND e.review_held_at IS NULL
                 AND e.sales_owner_user_id=? AND c.owner_user_id=?
                 AND b.user_id=? AND b.permission='owner' AND b.active=1
                 AND a.company_id='LANJING' AND a.channel='email'
               LIMIT 1""",(ref,user_id,user_id,user_id),
        ).fetchone())
    if source_key in ("p1:"+str(ref),"needs-human:"+str(ref)) and cat in ("p1","needs_human"):
        return bool(conn.execute(
            """SELECT 1 FROM tasks t JOIN customers c ON c.id=t.customer_id
               WHERE t.id=? AND c.owner_user_id=?
                 AND t.status='open'
                 AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)
                 AND (
                   (?='needs_human' AND t.processing_state='needs_human')
                   OR (?='p1' AND t.note LIKE '【系统高风险异常待处理】%')
                 ) LIMIT 1""",(ref,user_id,user_id,cat,cat),
        ).fetchone())
    if source_key=="needs-human:cadence:"+str(ref) and cat=="needs_human":
        # A previously queued alert must not reach the former owner after
        # customer handoff, task completion or a replacement mail is created.
        notice=conn.execute(
            """SELECT dedupe_key,customer_id FROM crm_notifications
               WHERE id=? AND kind='cadence_followup_draft_missing'
                 AND is_resolved=0""",(ref,),
        ).fetchone()
        if not notice or not notice[1] or not str(notice[0]).startswith(
                "cadence:revoked_missing:"):
            return False
        task_id=str(notice[0]).removeprefix("cadence:revoked_missing:")
        return bool(conn.execute(
            """SELECT 1 FROM tasks t JOIN customers c ON c.id=t.customer_id
               WHERE t.id=? AND t.customer_id=? AND t.status='open'
                 AND c.owner_user_id=?
                 AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)
                 AND NOT EXISTS (
                   SELECT 1 FROM email_outbox e WHERE e.task_id=t.id
                     AND e.status IN ('draft','awaiting_approval','scheduled',
                                      'sending','sent','delivery_unconfirmed'))
               LIMIT 1""",
            (task_id,notice[1],user_id,user_id),
        ).fetchone())
    if source_key in ("p1:supply:"+str(ref),"needs-human:supply:"+str(ref)):
        return u[0] == "admin" and cat in ("p1","needs_human")
    if source_key == "p1:system:"+str(ref) and cat == "p1":
        if u[0] != "admin":
            return False
        notice = conn.execute(
            "SELECT kind,is_resolved FROM crm_notifications WHERE id=?", (ref,)
        ).fetchone()
        return bool(notice and not notice["is_resolved"]
                    and notice["kind"] in ALERT_POLICY.ADMIN_P0_PUSH_KINDS)
    # No WA, test, unbound, orphan or unknown source leakage.
    return False


def status_mine(conn, *, user_id:str, role:str) -> dict:
    actor(conn,user_id,role)
    row=conn.execute(
        """SELECT COUNT(*) total,
                  COALESCE(SUM(CASE WHEN enabled=1 THEN 1 ELSE 0 END),0) enabled
           FROM web_push_subscriptions WHERE user_id=?""",(user_id,),
    ).fetchone()
    return {"ok":True,"scope":"mine","subscriptions":{"total":row[0],"enabled":row[1]},
            "legacy_unbound_excluded":True}
