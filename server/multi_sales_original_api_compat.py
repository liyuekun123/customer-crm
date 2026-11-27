"""Original Alex CRM API response shapes with VERIFIED employee permissions.

No fork of web/index.html or web/app.js is allowed. This adapter gradually
provides their exact request/response contract using one company's business
registry but private source-bound email/WhatsApp records. Unadapted original
endpoints remain 404/405, never fallback to the unscoped Alex backend.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Any
from pydantic import BaseModel,Field,model_validator
from fastapi import HTTPException

import multi_sales_company_shared_read as COMPANY
import multi_sales_private_channels as PRIVATE
import multi_sales_original_views_m631 as WORKBENCH
import multi_sales_team_timeline_m686 as TEAM_TIMELINE
import communication_record_maintenance as COMM_MAINTENANCE
import multi_sales_formal_business as BUSINESS
import prospect_crm_research_transfer as PROSPECT_RESEARCH
import safe_customer_consolidation as SAFE_CONSOLIDATION
import services as AUDIT
from db import IdGen,now_str
from taxonomy import taxonomy


class OriginalContactCreate(BaseModel):
    name:str=Field(min_length=1,max_length=100)
    role:str|None=Field(default=None,max_length=120)
    email:str|None=Field(default=None,max_length=254)
    phone:str|None=Field(default=None,max_length=80)
    whatsapp:str|None=Field(default=None,max_length=80)
    notes:str|None=Field(default=None,max_length=2000)
    level:str|None=Field(default=None,max_length=24)
    is_primary:int=Field(default=0,ge=0,le=1)
    is_fallback:int=Field(default=0,ge=0,le=1)
    is_do_not_send:int=Field(default=0,ge=0,le=1)


class OriginalQuoteCreate(BaseModel):
    product_code:str|None=Field(default=None,max_length=80)
    product_name:str|None=Field(default=None,max_length=160)
    price:float|None=Field(default=None,gt=0,lt=100000000)
    currency:str=Field(default="USD",max_length=10)
    unit:str|None=Field(default=None,max_length=24)
    qty:str|None=Field(default=None,max_length=100)
    moq:str|None=Field(default=None,max_length=100)
    packing:str|None=Field(default=None,max_length=240)
    incoterm:str|None=Field(default=None,max_length=50)
    destination:str|None=Field(default=None,max_length=120)
    valid_until:str|None=Field(default=None,max_length=10)
    note:str|None=Field(default=None,max_length=1500)
    opportunity_id:str|None=Field(default=None,max_length=100)

    @model_validator(mode="after")
    def require_product(self):
        if not (self.product_code or self.product_name):
            raise ValueError("Product code or product name required")
        return self


def create_contact(database,uid,cid:str,payload:OriginalContactCreate):
    """Original form POST, full original contact fields, no email authorization."""
    import re
    def work(conn):
        BUSINESS._active_owner(conn,uid,cid)
        email=(payload.email or "").strip().lower()
        if email and not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",email):
            raise HTTPException(422,"Invalid contact email")
        contact_id=IdGen(conn,"contacts","CON").next()
        conn.execute("""INSERT INTO contacts(
            id,customer_id,name,role,email,phone,whatsapp,notes,level,
            is_primary,is_fallback,is_do_not_send)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",(contact_id,cid,payload.name.strip(),
                payload.role,email or None,payload.phone,payload.whatsapp,payload.notes,
                payload.level,payload.is_primary,payload.is_fallback,payload.is_do_not_send))
        AUDIT.log_change(conn,"contacts",contact_id,"name",None,payload.name.strip(),
                        reason="原版 CRM 员工新建本人客户联系人",actor=uid)
        return {"id":contact_id,"ok":True,"can_send":False}
    return BUSINESS._tx(database,work)


def create_quote(database,uid,cid:str,payload:OriginalQuoteCreate):
    """Original quote form, preserving the exact fields already in the table."""
    from datetime import date
    if payload.valid_until:
        try:date.fromisoformat(payload.valid_until)
        except ValueError as exc:raise HTTPException(422,"Invalid quote expiry date") from exc
    def work(conn):
        BUSINESS._active_owner(conn,uid,cid)
        if payload.opportunity_id:
            found=conn.execute("""SELECT 1 FROM sales_opportunities
                WHERE id=? AND customer_id=? LIMIT 1""",(payload.opportunity_id,cid)).fetchone()
            if not found:raise HTTPException(422,"Opportunity must belong to this customer")
        quote_id=IdGen(conn,"quotes","QUO").next()
        row=payload.model_dump()
        fields=list(row)
        conn.execute("INSERT INTO quotes(id,customer_id,"+",".join(fields)+
            ",created_at) VALUES("+",".join("?" for _ in range(len(fields)+3))+")",
            [quote_id,cid,*row.values(),now_str()])
        AUDIT.log_change(conn,"quotes",quote_id,"product_name",None,
            payload.product_name or payload.product_code or "",
            reason="原版 CRM 员工登记报价（仅台账，不外发）",actor=uid)
        return {"id":quote_id,"ok":True,"email_sent":False}
    return BUSINESS._tx(database,work)


def tax():
    return taxonomy()


def stats(conn:sqlite3.Connection,uid:str):
    COMPANY.verified_user(conn,uid)
    pred,args=PRIVATE.event_row(conn,uid,"e")
    inbound,iargs=PRIVATE.reply_event(conn,uid,"e")
    own,own_args=PRIVATE.email_row(conn,uid,"x","email_outbox")
    scalar=lambda sql,params=():conn.execute(sql,params).fetchone()[0]
    # The same scope/provenance rules as the employee notification panel.
    # The former hard-coded zero hid legitimate unread owner notifications.
    import multi_sales_original_views_m631 as VIEWS
    unread=VIEWS.notifications(conn,uid,limit=1)["counts"]["unread"]
    return {"customers":scalar("SELECT count(*) FROM customers"),
        "excluded":scalar("SELECT count(*) FROM customers WHERE excluded=1"),
        "events":scalar("SELECT count(*) FROM events e WHERE "+pred,args),
        "inbound":scalar("SELECT count(*) FROM events e WHERE "+inbound,iargs),
        "p1":{"open":scalar("SELECT count(*) FROM email_outbox x WHERE "+own+
            " AND x.needs_attention=1",own_args)},
        "notifications_unread":unread}


def customers(conn:sqlite3.Connection,uid:str,*,q:str="",priority:str="",
              stage:str="",excluded:str="all",order:str="priority",limit:int=500,offset:int=0):
    COMPANY.verified_user(conn,uid)
    if excluded not in ("all","0","1") or order not in (
          "priority","recent","name","country"):
        raise ValueError("Invalid original CRM filter")
    if len(q)>130 or len(stage)>40 or len(priority)>20:
        raise ValueError("Filter too long")
    pred,args=PRIVATE.event_row(conn,uid,"e",set_membership=True)
    reply,rargs=PRIVATE.reply_event(conn,uid,"e",set_membership=True)
    # Original CRM displays contact/timeline counts. Personal mail counts are
    # aggregated only from the current employee's verified mailbox provenance.
    source=""" FROM customers c LEFT JOIN crm_users u ON u.id=c.owner_user_id
            WHERE 1=1"""
    bind=[]
    if q:
        source+=" AND (c.id LIKE ? OR c.name LIKE ? OR c.aliases LIKE ? OR c.domain LIKE ?)"
        like="%"+q.strip()+"%";bind.extend([like]*4)
    if priority:source+=" AND c.priority=?";bind.append(priority)
    if stage:source+=" AND c.status=?";bind.append(stage)
    if excluded!="all":source+=" AND c.excluded=?";bind.append(int(excluded))
    orders={"priority":"c.priority ASC,c.name COLLATE NOCASE",
            "recent":"c.updated_at DESC,c.name COLLATE NOCASE",
            "name":"c.name COLLATE NOCASE",
            "country":"c.country COLLATE NOCASE,c.name COLLATE NOCASE"}
    total=conn.execute("SELECT count(*) "+source,bind).fetchone()[0]
    safe_limit=max(1,min(int(limit),500))
    rows=conn.execute("""SELECT c.id,c.name,c.country,c.region,c.domain,c.priority,
        c.status,c.excluded,c.exclude_reason,c.source_primary,c.owner_user_id,
        c.merged_into,c.updated_at,c.created_at,u.display_name AS owner_name """+source+
        " ORDER BY "+orders[order]+",c.id LIMIT ? OFFSET ?",(*bind,safe_limit,min(total,max(0,int(offset))))).fetchall()
    # Show real due work for one's OWN active customers. Company-wide browsing
    # must not expose another employee's assigned-task schedule or action.
    own_ids=[r["id"] for r in rows if r["owner_user_id"]==uid
             and not r["excluded"] and not r["merged_into"]]
    due_by_customer={}
    if own_ids:
        slots=",".join("?" for _ in own_ids)
        due_rows=conn.execute(
            """SELECT t.customer_id,MIN(t.due_date) AS next_due
               FROM tasks t WHERE t.customer_id IN ("""+slots+""")
                 AND t.due_date IS NOT NULL
                 AND date(t.due_date) IS NOT NULL
                 AND (t.assigned_user_id=? OR t.assigned_user_id IS NULL)
                 AND """+WORKBENCH.HUMAN_ACTION_WHERE+
                 " GROUP BY t.customer_id",
            (*own_ids,uid)).fetchall()
        due_by_customer={r["customer_id"]:r["next_due"] for r in due_rows}
        # The same source-verified reply-review tasks that are visible in
        # Today must also be visible as a next action in the owned customer
        # list. Never infer private mail merely from shared customer data.
        own_set=set(own_ids)
        for task in WORKBENCH._real_reply_tasks(conn,uid,limit=5000):
            cid=task["customer_id"]
            if cid not in own_set:continue
            due=task.get("due_date")
            if due and (not due_by_customer.get(cid) or
                        due<due_by_customer[cid]):
                due_by_customer[cid]=due
    today=datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    items=[]
    # Evaluate the exact mailbox-provenance predicates once per event in
    # the selected page, not two statements per customer. Missing groups
    # are zero; all existing authorization predicates remain unchanged.
    ids=[r["id"] for r in rows]
    def counts(predicate,params):
        if not ids:return {}
        slots=",".join("?" for _ in ids)
        return dict(conn.execute(
            "SELECT e.customer_id,count(*) FROM events e "
            "WHERE e.customer_id IN ("+slots+") AND "+predicate+
            " GROUP BY e.customer_id",(*ids,*params)))
    reply_counts=counts(reply,rargs)
    event_counts=counts(pred,args)
    for row in rows:
        item=dict(row)
        cid=item["id"]
        item["n_inbound_real"]=reply_counts.get(cid,0)
        item["n_events"]=event_counts.get(cid,0)
        due=due_by_customer.get(cid)
        item.update(owner=item.get("owner_name"),days_since_last=None,
                    need_followup=bool(due and due[:10]<=today),
                    next_due=due)
        items.append(item)
    return {"items":items,"total":total,"read_scope":"original_contract_employee_scoped"}


def customer(conn:sqlite3.Connection,uid:str,cid:str):
    data=COMPANY.customer_detail(conn,uid,cid)
    if data is None:return None
    c=dict(data["customer"])
    # The native employee CRM uses this compatibility projection, NOT the
    # legacy Alex queries.customer_card() route. Keep the new research
    # status visible on the exact same company detail screen for its owner.
    c["manual_buyer_research"]=data["relations"].get("manual_buyer_research")
    c["contact_recovery_jobs"]=data["relations"].get("contact_recovery_jobs",[])
    c["owner"]=c.get("owner_name")
    c["stage"]=c.get("status")
    c["n_inbound_real"]=sum(1 for e in data["relations"]["events"]
                            if e.get("channel")=="email" and e.get("direction")=="in")
    can_edit=(c.get("owner_user_id")==uid and not c.get("excluded")
              and not c.get("merged_into"))
    c["employee_policy"]={"can_edit_customer":bool(can_edit),
        "can_edit_contact":bool(can_edit),"can_edit_quote":bool(can_edit),
        "can_complete_manual_task":bool(can_edit),
        "can_send_email":False,"can_manage_email":bool(can_edit),
        "can_create_email_draft":bool(can_edit),
        "can_create_interaction":bool(can_edit),"can_create_opportunity":bool(can_edit),
        "can_run_worker":False,"can_verify_email":False,
        "can_remove_business_records":False}
    return {"customer":c,"contacts":data["relations"]["contacts"],
            "prospect_research_contacts":
                PROSPECT_RESEARCH.customer_pending_research_contacts(conn,cid),
            "linked_source_customers":
                SAFE_CONSOLIDATION.linked_sources(
                    conn,cid,c.get("owner_user_id")),
            "permissions":c["employee_policy"],
            "read_scope":"original_contract_employee_scoped"}


def timeline(conn:sqlite3.Connection,uid:str,cid:str):
    data=COMPANY.customer_detail(conn,uid,cid)
    if data is None:return None
    events=TEAM_TIMELINE.shared_timeline(conn,uid,cid,data["relations"]["events"])
    events=COMM_MAINTENANCE.attach_notes(conn,uid,events)
    return {"events":events,"tasks":data["relations"]["tasks"],
            "shared_email_count":sum(1 for e in events if e.get("shared_email_readonly")),
            "read_scope":"company_shared_archived_email_private_mailbox_operations"}


def quotes(conn:sqlite3.Connection,uid:str,*,customer_id:str=""):
    COMPANY.verified_user(conn,uid)
    sql="""SELECT q.*,c.name AS customer_name,c.country
        FROM quotes q JOIN customers c ON c.id=q.customer_id WHERE 1=1"""
    args=[]
    if customer_id:sql+=" AND q.customer_id=?";args.append(customer_id)
    data=[dict(row) for row in conn.execute(sql+
        " ORDER BY q.created_at DESC,q.id DESC LIMIT 300",args)]
    return {"total":len(data),"items":data,"by_product":[]}


def products(conn:sqlite3.Connection,uid:str,*,limit:int=600):
    COMPANY.verified_user(conn,uid)
    data=[dict(r) for r in conn.execute(
        "SELECT * FROM products ORDER BY category,code LIMIT ?",(max(1,min(limit,600)),))]
    cats=[dict(r) for r in conn.execute("""SELECT COALESCE(category,'未分类') category,
        count(*) n FROM products GROUP BY category ORDER BY category""")]
    return {"total":len(data),"items":data,"categories":cats}
