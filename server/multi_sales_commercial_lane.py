"""M6-13 strict preflight for one owner's personal follow-up lane.

Company discovery stays shared. This is a read-only, fail-closed prerequisite
for the *personal* follow-up draft renderer. It never uses ambient Alex identity,
creates an outbox, approves, dispatches, invokes AI, or calls external providers.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo
import sqlite3

import multi_sales_mailbox as MAIL

TYPES=frozenset({"no_reply_followup","referral_followup"})
READY="ready_for_personal_draft"


class PersonalLaneHold(ValueError):
    pass


def _now(value=None):
    if value is None:
        return datetime.now(ZoneInfo("Asia/Shanghai")).replace(tzinfo=None)
    try:
        return datetime.fromisoformat(str(value)[:19])
    except (ValueError,TypeError) as exc:
        raise PersonalLaneHold("invalid_reference_time") from exc


def _date(value):
    try:
        return datetime.fromisoformat(str(value)[:19])
    except (ValueError,TypeError):
        return None


def preflight(conn:sqlite3.Connection, task_id:str, *,as_of=None) -> dict:
    row=conn.execute(
        """SELECT t.id,t.customer_id,t.status,t.task_type,t.assigned_user_id,
                  t.next_worker_at,t.due_date,c.owner_user_id,
                  c.excluded,c.merged_into
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.id=?""",(task_id,),
    ).fetchone()
    if not row:
        raise PersonalLaneHold("missing_customer_or_task")
    task=dict(row);owner=task["owner_user_id"]
    result={"task_id":task_id,"customer_id":task["customer_id"],
            "sales_owner_user_id":owner,"mailbox_account_id":None,
            "state":"blocked","reason":None,"sender_display_name":None,
            "sender_email":None,"signature_hash":None,
            "personal_draft_only":True,"sent":False,"approved":False}
    def hold(reason):
        result["reason"]=reason
        return result
    if not owner:
        return hold("unassigned_customer")
    if task["status"]!="open" or task["task_type"] not in TYPES:
        return hold("not_open_personal_followup")
    if task["excluded"] or task["merged_into"]:
        return hold("customer_excluded_or_merged")
    if task["assigned_user_id"] and task["assigned_user_id"]!=owner:
        return hold("task_assignee_differs_from_customer_owner")
    when=_date(task["next_worker_at"] or task["due_date"])
    if not when:
        return hold("task_due_time_unknown")
    if when>_now(as_of):
        return hold("not_due")
    user=conn.execute(
        "SELECT id,display_name,status FROM crm_users WHERE id=?",(owner,),
    ).fetchone()
    if not user or user["status"]!="active":
        return hold("employee_not_active")
    try:
        mailbox=MAIL.bound_mailbox(conn,owner,for_send=False)
    except MAIL.MailboxIdentityError:
        return hold("no_active_owner_mailbox")
    result["mailbox_account_id"]=mailbox["id"]
    if mailbox["permission"]!="owner":
        return hold("default_mailbox_not_owned")
    if (not mailbox["enabled"] or mailbox["verification_status"]!="verified"
            or mailbox["transport_status"]!="ready"):
        return hold("original_mailbox_outbound_not_verified")
    try:
        signature=MAIL.signature_snapshot(conn,mailbox["id"])
    except MAIL.MailboxIdentityError:
        return hold("personal_signature_missing")
    # Cross-account historical messages can only be followed up after an
    # explicit, audited handoff that reconciles sender and thread. Never reply
    # to an Alex message from another employee's account by accident.
    foreign=conn.execute(
        """SELECT 1 FROM email_outbox
           WHERE customer_id=? AND status IN ('sent','scheduled',
                 'sending','delivery_unconfirmed')
             AND (sales_owner_user_id IS NULL OR sales_owner_user_id<>?
                  OR mailbox_account_id IS NULL OR mailbox_account_id<>?)
           LIMIT 1""",
        (task["customer_id"],owner,mailbox["id"]),
    ).fetchone()
    if foreign:
        return hold("existing_thread_sender_mismatch_requires_handoff")
    result.update({
        "state":READY,"reason":None,
        "sender_display_name":user["display_name"],
        "sender_email":mailbox["address_normalized"],
        "signature_hash":signature["snapshot_hash"],
    })
    return result


def require_personal(conn,task_id,*,as_of=None):
    state=preflight(conn,task_id,as_of=as_of)
    if state["state"]!=READY:
        raise PersonalLaneHold(state["reason"])
    return state


def shadow_plan(conn:sqlite3.Connection, *,as_of=None,limit:int=20):
    """Never executes customer/prospect work; safe for disabled sender accounts."""
    now=_now(as_of)
    rows=conn.execute(
        """SELECT id FROM tasks WHERE status='open'
             AND task_type IN ('no_reply_followup','referral_followup')
             AND COALESCE(next_worker_at,due_date,'')<=?
           ORDER BY COALESCE(next_worker_at,due_date),id LIMIT ?""",
        (now.strftime("%Y-%m-%d %H:%M:%S"),max(1,min(int(limit),100))),
    ).fetchall()
    items=[preflight(conn,r[0],as_of=now.strftime("%Y-%m-%d %H:%M:%S"))
           for r in rows]
    counts={}
    for item in items:
        key=item["reason"] or READY
        counts[key]=counts.get(key,0)+1
    # Do not return names, contact addresses, signatures, or message texts
    # in a company-level worker status report.
    return {"ok":True,"scope":"individual_owner_preflight",
            "checked":len(items),"ready":counts.get(READY,0),
            "blocked":len(items)-counts.get(READY,0),"reason_counts":counts,
            "drafts_created":0,"messages_sent":0,
            "personal_execution_enabled":False}
