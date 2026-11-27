"""Offline CRM scheduler adapter: approved queue discovery, due-time and state.

Production paths are read-only; fake delivery remains disabled outside tests.
"""
from __future__ import annotations
import os,re,sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import multi_sales_crm_approval_queue_bridge as BRIDGE

BJ=ZoneInfo("Asia/Shanghai")
WHEN=re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\Z")
class SchedulerAdapterError(RuntimeError):pass

def due_in_beijing(scheduled:str,*,now:datetime|None=None)->bool:
    if not isinstance(scheduled,str) or not WHEN.fullmatch(scheduled):
        return False
    try:target=datetime.strptime(scheduled,"%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ)
    except ValueError:return False
    clock=now or datetime.now(BJ)
    if clock.tzinfo is None:raise SchedulerAdapterError("Clock must be timezone aware")
    return target<=clock.astimezone(BJ)

def discover_approved_readonly(crm_database:Path,spec,*,limit:int=50):
    """Discover account-owned pending handoffs without modifying CRM."""
    if not isinstance(limit,int) or not 1<=limit<=100:
        raise SchedulerAdapterError("Invalid discovery limit")
    try:
        with closing(SQLITE.read_only(crm_database,timeout=5)) as db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            candidates=db.execute("""SELECT e.id,e.approved_content_hash,e.send_at_beijing
              FROM email_outbox AS e
              JOIN personal_email_handoff_intents AS h ON h.email_id=e.id
              WHERE e.mailbox_account_id=? AND e.sales_owner_user_id=?
                AND e.approval_status='approved'
                AND e.status IN ('approved','scheduled')
                AND h.mailbox_account_id=e.mailbox_account_id
                AND h.sales_owner_user_id=e.sales_owner_user_id
                AND h.state='in_flight' AND h.remote_msgid IS NULL
              ORDER BY e.send_at_beijing,e.id LIMIT ?""",
              (spec.account_id,spec.owner_user_id,limit)).fetchall()
    except (sqlite3.Error,OSError) as exc:
        raise SchedulerAdapterError("CRM approval discovery unavailable") from exc
    verify=BRIDGE.current_approval(crm_database,spec)
    results=[]
    for row in candidates:
        email,digest,when=row
        if verify(spec.account_id,spec.owner_user_id,email,digest,when):
            results.append({"email_id":email,"approved_hash":digest,
                            "send_at_beijing":when,"account_id":spec.account_id})
    return results

def sync_approved_test_only(crm_database:Path,spec,*,limit:int=50):
    """Use production-shaped CRM approvals but never enroll live jobs."""
    if os.environ.get("CRM_TEST_MODE")!="1" or not spec.sender.endswith("@example.test"):
        raise SchedulerAdapterError("Queue sync not commissioned")
    result=[]
    for item in discover_approved_readonly(crm_database,spec,limit=limit):
        result.append(BRIDGE.enqueue_from_crm(crm_database,spec,
            email_id=item["email_id"],approved_hash=item["approved_hash"],
            send_at_beijing=item["send_at_beijing"]))
    return result

def tick_test_only(crm_database:Path,spec,*,transport,now:datetime|None=None,
                   limit:int=50):
    if os.environ.get("CRM_TEST_MODE")!="1" or not spec.sender.endswith("@example.test"):
        raise SchedulerAdapterError("Scheduler not commissioned")
    queued=sync_approved_test_only(crm_database,spec,limit=limit)
    delivered=BRIDGE.dispatch_account_due(crm_database,spec,
        now_due_check=lambda when:due_in_beijing(when,now=now),
        transport=transport,limit=min(limit,50))
    return {"queued":queued,"dispatch":delivered}
