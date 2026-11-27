"""Original CRM forms, scoped to the signed employee's *own* customers.

No send/schedule/WA/worker operation lives here. Keep exactly the original
web/app.js API contract while checking authorization inside each transaction.
"""
from __future__ import annotations

import re
from datetime import date
from zoneinfo import ZoneInfo,ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import BaseModel,Field

import multi_sales_formal_business as BUSINESS
import services as AUDIT
from db import now_str
from taxonomy import STOP_DEVELOPMENT_REASONS


class CustomerFieldsIn(BaseModel):
    fields:dict[str,object]
    reason:str|None=Field(default=None,max_length=300)
    human_approval:bool=False


class ContactPatchIn(BaseModel):
    name:str|None=Field(default=None,max_length=100)
    role:str|None=Field(default=None,max_length=120)
    email:str|None=Field(default=None,max_length=254)
    phone:str|None=Field(default=None,max_length=80)
    whatsapp:str|None=Field(default=None,max_length=80)
    wechat:str|None=Field(default=None,max_length=80)
    notes:str|None=Field(default=None,max_length=2000)
    level:str|None=Field(default=None,max_length=24)
    is_primary:int|None=Field(default=None,ge=0,le=1)
    is_fallback:int|None=Field(default=None,ge=0,le=1)
    is_do_not_send:int|None=Field(default=None,ge=0,le=1)


class QuotePatchIn(BaseModel):
    product_code:str|None=Field(default=None,max_length=80)
    product_name:str|None=Field(default=None,max_length=160)
    price:float|None=Field(default=None,gt=0,lt=100000000)
    currency:str|None=Field(default=None,max_length=10)
    unit:str|None=Field(default=None,max_length=24)
    qty:str|None=Field(default=None,max_length=100)
    moq:str|None=Field(default=None,max_length=100)
    packing:str|None=Field(default=None,max_length=240)
    incoterm:str|None=Field(default=None,max_length=50)
    destination:str|None=Field(default=None,max_length=120)
    valid_until:str|None=Field(default=None,max_length=10)
    note:str|None=Field(default=None,max_length=1500)
    opportunity_id:str|None=Field(default=None,max_length=100)


class TaskPatchIn(BaseModel):
    status:str|None=None
    is_send:int|None=None


CUSTOMER_FIELDS=frozenset({"notes","country","region","tz","status","priority","stop_reason","stop_note"})
TERMINAL=frozenset({"不再开发","无效联系人","终止开发"})


def _update(conn,table,row_id,old,changes,uid,reason):
    changes={k:v for k,v in changes.items() if old.get(k)!=v}
    if not changes:return {"ok":True,"id":row_id,"changed":0}
    # Table names and column names originate exclusively from the fixed
    # Pydantic/whitelisted sets above, never from unvalidated JSON strings.
    timestamp=table in {"customers","tasks"}
    assignments=",".join(k+"=?" for k in changes)
    if timestamp:assignments+=",updated_at=?"
    conn.execute("UPDATE "+table+" SET "+assignments+" WHERE id=?",
        [*changes.values(),*([now_str()] if timestamp else []),row_id])
    AUDIT.log_changes(conn,table,row_id,old,changes,reason=reason,actor=uid)
    return {"ok":True,"id":row_id,"changed":len(changes)}


def customer_fields(database,uid,cid,payload:CustomerFieldsIn):
    values=payload.fields
    if not values or set(values)-CUSTOMER_FIELDS:
        raise HTTPException(422,"客户字段为空或包含不可修改项目")
    def work(conn):
        BUSINESS._active_owner(conn,uid,cid)
        old=dict(conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone())
        changes={}
        for key,value in values.items():
            if value is not None and not isinstance(value,str):
                raise HTTPException(422,"字段值类型不正确")
            clean=(value or "").strip()
            max_length=2000 if key=="stop_note" else 1500
            if len(clean)>max_length:raise HTTPException(422,"字段值过长")
            if key in {"country","status","priority"} and not clean:
                raise HTTPException(422,"国家、状态和优先级不能清空")
            changes[key]=clean or None
        if {"stop_reason","stop_note"} & set(changes):
            if old.get("status")!="不再开发":
                raise HTTPException(409,"只有已停止开发的客户才能维护停止开发记录")
            stop_reason=changes.get("stop_reason",old.get("stop_reason"))
            if stop_reason not in STOP_DEVELOPMENT_REASONS:
                raise HTTPException(422,"请选择有效的停止开发原因")
        if changes.get("tz"):
            try:ZoneInfo(changes["tz"])
            except (ZoneInfoNotFoundError,ValueError) as exc:
                raise HTTPException(422,"无效的时区") from exc
        if "country" in changes and changes["country"]!=old.get("country"):
            if "tz" not in changes:changes["tz"]=None
            if changes["country"] in {"俄罗斯","Russia","Russian Federation"} and not changes["tz"]:
                raise HTTPException(422,"俄罗斯客户必须明确设置所在地时区")
        if changes.get("status") in TERMINAL:
            # Closing a live customer changes worker state; cannot bypass
            # original OPEN_GUARD just because the user clicked a select.
            raise HTTPException(409,"客户关闭需完成原版终止开发门禁；本阶段未开放")
        return _update(conn,"customers",cid,old,changes,uid,
                       payload.reason or "员工在原版客户详情修改业务资料")
    return BUSINESS._tx(database,work)


def contact_patch(database,uid,cid,payload:ContactPatchIn):
    values=payload.model_dump(exclude_unset=True)
    if not values:raise HTTPException(422,"联系人修改内容为空")
    def work(conn):
        row=conn.execute("SELECT * FROM contacts WHERE id=?",(cid,)).fetchone()
        if not row:raise HTTPException(404,"联系人不存在")
        old=dict(row)
        BUSINESS._active_owner(conn,uid,old["customer_id"])
        changes={}
        for key,value in values.items():
            if isinstance(value,str):value=value.strip()
            if key=="email" and value:
                value=value.lower()
                if not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",value):
                    raise HTTPException(422,"无效联系人邮箱")
            if key=="name" and not value:
                raise HTTPException(422,"联系人姓名不能为空")
            changes[key]=value
        if changes.get("is_primary")==1:
            conn.execute("UPDATE contacts SET is_primary=0 WHERE customer_id=? AND id<>?",
                         (old["customer_id"],cid))
        if changes.get("is_fallback")==1:
            conn.execute("UPDATE contacts SET is_fallback=0 WHERE customer_id=? AND id<>?",
                         (old["customer_id"],cid))
        return _update(conn,"contacts",cid,old,changes,uid,"员工在原版客户详情编辑联系人")
    return BUSINESS._tx(database,work)


def quote_patch(database,uid,qid,payload:QuotePatchIn):
    changes=payload.model_dump(exclude_unset=True)
    if not changes:raise HTTPException(422,"报价修改内容为空")
    if changes.get("valid_until"):
        try:date.fromisoformat(changes["valid_until"])
        except ValueError as exc:raise HTTPException(422,"报价有效期格式错误") from exc
    def work(conn):
        record=conn.execute("SELECT * FROM quotes WHERE id=?",(qid,)).fetchone()
        if not record:raise HTTPException(404,"报价不存在")
        old=dict(record)
        BUSINESS._active_owner(conn,uid,old["customer_id"])
        if changes.get("opportunity_id") and not conn.execute("""SELECT 1 FROM
             sales_opportunities WHERE id=? AND customer_id=?""",
             (changes["opportunity_id"],old["customer_id"])).fetchone():
            raise HTTPException(409,"报价关联商机不属于当前客户")
        return _update(conn,"quotes",qid,old,changes,uid,"员工在原版 CRM 编辑本人报价")
    return BUSINESS._tx(database,work)


def task_patch(database,uid,tid,payload:TaskPatchIn):
    if payload.model_dump(exclude_unset=True)!={"status":"done"}:
        raise HTTPException(403,"仅允许人工任务完成；其他状态须使用原工作流")
    def work(conn):
        record=conn.execute("SELECT * FROM tasks WHERE id=?",(tid,)).fetchone()
        if not record:raise HTTPException(404,"任务不存在")
        old=dict(record)
        BUSINESS._active_owner(conn,uid,old["customer_id"])
        if old["status"]!="open" or old["assigned_user_id"] not in (None,uid):
            raise HTTPException(403,"只能完成本人开放任务")
        if old["is_send"] or old["outbound_account_id"] or old["worker_state"] not in (None,"manual_only"):
            raise HTTPException(403,"自动发送和 Worker 任务只能走审批工作流")
        for field in ("event_id","source_event_id","sent_event_id"):
            linked=old.get(field)
            if linked and conn.execute("""SELECT 1 FROM events WHERE id=?
                 AND channel IN ('email','wa','whatsapp')""",(linked,)).fetchone():
                raise HTTPException(403,"通信任务不可通过普通完成入口处理")
        result=_update(conn,"tasks",tid,old,{"status":"done","done_at":now_str()},
                       uid,"员工在原版界面完成人工任务")
        result["automatic_send"]=False
        return result
    return BUSINESS._tx(database,work)
