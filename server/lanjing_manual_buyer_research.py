"""Owner-triggered procurement/supplier-partnership research for ANY contact.

This is a research-only signal and NEVER approves, queues or sends email.
The existing budgeted procurement worker remains the sole AI executor.
"""
from __future__ import annotations

from fastapi import HTTPException
from db import now_str

VERSION="named-or-generic-buyer-reresearch-v1"


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_manual_buyer_research(
        customer_id TEXT PRIMARY KEY REFERENCES customers(id),
        requested_by TEXT NOT NULL,
        contact_id TEXT,
        requested_at TEXT NOT NULL,
        last_requested_at TEXT NOT NULL,
        previous_research_attempts INTEGER NOT NULL DEFAULT 0,
        research_call_limit INTEGER NOT NULL DEFAULT 2,
        request_count INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL DEFAULT 'research',
        last_reason TEXT,
        updated_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS crm_manual_buyer_research_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        customer_id TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        requested_by TEXT NOT NULL,
        contact_id TEXT,
        action TEXT NOT NULL,
        detail TEXT NOT NULL
    )""")


def request(conn,owner,customer_id,*,contact_id=None):
    import multi_sales_formal_business as BUSINESS
    import lanjing_procurement_contact_research_service as PROCUREMENT
    import services as AUDIT
    BUSINESS._active_owner(conn,owner,customer_id)
    customer=conn.execute(
        "SELECT * FROM customers WHERE id=?",(customer_id,)).fetchone()
    if (not customer or customer["excluded"] or customer["merged_into"]):
        raise HTTPException(409,"客户已暂停或合并；不能自动发起新研究")
    if not str(customer["domain"] or "").strip():
        raise HTTPException(409,"请先核实企业官方网站与主体身份")
    if contact_id:
        contact=conn.execute(
            "SELECT id FROM contacts WHERE id=? AND customer_id=?",
            (contact_id,customer_id)).fetchone()
        if not contact:raise HTTPException(409,"联系人不属于该客户")
    ensure_schema(conn)
    PROCUREMENT.ensure_schema(conn)
    now=now_str()
    prior=conn.execute(
        "SELECT * FROM crm_manual_buyer_research WHERE customer_id=?",
        (customer_id,)).fetchone()
    research=conn.execute(
        "SELECT * FROM crm_procurement_research WHERE customer_id=?",
        (customer_id,)).fetchone()
    attempts=int(research["attempt_count"] or 0) if research else 0
    started_attempts=(int(prior["previous_research_attempts"] or 0)
                      if prior else 0)
    finished=bool(prior and research and (
        attempts-started_attempts>=int(prior["research_call_limit"] or 2)
        or (attempts>started_attempts and
            research["status"] in ("done","done_no_buyer","superseded"))))
    # Requests already active for the current owner are idempotent. A
    # second click cannot reset Provider budgets, research attempts,
    # daily call counts or resend any draft.
    if prior and prior["state"]=="research" and not finished:
        return {"ok":True,"changed":False,"research_requested":True,
                "state":"research","customer_id":customer_id,
                "requested_by":owner,
                "original_mail_unchanged":True,"email_sent":False,
                "provider_called":False}
    if (prior and prior["last_requested_at"][:10]==now[:10]):
        return {"ok":True,"changed":False,"research_requested":True,
                "state":prior["state"],"customer_id":customer_id,
                "requested_by":owner,
                "original_mail_unchanged":True,"email_sent":False,
                "provider_called":False}
    if research and research["status"]=="running":
        run_state="already_running"
    elif research:
        conn.execute(
            """UPDATE crm_procurement_research
               SET status='deferred',next_due_at=?,updated_at=?,version=?
               WHERE customer_id=?""",
            (now,now,PROCUREMENT.VERSION,customer_id))
        run_state="queued"
    else:
        conn.execute("""INSERT INTO crm_procurement_research
               (customer_id,version,status,attempt_count,next_due_at,
                created_at,updated_at)
               VALUES(?,?,'deferred',0,?,?,?)""",
               (customer_id,PROCUREMENT.VERSION,now,now,now))
        run_state="queued"
    if prior:
        conn.execute("""UPDATE crm_manual_buyer_research
            SET requested_by=?,contact_id=?,requested_at=?,
                last_requested_at=?,previous_research_attempts=?,
                request_count=request_count+1,state='research',
                last_reason=?,updated_at=? WHERE customer_id=?""",
            (owner,contact_id,now,now,attempts,run_state,now,customer_id))
    else:
        conn.execute("""INSERT INTO crm_manual_buyer_research(
            customer_id,requested_by,contact_id,requested_at,
            last_requested_at,previous_research_attempts,
            state,last_reason,updated_at)
            VALUES(?,?,?,?,?,?,'research',?,?)""",
            (customer_id,owner,contact_id,now,now,attempts,run_state,now))
    conn.execute("""INSERT INTO crm_manual_buyer_research_events(
        customer_id,occurred_at,requested_by,contact_id,action,detail)
        VALUES(?,?,?,?,'research_requested',?)""",
        (customer_id,now,owner,contact_id,
         "负责人手动重新研究采购/供应商合作联系人；原邮件线程、"
         "挂起、审批、排程、已发历史不受影响，使用原 AI 采购研究预算"))
    AUDIT.log_change(
        conn,"customers",customer_id,"manual_procurement_reresearch",
        None,"queued",actor=owner,
        reason="来源可为具名个人或通用邮箱；原邮件保持不变；只排队研究")
    return {"ok":True,"changed":True,"research_requested":True,
            "research_state":run_state,"customer_id":customer_id,
            "requested_by":owner,"state":"research",
            "original_mail_unchanged":True,"email_sent":False,
            "provider_called":False}


def snapshot(conn,customer_id):
    if not conn.execute("""SELECT 1 FROM sqlite_master
              WHERE type='table' AND name='crm_manual_buyer_research'"""
              ).fetchone():return None
    row=conn.execute(
        """SELECT requested_by,contact_id,requested_at,last_requested_at,
                  previous_research_attempts,research_call_limit,
                  request_count,state,last_reason
           FROM crm_manual_buyer_research WHERE customer_id=?""",
        (customer_id,)).fetchone()
    if not row:return None
    result=dict(row)
    worker=conn.execute(
        """SELECT status,attempt_count,next_due_at,updated_at
           FROM crm_procurement_research WHERE customer_id=?""",
        (customer_id,)).fetchone()
    from procurement_schedule_policy import worker_snapshot
    result["research_worker"]=worker_snapshot(conn,customer_id,worker)
    if worker and int(worker["attempt_count"] or 0)>int(
            result["previous_research_attempts"] or 0):
        result["state"]=(
            "findings_ready" if worker["status"]=="done" else
            "no_qualified_buyer" if worker["status"]=="done_no_buyer" else
            "retry_wait" if worker["status"] in ("retry","deferred") else
            "research")
    return result
