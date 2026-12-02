"""M6-26 narrowly scoped employee CRM writes; no email or WhatsApp actions.

The caller supplies an already VERIFIED signed actor from the formal gateway.
Every mutation uses the same company DB transaction with fixed customer owner
checks and a field-level audit. No arbitrary SQL or cross-employee writes.
"""
from __future__ import annotations
import re
import sqlite3
import time
import sqlite_connection_policy as SQLITE
import datetime as dt
import hashlib
import secrets
from contextlib import closing
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel,Field

import customer_intake as INTAKE
import services as AUDIT
from taxonomy import STOP_DEVELOPMENT_REASONS
from db import IdGen,now_str
from crm_business_repository import BusinessRepository


class CustomerEdit(BaseModel):
    notes:str|None=None
    country:str|None=None
    region:str|None=None
    stop_reason:str|None=Field(default=None,max_length=80)
    stop_note:str|None=Field(default=None,max_length=2000)


class ContactCreate(BaseModel):
    name:str=Field(min_length=1,max_length=100)
    email:str|None=Field(default=None,max_length=254)
    role:str|None=Field(default=None,max_length=120)
    phone:str|None=Field(default=None,max_length=80)


class QuoteCreate(BaseModel):
    product_name:str=Field(min_length=1,max_length=160)
    product_code:str|None=Field(default=None,max_length=80)
    price:float=Field(gt=0,lt=100000000)
    currency:str=Field(default="USD",max_length=10)
    incoterm:str|None=Field(default=None,max_length=50)
    qty:str|None=Field(default=None,max_length=100)
    note:str|None=Field(default=None,max_length=1500)


class TaskCreate(BaseModel):
    action:str=Field(min_length=1,max_length=240)
    due_date:str=Field(min_length=10,max_length=10)
    note:str|None=Field(default=None,max_length=1500)
    priority:str|None=Field(default=None,max_length=40)


class TaskReschedule(BaseModel):
    due_date:str=Field(min_length=10,max_length=10)
    note:str|None=Field(default=None,max_length=1500)


def _active_owner(conn, uid, customer_id,*,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Owner connection mismatch")
    raw=repository.user(uid) if repository else None
    user=(raw[1],raw[2]) if raw else None
    if repository is None:user=conn.execute("SELECT role,status FROM crm_users WHERE id=?",(uid,)).fetchone()
    if not user or user[0] not in ("sales","admin") or user[1]!="active":
        raise HTTPException(403,"正式员工身份未激活")
    row=repository.owner(customer_id) if repository else conn.execute("SELECT owner_user_id FROM customers WHERE id=?",(customer_id,)).fetchone()
    if not row:
        raise HTTPException(404,"客户不存在")
    if row[0]!=uid:
        raise HTTPException(403,"此客户归属其他员工；可查看但不可修改")


def _tx(database:Path,work,*,lock_wait=10):
    # Only the initial reservation may be retried. Once business work begins
    # it is executed exactly once; never replay a body or ambiguous commit.
    deadline=time.monotonic()+lock_wait
    with closing(SQLITE.open_connection(database,mode="rw",timeout=min(2,lock_wait),rows=True,foreign_keys=True)) as conn:
        while True:
            try:
                SQLITE.begin_write(conn)
                break
            except sqlite3.OperationalError as exc:
                if not SQLITE.is_lock_conflict(exc) or conn.in_transaction:
                    raise
                if time.monotonic()>=deadline:
                    raise HTTPException(503,"数据库正在处理其他任务，未保存本次修改，请稍后重试",
                                        headers={"Retry-After":"3"}) from exc
                time.sleep(min(0.15,max(0,deadline-time.monotonic())))
        try:
            result=work(conn)
            conn.commit()
            return result
        except Exception as exc:
            conn.rollback()
            if SQLITE.is_lock_conflict(exc):
                raise HTTPException(503,"数据库繁忙，本次修改未完成，请刷新后重试",
                                    headers={"Retry-After":"3"}) from exc
            raise

def quick_customer(database:Path,uid:str,payload:INTAKE.Lead):
    def work(conn):
        user=conn.execute("SELECT status,role FROM crm_users WHERE id=?",(uid,)).fetchone()
        if (not user or user["status"]!="active"
                or user["role"] not in ("sales","admin")):
            raise HTTPException(403,"员工身份无效")
        values=INTAKE.cleaned(payload)
        return INTAKE.submit(conn,values,owner=uid,source="employee_manual_quick",
                             idempotency=payload.idempotency_key,direct=bool(values["name"]))
    return _tx(database,work)


def issue_agent_token(database:Path,uid:str,payload:INTAKE.TokenInput):
    """Issue a self-owned external intake token; never grants CRM/send rights."""
    def work(conn):
        user=conn.execute("SELECT status,role FROM crm_users WHERE id=?",(uid,)).fetchone()
        if not user or user[0]!="active" or user[1] not in ("sales","admin"):
            raise HTTPException(403,"员工身份无效")
        if (not payload.label.strip() or len(payload.label)>80 or
                payload.permission not in ("submit","direct")):
            raise HTTPException(422,"Token 名称或权限不合法")
        if not 1<=payload.valid_days<=365:
            raise HTTPException(422,"Token 有效期不合法")
        table=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='crm_integration_tokens'").fetchone()
        if not table:
            raise HTTPException(503,"客户接入 Token 表尚未初始化")
        raw="ljint_"+secrets.token_urlsafe(36)
        tid="tok_"+secrets.token_hex(10)
        expiry=(dt.datetime.now()+dt.timedelta(days=payload.valid_days)).strftime("%Y-%m-%d %H:%M:%S")
        conn.execute("""INSERT INTO crm_integration_tokens(
            id,owner_user_id,label,token_hash,permission,daily_limit,created_at,expires_at)
            VALUES(?,?,?,?,?,?,?,?)""",
            (tid,uid,payload.label.strip(),hashlib.sha256(raw.encode()).hexdigest(),
             payload.permission,0,now_str(),expiry))
        return {"id":tid,"token":raw,"permission":payload.permission,"expires_at":expiry}
    return _tx(database,work)


def revoke_agent_token(database:Path,uid:str,token_id:str):
    """Revoke only the caller's own integration token; never reveals it."""
    def work(conn):
        user=conn.execute("SELECT status,role FROM crm_users WHERE id=?",(uid,)).fetchone()
        if not user or user[0]!="active" or user[1] not in ("sales","admin"):
            raise HTTPException(403,"员工身份无效")
        row=conn.execute("""SELECT id,revoked_at FROM crm_integration_tokens
            WHERE id=? AND owner_user_id=?""",(token_id,uid)).fetchone()
        if not row or row["revoked_at"]:
            raise HTTPException(404,"Token 不存在或已失效")
        revoked=now_str()
        conn.execute("""UPDATE crm_integration_tokens SET revoked_at=?
            WHERE id=? AND owner_user_id=? AND revoked_at IS NULL""",
            (revoked,token_id,uid))
        AUDIT.log_change(conn,"crm_integration_tokens",token_id,
            "revoked_at",None,revoked,
            reason="员工撤销本人外部 Agent Token",actor=uid)
        return {"ok":True,"token_id":token_id,"revoked":True}
    return _tx(database,work)


def edit_customer_in_tx(store,uid,customer_id,payload):
    store.active_owner(uid,customer_id,update=True)
    values={k:str(v).strip() for k,v in payload.model_dump(exclude_unset=True).items() if v is not None}
    if not values or any(len(v)>4000 for v in values.values()):
        raise HTTPException(422,"可编辑内容为空或过长")
    old=store.customer_edit_fields(customer_id)
    if {"stop_reason","stop_note"} & set(values):
        if old.get("status")!="不再开发":
            raise HTTPException(409,"只有已停止开发的客户才能维护停止开发记录")
        stop_reason=values.get("stop_reason",old.get("stop_reason"))
        if stop_reason not in STOP_DEVELOPMENT_REASONS:
            raise HTTPException(422,"请选择有效的停止开发原因")
    changes={key:value for key,value in values.items() if (old[key] or "")!=value}
    if not changes:return {"ok":True,"changed":0,"customer_id":customer_id}
    if store.edit_customer(customer_id,uid,changes,now_str())!=1:
        raise HTTPException(409,"客户归属已变化")
    for k,v in changes.items():
        store.audit("customers",customer_id,k,old[k],v,reason="员工本人客户资料维护",actor=uid)
    return {"ok":True,"changed":len(changes),"customer_id":customer_id}


def edit_customer(database:Path,uid:str,customer_id:str,payload:CustomerEdit):
    return _tx(database,lambda c:edit_customer_in_tx(BusinessRepository(c),uid,customer_id,payload))


def add_contact_in_tx(store,uid,customer_id,payload):
    store.active_owner(uid,customer_id)
    name=payload.name.strip()
    if not name:raise HTTPException(422,"联系人姓名必填")
    email=(payload.email or "").strip().lower()
    if email and not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",email):
        raise HTTPException(422,"联系邮箱格式不正确")
    cid=store.next_id("contacts")
    store.insert("contacts",dict(id=cid,customer_id=customer_id,name=name,email=email or None,role=payload.role,phone=payload.phone))
    store.audit("contacts",cid,"name",None,name,reason="员工添加客户联系人",actor=uid)
    return {"ok":True,"id":cid,"customer_id":customer_id,"can_send":False}


def add_contact(database:Path,uid:str,customer_id:str,payload:ContactCreate):
    return _tx(database,lambda c:add_contact_in_tx(BusinessRepository(c),uid,customer_id,payload))


def add_quote_in_tx(store,uid,customer_id,payload):
    store.active_owner(uid,customer_id)
    if not payload.product_name.strip():raise HTTPException(422,"报价产品不能为空")
    qid=store.next_id("quotes")
    vals=dict(product_name=payload.product_name.strip(),product_code=payload.product_code,
              price=payload.price,currency=payload.currency,incoterm=payload.incoterm,qty=payload.qty,note=payload.note)
    store.insert("quotes",dict(id=qid,customer_id=customer_id,**vals,created_at=now_str()))
    store.audit("quotes",qid,"product_name",None,vals["product_name"],reason="员工登记报价台账（未发送）",actor=uid)
    return {"ok":True,"id":qid,"customer_id":customer_id,"email_sent":False}


def add_quote(database:Path,uid:str,customer_id:str,payload:QuoteCreate):
    return _tx(database,lambda c:add_quote_in_tx(BusinessRepository(c),uid,customer_id,payload))


def add_task_in_tx(store,uid,customer_id,payload):
    store.active_owner(uid,customer_id)
    import datetime
    try:datetime.date.fromisoformat(payload.due_date)
    except ValueError as exc:raise HTTPException(422,"任务日期必须为 YYYY-MM-DD") from exc
    if not payload.action.strip():raise HTTPException(422,"下一动作不能为空")
    tid=store.next_id("tasks")
    now=now_str()
    store.insert("tasks",dict(id=tid,customer_id=customer_id,action=payload.action.strip(),
        due_date=payload.due_date,priority=payload.priority,note=payload.note,
        kind="action",status="open",created_at=now,updated_at=now,is_send=0,
        assigned_user_id=uid,created_by_user_id=uid,worker_state="manual_only"))
    store.audit("tasks",tid,"action",None,payload.action.strip(),
        reason="员工新建人工跟进任务",actor=uid)
    return {"ok":True,"id":tid,"customer_id":customer_id,"auto_send":False}


def add_task(database:Path,uid:str,customer_id:str,payload:TaskCreate):
    return _tx(database,lambda c:add_task_in_tx(BusinessRepository(c),uid,customer_id,payload))


def _owned_task(store,uid,task_id):
    # PostgreSQL locks parent before task, matching the ownership-transfer
    # ordering. Re-read the task after locking and reject reassignment.
    pg=store.dialect=="postgresql"
    if pg:store.actor(uid,write=True)
    task=store.task_for_update(task_id,lock=not pg)
    if not task:raise HTTPException(404,"任务不存在")
    store.active_owner(uid,task[0])
    if pg:
        current=store.task_for_update(task_id)
        if not current or current[0]!=task[0]:
            raise HTTPException(409,"任务归属已变化")
        task=current
    return task


def complete_task_in_tx(store,uid,task_id):
    # Keep legacy SQLite completion semantics. PG RLS permits manual tasks
    # only; outbound/worker state is not yet ported.
    task=_owned_task(store,uid,task_id)
    if task[2] not in (None,uid):raise HTTPException(403,"该任务指派给其他员工")
    if task[1]!="open":raise HTTPException(409,"任务不处于待完成状态")
    if store.complete_task(task_id,now_str(),now_str())!=1:raise HTTPException(409,"任务状态已变化")
    store.audit("tasks",task_id,"status","open","done",reason="员工手动完成任务",actor=uid)
    return {"ok":True,"id":task_id,"status":"done"}


def complete_task(database:Path,uid:str,task_id:str):
    return _tx(database,lambda c:complete_task_in_tx(BusinessRepository(c),uid,task_id))


def _validate_task_date(payload):
    import datetime
    try:
        if datetime.date.fromisoformat(payload.due_date).isoformat()!=payload.due_date:raise ValueError("bad date")
    except ValueError as exc:raise HTTPException(422,"任务日期应为 YYYY-MM-DD") from exc


def reschedule_task_in_tx(store,uid,task_id,payload):
    _validate_task_date(payload)
    task=_owned_task(store,uid,task_id)
    if task[2] not in (None,uid) or task[1]!="open":raise HTTPException(403,"只能修改本人开放任务")
    if task[5] or task[6]!="manual_only":raise HTTPException(403,"自动发信任务必须走原审批/排程系统")
    changes={"due_date":payload.due_date}
    if payload.note is not None:changes["note"]=payload.note.strip()
    old={"due_date":task[3],"note":task[4]}
    changes={k:v for k,v in changes.items() if (old.get(k) or "")!=v}
    if changes:
        store.reschedule_task(task_id,changes,now_str())
        for k,v in changes.items():
            store.audit("tasks",task_id,k,old[k],v,reason="员工重新安排人工任务",actor=uid)
    return {"ok":True,"id":task_id,"changed":bool(changes),"auto_send":False}


def reschedule_task(database:Path,uid:str,task_id:str,payload:TaskReschedule):
    _validate_task_date(payload)
    return _tx(database,lambda c:reschedule_task_in_tx(BusinessRepository(c),uid,task_id,payload))
