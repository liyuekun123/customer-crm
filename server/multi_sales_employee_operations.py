"""M6-30 practical employee workbench over the ORIGINAL company CRM tables.

Business directory and prospect facts are shared; tasks are owned/assigned;
private message notifications require an employee-bound mailbox. All queries
are bounded, read-only and reuse the signed, active CRM identity.
"""
from __future__ import annotations
import sqlite3
from datetime import date

import multi_sales_private_channels as PRIVATE


def _verify(conn:sqlite3.Connection,uid:str):
    record=conn.execute("SELECT status,role FROM crm_users WHERE id=?",(uid,)).fetchone()
    if not record or record[0]!="active" or record[1] not in ("sales","admin"):
        raise PermissionError("Active signed employee required")


TASK_SCOPE="""FROM tasks t JOIN customers c ON c.id=t.customer_id
    WHERE c.owner_user_id=? AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)"""


def tasks(conn:sqlite3.Connection,uid:str,*,limit:int=80,offset:int=0,
          status:str="open"):
    _verify(conn,uid)
    if status not in ("open","done","all"):
        raise ValueError("Unknown task status")
    limit=max(1,min(int(limit),100));offset=max(0,min(int(offset),100000))
    where=TASK_SCOPE+(" AND t.status=?" if status!="all" else "")
    bindings=(uid,uid,status) if status!="all" else (uid,uid)
    sql="""SELECT t.id,t.customer_id,c.name AS customer_name,
        t.action,t.due_date,t.status,t.priority,t.note,t.kind,
        t.is_send,t.worker_state,t.assigned_user_id,t.updated_at """+where
    items=[dict(r) for r in conn.execute(sql+
        " ORDER BY CASE WHEN t.status='open' THEN 0 ELSE 1 END, "
        "t.due_date ASC,t.id DESC LIMIT ? OFFSET ?",(*bindings,limit,offset))]
    total=conn.execute("SELECT count(*) "+where,bindings).fetchone()[0]
    return {"ok":True,"scope":"my_customer_tasks","total":total,"items":items,
            "status":status,"can_complete_own_task":True,"can_reschedule_own_task":True}


def prospects(conn:sqlite3.Connection,uid:str,*,limit:int=50,offset:int=0,
              status:str="all",q:str=""):
    _verify(conn,uid)
    allowed={"all","discovered","on_hold","promoted_to_crm","rejected"}
    if status not in allowed:raise ValueError("Invalid prospect state")
    limit=max(1,min(int(limit),100));offset=max(0,min(int(offset),100000))
    if len(q)>120:raise ValueError("Search term too long")
    parts=["1=1"];args=[]
    if status!="all":parts.append("p.discovery_status=?");args.append(status)
    if q.strip():
        parts.append("(p.company_name LIKE ? OR p.domain LIKE ? OR p.country LIKE ?)")
        value="%"+q.strip().replace("%","\\%").replace("_","\\_")+"%"
        args.extend((value,)*3)
    where=" AND ".join(parts)
    source=" FROM prospect_candidates p WHERE "+where
    query="""SELECT p.id,p.company_name,p.country,p.domain,p.website,
       p.buyer_fit,p.review_priority,p.review_tier,p.discovery_status,
       p.hold_reason,p.contact_research_status,p.crm_customer_id,
       p.total_score,p.updated_at """+source
    rows=[dict(row) for row in conn.execute(query+
        " ORDER BY CASE p.discovery_status WHEN 'discovered' THEN 0 "
        "WHEN 'on_hold' THEN 1 ELSE 2 END,p.updated_at DESC,p.id DESC LIMIT ? OFFSET ?",
        (*args,limit,offset))]
    total=conn.execute("SELECT count(*) "+source,args).fetchone()[0]
    return {"ok":True,"scope":"company_shared_prospect_facts","total":total,
            "items":rows,"status":status,"research_started":False,
            "can_promote":False,"can_send":False}


def notifications(conn:sqlite3.Connection,uid:str,*,limit:int=60,offset:int=0):
    _verify(conn,uid)
    limit=max(1,min(int(limit),100));offset=max(0,min(int(offset),100000))
    private,params=PRIVATE.email_row(conn,uid,"o","email_outbox")
    bounces,bparams=PRIVATE.email_row(conn,uid,"b","email_bounces")
    # A notification is private unless its ordinary non-channel business
    # record belongs to the employee's customer. Missing attribution isn't
    # an invitation to read global admin alerts or Alex's old notifications.
    where=("""(n.outbox_id IS NOT NULL AND EXISTS(
        SELECT 1 FROM email_outbox o WHERE o.id=n.outbox_id AND """+private+
        """)) OR (n.bounce_id IS NOT NULL AND EXISTS(
        SELECT 1 FROM email_bounces b WHERE b.id=n.bounce_id AND """+bounces+
        """)) OR (n.outbox_id IS NULL AND n.bounce_id IS NULL AND
        n.customer_id IS NOT NULL AND EXISTS (
        SELECT 1 FROM customers c WHERE c.id=n.customer_id AND c.owner_user_id=?))""")
    args=[*params,*bparams,uid]
    source=" FROM crm_notifications n WHERE ("+where+")"
    cols="""SELECT n.id,n.kind,n.severity,n.title,n.body,n.customer_id,
             n.created_at,n.last_occurred_at,n.occurrence_count,
             n.is_read,n.is_resolved """
    items=[dict(r) for r in conn.execute(cols+source+
        " ORDER BY n.last_occurred_at DESC,n.id DESC LIMIT ? OFFSET ?",
        (*args,limit,offset))]
    total=conn.execute("SELECT count(*) "+source,args).fetchone()[0]
    return {"ok":True,"scope":"my_channel_and_customer_notifications",
            "total":total,"items":items,"read_only":True}


def dashboard(conn:sqlite3.Connection,uid:str):
    _verify(conn,uid)
    count=lambda query,args=():conn.execute(query,args).fetchone()[0]
    d={"company_customers":count("SELECT count(*) FROM customers"),
       "my_customers":count("SELECT count(*) FROM customers WHERE owner_user_id=?",(uid,)),
       "company_prospects":count("SELECT count(*) FROM prospect_candidates"),
       "my_open_tasks":count("SELECT count(*) "+TASK_SCOPE+" AND t.status='open'",(uid,uid)),
       "my_overdue_tasks":count("SELECT count(*) "+TASK_SCOPE+
           " AND t.status='open' AND t.due_date<?",(uid,uid,date.today().isoformat())),
       "my_quotes":count("SELECT count(*) FROM quotes q JOIN customers c ON c.id=q.customer_id WHERE c.owner_user_id=?",(uid,)),
       "company_quotes":count("SELECT count(*) FROM quotes"),
       "my_contacts":count("SELECT count(*) FROM contacts x JOIN customers c ON c.id=x.customer_id WHERE c.owner_user_id=?",(uid,))}
    return {"ok":True,"scope":"company_business_and_personal_work",
            "stats":d,"email_and_whatsapp_are_private":True}
