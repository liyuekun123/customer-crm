"""Original Alex customer detail follow-up panels under signed employee scope.

Company's customers, quotes, and opportunities are shared. Each employee's
mailbox, P1 mail risk, transport and communication content is private.
"""
from __future__ import annotations

import json
import sqlite3

from fastapi import HTTPException

import multi_sales_original_views_m631 as VIEWS
import multi_sales_private_channels as PRIVATE
import multi_sales_original_restricted_m637 as RESTRICTED
import multi_sales_personal_release_m672 as PERSONAL_RELEASE
import opportunity_service as OPPORTUNITY


def _customer(conn,uid,cid):
    VIEWS._verified(conn,uid)
    row=conn.execute("SELECT id,owner_user_id,excluded,merged_into FROM customers WHERE id=?",
                     (cid,)).fetchone()
    if not row:raise HTTPException(404,"Customer not found")
    return dict(row)


def mail_for_customer(conn,uid,cid,*,active_only=True):
    _customer(conn,uid,cid)
    pred,args=PRIVATE.email_row(conn,uid,"e","email_outbox")
    live=(" AND e.status IN ('draft','awaiting_approval','approved','scheduled',"
          "'sending','delivery_unconfirmed','failed')") if active_only else ""
    rows=conn.execute("""SELECT e.* FROM email_outbox e WHERE e.customer_id=? AND """+
        pred+live+" ORDER BY e.updated_at DESC,e.id DESC LIMIT 150",(cid,*args)).fetchall()
    items=[]
    for row in rows:
        d=dict(row)
        for col,key,empty in (("attachments_json","attachments",[]),
                              ("bounced_recipients_json","bounced_recipients",[]),
                              ("recipient_results_json","recipient_results",[])):
            try:d[key]=json.loads(d.get(col) or json.dumps(empty))
            except (TypeError,ValueError):d[key]=empty
        d["send_available"]=False
        d["schedule_available"]=False
        d["personal_email"]=bool(d.get("mailbox_account_id"))
        if d["personal_email"]:
            release=PERSONAL_RELEASE.inspect(conn,uid,d["mailbox_account_id"])
            has_handoffs=bool(conn.execute("""SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='personal_email_handoff_intents'""").fetchone())
            intent=(conn.execute("""SELECT state FROM personal_email_handoff_intents
                WHERE email_id=? AND sales_owner_user_id=?""",(d["id"],uid)).fetchone()
                if has_handoffs else None)
            d["personal_handoff_state"]=intent[0] if intent else None
            d["approval_available"]=bool(release["approval_available"]
                and not intent and d.get("status") in ("draft","awaiting_approval"))
            d["schedule_available"]=bool(release["schedule_available"]
                and not intent and d.get("status")=="approved"
                and d.get("approval_status")=="approved")
            d["cancel_available"]=bool(release["cancel_reconcile_available"]
                and intent and intent[0]=="accepted" and d.get("status")=="scheduled")
            d["approval_block_reason"]=release["approval_block_reason"]
            d["schedule_block_reason"]=release["schedule_block_reason"]
        else:
            d["approval_available"]=False
            d["schedule_available"]=False
            d["cancel_available"]=False
            d["personal_handoff_state"]=None
        items.append(d)
    return {"items":items,"total":len(items),
            "scope":"signed_employee_mailbox_only","email_send_enabled":False}


def customer_p1(conn,uid,cid):
    _customer(conn,uid,cid)
    result=RESTRICTED.p1_history(conn,uid,source_kind="email",limit=300)
    items=[r for r in result["items"] if r["customer_id"]==cid]
    return {"items":items,"total":len(items),"scope":"signed_employee_mailbox_only"}


def changes(conn,uid,cid):
    _customer(conn,uid,cid)
    # Only business master records can be shared. Never return change_log for
    # personal email/outbox/inbound, WA, credentials or generic task notes.
    allowed={"customers":frozenset(("name","country","region","tz",
          "status","priority","notes","domain","customer_type","excluded")),
       "contacts":frozenset(("name","role","level","is_primary","is_fallback",
          "is_do_not_send","email_status","verify_result")),
       "quotes":frozenset(("product_code","product_name","price","currency",
          "qty","incoterm","destination","valid_until"))}
    rows=conn.execute("""SELECT h.entity,h.entity_id,h.field,h.old_value,
             h.new_value,h.changed_at FROM change_log h
        WHERE (h.entity='customers' AND h.entity_id=?)
          OR (h.entity='contacts' AND EXISTS
              (SELECT 1 FROM contacts ct WHERE ct.id=h.entity_id AND ct.customer_id=?))
          OR (h.entity='quotes' AND EXISTS
              (SELECT 1 FROM quotes qt WHERE qt.id=h.entity_id AND qt.customer_id=?))
        ORDER BY h.changed_at DESC,h.id DESC LIMIT 280""",(cid,cid,cid)).fetchall()
    items=[]
    for row in rows:
        obj=dict(row)
        if obj["field"] not in allowed.get(obj["entity"],frozenset()):continue
        items.append(obj)
        if len(items)>=100:break
    return {"items":items,"total":len(items),"scope":"company_master_data_only"}


def opportunity_cards(conn,uid,cid):
    customer=_customer(conn,uid,cid)
    can_edit=customer["owner_user_id"]==uid and not customer["merged_into"]
    rows=conn.execute("""SELECT * FROM sales_opportunities
         WHERE customer_id=? ORDER BY updated_at DESC,id LIMIT 80""",(cid,)).fetchall()
    items=[]
    for row in rows:
        obj=dict(row)
        try:codes=json.loads(obj.pop("product_codes_json") or "[]")
        except (ValueError,TypeError):codes=[]
        obj["product_codes"]=codes if isinstance(codes,list) else []
        obj["stage_label"]=OPPORTUNITY.STAGE_LABELS.get(
            obj.get("stage"),obj.get("stage") or "未分类")
        obj["is_closed"]=obj.get("stage") in OPPORTUNITY.CLOSED_STAGES
        obj["next_best_action"]={"label":obj.get("next_action") or "待明确下一步",
             "blocked":bool(obj.get("blocker")),"reason":obj.get("blocker") or ""}
        # Open tasks could contain another employee's mail draft or WhatsApp
        # discussions. Only expose explicitly scoped manual business tasks.
        obj["open_tasks"]=[dict(t) for t in conn.execute("""SELECT id,action,
            priority,due_date FROM tasks WHERE customer_id=? AND opportunity_id=?
            AND status='open' AND COALESCE(is_send,0)=0
            AND outbound_account_id IS NULL AND assigned_user_id=?
            AND COALESCE(worker_state,'manual_only')='manual_only'
            ORDER BY due_date,id LIMIT 20""",(cid,obj["id"],uid))]
        # Sample logistics are shared customer business records, not private
        # mail. The old employee adapter hard-coded an empty array, making
        # the original shipped/delivered/feedback controls impossible to use.
        obj["samples"]=[dict(x) for x in conn.execute(
            """SELECT * FROM opportunity_samples
                 WHERE opportunity_id=? AND customer_id=?
                 ORDER BY created_at,id LIMIT 120""",
            (obj["id"],cid))]
        obj["source_candidate"]=None
        obj["employee_can_edit"]=can_edit
        items.append(obj)
    return {"items":items,"total":len(items),
            "read_only":not can_edit,
            "scope":"shared_opportunities_private_tasks"}
