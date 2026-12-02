"""One origin-safe manual interaction contract for the original CRM.

Manual notes are not IMAP receipts, SMTP deliveries, matched WhatsApp
communications, website intake, or source-verified buyer replies.  They may
inform a human's follow-up but can never assert customer 'replied/sent' or
influence automatic cadence, approval, AI, opportunities, or commercial
inferences as if they were authenticated transport evidence.
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, ValidationError

from db import IdGen,now_str
import search as INDEX
import services as AUDIT

PRIVATE_CHANNELS=frozenset(("email","whatsapp","web_form"))
CHANNELS=frozenset(("email","whatsapp","phone","linkedin","web_form","wechat","other"))
VALID_INTENTS=frozenset(("","其他","报价","索样","要资料","技术交流","转介"))
SENSITIVE_TYPES=frozenset((
    "客户回复","首轮开发","跟进","询价","报价","寄样","资料发送",
    "退信","自动回复","转介",
))
PREFIX_PRIVATE="signed_manual_private:"
PREFIX_PUBLIC="signed_manual_public:"


class ManualEventIn(BaseModel):
    channel:str=Field(max_length=24)
    direction:Literal["in","out"]
    event_type:str|None=Field(default=None,max_length=40)
    occurred_at_bj:str|None=Field(default=None,max_length=32)
    occurred_at_local:str|None=Field(default=None,max_length=32)
    subject:str|None=Field(default=None,max_length=400)
    body:str|None=Field(default=None,max_length=20000)
    summary:str|None=Field(default=None,max_length=4000)
    attachments:list[str]=Field(default_factory=list,max_length=20)
    related_products:list[str]=Field(default_factory=list,max_length=40)
    outcome:str|None=Field(default=None,max_length=1000)
    contact_id:str|None=Field(default=None,max_length=100)
    batch:str|None=Field(default=None,max_length=120)
    intent:str|None=Field(default=None,max_length=120)
    update_status:str|None=None
    create_task:bool=False
    task_action:str|None=Field(default=None,max_length=300)
    task_due:str|None=Field(default=None,max_length=32)
    task_is_send:bool=False


class ManualEventPatch(BaseModel):
    data:dict=Field(default_factory=dict)
    reason:str|None=Field(default=None,max_length=300)


class ManualBulkIn(BaseModel):
    # Request limit is universal for active roles, not an Iris quota.
    events:list[dict]=Field(min_length=1,max_length=500)
    reason:str|None=Field(default=None,max_length=300)


class ManualAttachmentsIn(BaseModel):
    files:list[str]=Field(default_factory=list,max_length=20)
    mode:Literal["add","remove","set"]="add"
    related_products:list[str]|None=Field(default=None,max_length=40)
    reason:str|None=Field(default=None,max_length=300)


def _datetime(value:str|None,field:str):
    if not value:return
    try:
        parsed=datetime.fromisoformat(value.strip().replace("T"," "))
        if parsed.tzinfo is not None:raise ValueError("Timezone not local")
    except (ValueError,AttributeError) as exc:
        raise HTTPException(422,f"{field} 必须是有效的北京时间或本地时间") from exc


def _manual_source(uid,original_channel):
    prefix=PREFIX_PRIVATE if original_channel in PRIVATE_CHANNELS else PREFIX_PUBLIC
    return f"{prefix}{uid}:{original_channel}"


def _validate_contact(conn,cid,contact_id):
    if contact_id and not conn.execute(
        "SELECT 1 FROM contacts WHERE id=? AND customer_id=?",
        (contact_id,cid)).fetchone():
        raise HTTPException(409,"关联联系人不属于当前客户")


def create(conn,uid,cid,payload:ManualEventIn,*,actor=None):
    if payload.channel not in CHANNELS:
        raise HTTPException(422,"不支持的互动渠道")
    if payload.update_status:
        raise HTTPException(422,"手工笔记不能自动修改已回复或已发送等客户状态")
    if payload.task_is_send:
        raise HTTPException(422,"手工笔记不能自动建立预约发信任务")
    if payload.create_task and not (payload.task_action or "").strip():
        raise HTTPException(422,"创建人工待办时必须填写下一步动作")
    if len(payload.attachments)>20 or any(len(s)>250 for s in payload.attachments):
        raise HTTPException(422,"附件名数量或长度超限")
    if any(len(s)>80 for s in payload.related_products):
        raise HTTPException(422,"产品牌号长度超限")
    _datetime(payload.occurred_at_bj,"occurred_at_bj")
    _datetime(payload.occurred_at_local,"occurred_at_local")
    _datetime(payload.task_due,"task_due")
    _validate_contact(conn,cid,payload.contact_id)
    # Never tag an unverified manual transcript as a system-proven channel.
    # Its original claimed channel and event type remain human-readable.
    channel=("other" if payload.channel in PRIVATE_CHANNELS else payload.channel)
    claimed_type=payload.event_type or "其他"
    event_type=("其他" if claimed_type in SENSITIVE_TYPES else claimed_type)
    provenance=f"人工记录 · {payload.channel} / {claimed_type}（未核验收发事实）"
    subject=f"【{provenance}】{payload.subject or ''}".strip()[:500]
    note=(f"{provenance}；不会自动判定客户回复、发送成功或改写跟进节奏。"
          + (f"\n{payload.summary}" if payload.summary else ""))
    source=_manual_source(uid,payload.channel)
    # The shared importer hashes only channel/time/recipient/subject/body.
    # That would incorrectly de-duplicate an identically worded note for two
    # different customers or employees. Manual note identity also includes
    # exact authenticated owner, customer, original channel and form fields.
    unique=json.dumps([uid,cid,payload.channel,payload.direction,
        payload.event_type,payload.occurred_at_bj,payload.occurred_at_local,
        payload.contact_id,payload.subject,payload.body,payload.summary,
        payload.outcome,payload.attachments,payload.related_products,
        payload.batch,payload.intent],
        ensure_ascii=False,separators=(",",":"))
    source_hash=hashlib.sha256(
        ("manual-note-v704:"+unique).encode("utf-8")).hexdigest()
    eid=IdGen(conn,"events","EVT").next()
    inserted=conn.execute("""INSERT INTO events(
        id,customer_id,contact_id,channel,direction,event_type,
        occurred_at_bj,occurred_at_local,subject,body,summary,attachments,
        related_products,outcome,batch,intent,source,source_hash,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT DO NOTHING""",
        (eid,cid,payload.contact_id,channel,payload.direction,event_type,
         payload.occurred_at_bj,payload.occurred_at_local,subject,
         payload.body,note,
         json.dumps(payload.attachments,ensure_ascii=False) if payload.attachments else None,
         json.dumps(payload.related_products,ensure_ascii=False)
              if payload.related_products else None,
         payload.outcome,payload.batch,payload.intent,
         source,source_hash,now_str())).rowcount
    if not inserted:
        raise HTTPException(409,"重复人工记录，未重复新增")
    # Manual notes must not update first_touch/last_touch as a confirmed
    # communication, nor imply an SMTP send or an IMAP buyer response.
    AUDIT.log_change(conn,"events",eid,"source",None,source,
        reason="有登录身份的员工人工录入；非真实通道传输证明",actor=actor or uid)
    tid=None
    if payload.create_task:
        action=payload.task_action.strip()
        exists=conn.execute("""SELECT id FROM tasks
            WHERE customer_id=? AND action=? AND status='open'
            AND COALESCE(due_date,'')=COALESCE(?,'')
            AND assigned_user_id=? AND worker_state='manual_only'
            AND is_send=0 LIMIT 1""",
            (cid,action,payload.task_due,uid)).fetchone()
        if exists:
            tid=exists["id"]
        else:
            tid=IdGen(conn,"tasks","TSK").next()
            stamp=now_str()
            conn.execute("""INSERT INTO tasks(
                id,customer_id,event_id,action,due_date,note,kind,task_type,
                status,is_send,worker_state,assigned_user_id,
                created_by_user_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?, 'action','manual_interaction_next',
                    'open',0,'manual_only',?,?,?,?)""",
                (tid,cid,eid,action,payload.task_due,
                 "员工自行登记的下一步，仅人工执行，不表示系统已发信",
                 uid,uid,stamp,stamp))
            AUDIT.log_change(conn,"tasks",tid,"status",None,"open",
                reason=f"人工互动 {eid} 建立下一步，不开启发信",actor=actor or uid)
    INDEX.index_events(conn,[eid])
    return {"ok":True,"event_id":eid,"task_id":tid,
        "record_type":"manual_unverified","original_channel":payload.channel,
        "original_event_type":claimed_type,"verified_reply":False,
        "verified_send":False,"status_changed":False,
        "reply_task":None,"closed_no_reply_tasks":[],
        "closed_reply_review_tasks":[],"context_invalidation":None}


def bulk(conn,uid,cid,payload,*,actor=None):
    """One transaction, row-savepoint isolation, no verified-channel claims.

    Caller must validate signed active role + exact customer ownership before
    beginning.  Unlike importer transport receipts, every record here is
    manually claimed regardless of a user-supplied email/WA direction/type.
    """
    rows=payload.events
    if not rows or len(rows)>500:
        raise HTTPException(422,"单批次须包含 1 至 500 条人工互动")
    written=[];duplicated=[];errors=[];task_ids=[]
    for i,raw in enumerate(rows):
        conn.execute("SAVEPOINT manual_event_bulk_row")
        try:
            record=(raw.model_dump(exclude_none=True)
                    if isinstance(raw,BaseModel) else raw)
            item=ManualEventIn.model_validate(record)
            result=create(conn,uid,cid,item,actor=actor or uid)
            conn.execute("RELEASE SAVEPOINT manual_event_bulk_row")
            written.append(result["event_id"])
            if result["task_id"]:task_ids.append(result["task_id"])
        except (HTTPException,ValidationError) as exc:
            conn.execute("ROLLBACK TO SAVEPOINT manual_event_bulk_row")
            conn.execute("RELEASE SAVEPOINT manual_event_bulk_row")
            status=exc.status_code if isinstance(exc,HTTPException) else 422
            detail=exc.detail if isinstance(exc,HTTPException) else "字段格式不合法"
            if status==409 and str(detail).startswith("重复人工记录"):
                duplicated.append(i)
            else:
                errors.append({"index":i,"status":status,"error":str(detail)})
    return {"ok":True,"written":len(written),"duplicated":len(duplicated),
            "failed":len(errors),"event_ids":written,"task_ids":task_ids,
            "duplicated_keys":duplicated,"errors":errors,
            "record_type":"manual_unverified","verified_send":False,
            "verified_reply":False,"status_changed":False}


def require_editable(conn,uid,eid):
    """Allow only the real author of a manual note still owning its customer.

    The original login maps to its authenticated legacy actor. New accounts
    use the same source binding; neither admin role nor customer owner alone
    proves authorship of a colleague's private communication.
    """
    row=conn.execute("""SELECT e.*,c.owner_user_id FROM events e
        JOIN customers c ON c.id=e.customer_id WHERE e.id=?""",(eid,)).fetchone()
    if not row:raise HTTPException(404,"事件不存在")
    account=conn.execute("SELECT role,status FROM crm_users WHERE id=?",
                         (uid,)).fetchone()
    if (not account or account["status"]!="active"
            or account["role"] not in ("admin","sales")):
        raise HTTPException(403,"当前账号无权维护客户互动")
    if row["owner_user_id"]!=uid:
        raise HTTPException(403,"只能维护自己负责客户的人工互动")
    source=str(row["source"] or "")
    if source.startswith((PREFIX_PRIVATE,PREFIX_PUBLIC)):
        parts=source.split(":",2)
        if len(parts)!=3 or parts[1]!=uid:
            raise HTTPException(403,"不能修改其他员工的人工沟通记录")
    elif source!="手工登记":
        raise HTTPException(409,"原始收发、导入或系统核验记录不可在人工入口修改")
    return row


def _names(files):
    out=[]
    for item in files:
        if not isinstance(item,str):
            raise HTTPException(422,"附件台账只能保存文件名")
        name=item.strip()
        if (not name or len(name)>200 or "/" in name or "\\" in name
                or name in (".","..") or "\x00" in name):
            raise HTTPException(422,"附件名应为普通文件名，不能保存服务器路径")
        out.append(name)
    return out


def edit_attachments(conn,uid,eid,payload:ManualAttachmentsIn,*,actor=None):
    row=require_editable(conn,uid,eid)
    files=_names(payload.files)
    try:before=json.loads(row["attachments"] or "[]")
    except (TypeError,ValueError):before=[]
    if not isinstance(before,list):before=[]
    if payload.mode=="set":
        after=list(dict.fromkeys(files))
    elif payload.mode=="remove":
        to_remove={x.casefold() for x in files}
        after=[x for x in before if str(x).casefold() not in to_remove]
    else:
        after=list(before)
        seen={str(x).casefold() for x in after}
        for file in files:
            if file.casefold() not in seen:
                after.append(file)
                seen.add(file.casefold())
    if len(after)>20:raise HTTPException(422,"每条人工记录最多 20 个附件文件名")
    products=None
    if payload.related_products is not None:
        if any(not isinstance(x,str) or len(x)>80 for x in payload.related_products):
            raise HTTPException(422,"产品牌号无效")
        products=list(dict.fromkeys(payload.related_products))
    before_json=row["attachments"] or None
    after_json=json.dumps(after,ensure_ascii=False) if after else None
    changes={}
    if before_json!=after_json:changes["attachments"]=(before_json,after_json)
    if products is not None:
        before_products=row["related_products"] or None
        after_products=json.dumps(products,ensure_ascii=False) if products else None
        if before_products!=after_products:
            changes["related_products"]=(before_products,after_products)
    if not changes:
        return {"ok":True,"unchanged":True,"attachments":after}
    conn.execute("UPDATE events SET "+",".join(k+"=?" for k in changes)+
                 " WHERE id=?",(*[x[1] for x in changes.values()],eid))
    AUDIT.log_changes(conn,"events",eid,
        {k:v[0] for k,v in changes.items()},{k:v[1] for k,v in changes.items()},
        reason=payload.reason or "员工补充人工文件名，不变更原始收发证据",
        actor=actor or uid)
    INDEX.index_events(conn,[eid])
    return {"ok":True,"attachments":after,"changed":len(changes)}


def delete(conn,uid,eid,*,actor=None):
    row=require_editable(conn,uid,eid)
    # Even an old '手工登记' row may have acquired a later transport link.
    # Never delete an event that was linked to a real inbox/outbox or send.
    for table,column in (("email_inbound","event_id"),
                         ("email_outbox","crm_event_id"),
                         ("whatsapp_inbound","event_id"),
                         ("whatsapp_outbox","sent_event_id"),
                         ("email_account_message_receipts","event_id"),
                         ("wa_account_message_receipts","event_id"),
                         ("website_inbound","event_id")):
        exists=conn.execute(
            f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1",
            (eid,)).fetchone()
        if exists:
            raise HTTPException(409,"该记录已关联真实邮箱收发，不可人工删除")
    sent=conn.execute("""SELECT 1 FROM tasks WHERE sent_event_id=?
        LIMIT 1""",(eid,)).fetchone()
    if sent:
        raise HTTPException(409,"已确认发送的任务事件不可人工删除")
    # The DB event-insert trigger creates a synthetic owner attribution even
    # for unverified manual notes. That row has a NO ACTION FK, so remove
    # ONLY the unverified trigger attribution; never unlink a receipt,
    # channel account, or other verified evidence.
    attribution=conn.execute("""SELECT actor_user_id,channel_account_id,
        execution_actor,attribution_method FROM activity_attribution
        WHERE event_id=?""",(eid,)).fetchone()
    if attribution:
        if (attribution["actor_user_id"] or attribution["channel_account_id"]
                or attribution["execution_actor"]!="event_source_unverified"
                or attribution["attribution_method"]!="owner_at_event_creation"):
            raise HTTPException(409,"该事件已有正式业务归因，禁止人工删除")
        conn.execute("DELETE FROM activity_attribution WHERE event_id=?",(eid,))
    conn.execute("DELETE FROM events_fts WHERE event_id=?",(eid,))
    conn.execute("DELETE FROM events WHERE id=?",(eid,))
    AUDIT.log_change(conn,"events",eid,"deleted","0","1",
                     reason="负责人删除本人未核验人工笔记；不影响邮箱传输历史",
                     actor=actor or uid)
    return {"ok":True,"deleted":True,"event_id":eid,
            "verified_mail_unchanged":True}


def edit_note(conn,uid,eid,payload:ManualEventPatch,*,actor=None):
    row=require_editable(conn,uid,eid)
    manual_content_fields={"body","occurred_at_bj","occurred_at_local",
                           "summary","subject","contact_id"}
    allowed={"batch","intent","outcome","attachments","related_products"} | manual_content_fields
    if set(payload.data)-allowed:
        raise HTTPException(422,"只允许补充本人人工记录内容、时间、标签、结果和附件名；不能修改原始渠道证据")
    if manual_content_fields.intersection(payload.data):
        # Never turn externally synced events or old unproven legacy rows into
        # an editable transport transcript. The authenticated signed manual
        # source identifies the sole person permitted to make a correction.
        if not str(row["source"] or "").startswith((PREFIX_PRIVATE,PREFIX_PUBLIC)):
            raise HTTPException(409,"仅允许补充本人签名人工笔记的正文和发生时间")
        for table,column in (("email_inbound","event_id"),
                             ("email_outbox","crm_event_id"),
                             ("whatsapp_inbound","event_id"),
                             ("whatsapp_outbox","sent_event_id"),
                             ("email_account_message_receipts","event_id"),
                             ("wa_account_message_receipts","event_id"),
                             ("website_inbound","event_id")):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1",
                (eid,)).fetchone():
                raise HTTPException(409,"该记录已关联真实通道回执，不允许人工覆盖消息内容或时间")
        if conn.execute("SELECT 1 FROM tasks WHERE sent_event_id=? LIMIT 1",
                        (eid,)).fetchone():
            raise HTTPException(409,"已有真实发送任务关联，不允许修改人工正文或时间")
    updates={}
    for key in ("batch","intent","outcome","summary","subject",
                "contact_id","body","occurred_at_bj","occurred_at_local"):
        if key not in payload.data:
            continue
        v=payload.data[key]
        if v is not None and not isinstance(v,str):
            raise HTTPException(422,key+"必须是文本或留空")
        if key=="contact_id":
            if v is not None and len(v)>100:
                raise HTTPException(422,"联系人编号过长")
            _validate_contact(conn,row["customer_id"],v)
            v=v or None
        elif key in ("summary","subject"):
            if v is not None and len(v)>(4000 if key=="summary" else 500):
                raise HTTPException(422,key+"超出长度限制")
            v=v or None
        elif key=="body":
            if v is not None and len(v)>20000:
                raise HTTPException(422,"消息正文不能超过 20000 字")
            v=v or None
        elif key in ("occurred_at_bj","occurred_at_local"):
            if v is not None and len(v)>32:
                raise HTTPException(422,key+"时间格式不合规")
            _datetime(v,key)
            v=(datetime.fromisoformat(v.strip().replace("T"," ")).strftime(
                "%Y-%m-%d %H:%M:%S") if v and v.strip() else None)
        else:
            limit=1000 if key=="outcome" else 120
            if v is not None and len(v)>limit:
                raise HTTPException(422,key+"长度或格式不合规")
            v=v or None
        if v!=(row[key] or None):
            updates[key]=v
    count=0
    if "attachments" in payload.data or "related_products" in payload.data:
        try:
            attachments=ManualAttachmentsIn(
                files=payload.data.get("attachments",[]),
                mode="set" if "attachments" in payload.data else "add",
                related_products=payload.data.get("related_products"),
                reason=payload.reason)
        except ValidationError as exc:
            raise HTTPException(422,"附件名或产品牌号格式无效") from exc
        result=edit_attachments(conn,uid,eid,attachments,actor=actor or uid)
        count+=result.get("changed",0)
    if updates:
        conn.execute("UPDATE events SET "+",".join(k+"=?" for k in updates)+
                     " WHERE id=?",(*updates.values(),eid))
        count+=AUDIT.log_changes(conn,"events",eid,
            {k:row[k] for k in updates},updates,
            reason=payload.reason or "补充未经核验的人工互动标签",
            actor=actor or uid)
    if not count:return {"ok":True,"unchanged":True,"changed":0}
    INDEX.index_events(conn,[eid])
    return {"ok":True,"changed":count,"reply_lifecycle":None,
            "verified_reply":False,"verified_send":False}
