"""M6-54 bounded receipt-only network poller; CRM writes via M6-53 ONLY.

Strict OFF by default, no SMTP/IMAP, no queue creation, no cancel POST.
Only known, immutable personal handoffs are eligible. Legacy Iris remains
supported; other Lanjing senders require the commissioned unified 4193 path.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

import multi_sales_personal_delivery_writer_m653 as DELIVERY
import multi_sales_personal_immediate_m700 as IMMEDIATE
import multi_sales_step4_transport as UNIFIED

MAX_BATCH=5
MAX_SECONDS=20
INTERVAL_SECONDS=60
_batch_lock=threading.Lock()
_stop=threading.Event()
_thread=None
_last={"started":False,"checked":0,"changed":0,"failed":0,"released":False}

def enabled():
    return (os.environ.get("CRM_PERSONAL_RECEIPT_POLL_ENABLED")=="1"
        and os.environ.get("CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED")=="1"
        and os.environ.get("CRM_ACTIVE_COMPANY")=="LANJING"
        and os.environ.get("CRM_EMPLOYEE_SCOPED_WRITES_ENABLED")=="1")

def candidates(database:Path,*,limit=MAX_BATCH):
    """List owned handoffs using legacy Iris or commissioned unified 4193."""
    if not enabled():return []
    n=max(1,min(int(limit),MAX_BATCH))
    unified_ready=(os.environ.get(UNIFIED.ENABLED)=="1" and
        (os.environ.get("LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED")=="1"
         or os.environ.get("CRM_TEST_MODE")=="1"))
    with closing(sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                                uri=True,timeout=7)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        scheduled=[dict(r) for r in conn.execute("""
            SELECT h.email_id,h.sales_owner_user_id AS actor
              FROM personal_email_handoff_intents h
              JOIN email_outbox e ON e.id=h.email_id
              JOIN channel_accounts c ON c.id=h.mailbox_account_id
             WHERE h.state IN ('accepted','delivery_unknown','cancel_requested')
               AND e.status IN ('scheduled','sending')
               AND e.id=h.email_id
               AND e.sales_owner_user_id=h.sales_owner_user_id
               AND e.mailbox_account_id=h.mailbox_account_id
               AND e.approved_content_hash=h.approved_content_hash
               AND e.content_hash=h.approved_content_hash
               AND e.send_at_beijing=h.send_at_beijing
               AND e.transport_job_account_id=h.mailbox_account_id
               AND e.email_mcp_msgid=h.remote_msgid
               AND h.remote_msgid IS NOT NULL
               AND c.company_id='LANJING' AND c.channel='email'
               AND (c.address_normalized='iris@lanjingchemical.com'
                    OR (?=1 AND EXISTS(
                      SELECT 1 FROM mailbox_transport_profiles p
                       WHERE p.mailbox_account_id=h.mailbox_account_id
                         AND p.transport_key=?)))
             ORDER BY h.send_at_beijing,h.changed_at,h.email_id LIMIT ?""",
             (int(unified_ready),UNIFIED.ENDPOINT,n)).fetchall()]
        # Immediate sends use a separate immutable one-time ledger. Only
        # signed GET reconciliation is allowed here, including crash recovery.
        # Never POST an SMTP request or create a queue job from this poller.
        if (len(scheduled)>=n or
            not conn.execute("""SELECT 1 FROM sqlite_master WHERE type='table'
                AND name='personal_email_immediate_intents'""").fetchone()):
            return scheduled
        immediate=[dict(r,kind="immediate") for r in conn.execute("""
            SELECT h.email_id,h.sales_owner_user_id AS actor
              FROM personal_email_immediate_intents h
              JOIN email_outbox e ON e.id=h.email_id
              JOIN channel_accounts c ON c.id=h.mailbox_account_id
             WHERE h.state IN ('in_flight','needs_reconcile','settled')
               AND e.status IN ('approved','scheduled','sending')
               AND e.sales_owner_user_id=h.sales_owner_user_id
               AND e.mailbox_account_id=h.mailbox_account_id
               AND e.approved_content_hash=h.approved_content_hash
               AND e.content_hash=h.approved_content_hash
               AND c.company_id='LANJING' AND c.channel='email'
               AND (c.address_normalized='iris@lanjingchemical.com'
                    OR (?=1 AND EXISTS(
                      SELECT 1 FROM mailbox_transport_profiles p
                       WHERE p.mailbox_account_id=h.mailbox_account_id
                         AND p.transport_key=?)))
             ORDER BY h.changed_at,h.email_id LIMIT ?""",
             (int(unified_ready),UNIFIED.ENDPOINT,n-len(scheduled))).fetchall()]
        return scheduled+immediate

def scan_batch(database:Path,*,transport=None,receipt_key=None,limit=MAX_BATCH,
               budget_seconds=MAX_SECONDS,clock=time.monotonic):
    """Never enqueue or cancel. One verified signed GET per known handoff."""
    global _last
    if not enabled():
        return {"ok":False,"released":False,"checked":0,"changed":0,
                "no_outbound_dispatch":True}
    if not _batch_lock.acquire(blocking=False):
        return {"ok":False,"already_running":True,"checked":0,
                "no_outbound_dispatch":True}
    stats={"ok":True,"released":True,"checked":0,"changed":0,"failed":0,
           "no_outbound_dispatch":True}
    try:
        until=clock()+min(MAX_SECONDS,max(1,float(budget_seconds)))
        for item in candidates(database,limit=limit):
            if clock()>=until or not enabled():
                break
            stats["checked"]+=1
            try:
                if item.get("kind")=="immediate":
                    outcome=IMMEDIATE.reconcile(database,item["actor"],item["email_id"],
                        transport=transport,receipt_key=receipt_key)
                else:
                    outcome=DELIVERY.reconcile(database,item["actor"],item["email_id"],
                        transport=transport,receipt_key=receipt_key)
                if outcome.get("changed"):stats["changed"]+=1
                if not outcome.get("ok"):stats["failed"]+=1
            except Exception:
                stats["failed"]+=1
                # One broken receipt must not stop all other employees;
                # never retry SMTP or cancel after any exception.
        _last=dict(stats,started=True)
        return stats
    finally:_batch_lock.release()

def status():
    return {"enabled":enabled(),"running":bool(_thread and _thread.is_alive()),
            "max_batch":MAX_BATCH,"interval_seconds":INTERVAL_SECONDS,
            "last":dict(_last),"can_send":False,"can_cancel":False}

def _loop(database):
    import release_drain as DRAIN
    while not _stop.wait(INTERVAL_SECONDS):
        if not enabled():continue
        try:DRAIN.run("crm",scan_batch,database)
        except Exception:pass

def start(database:Path):
    global _thread
    if not enabled() or (_thread and _thread.is_alive()):return False
    _stop.clear()
    # Never execute a reconciliation immediately on service startup.
    _thread=threading.Thread(target=_loop,args=(Path(database),),
                             daemon=True,name="personal-receipt-only-m654")
    _thread.start()
    return True

def stop():
    _stop.set()
