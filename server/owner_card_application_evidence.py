"""Owner-verified handwritten business-card conversation evidence.

Evidence here is about customer-expressed INTEREST, not product performance,
procurement history, current quotation validity or a confirmed purchase.
Email approval/SMTP is deliberately outside this service.
"""
from __future__ import annotations
import re
from fastapi import HTTPException
from pydantic import BaseModel,Field
from db import now_str,IdGen
import services as AUDIT
import multi_sales_formal_business as BUSINESS

SOURCE_KIND="owner_supplied_handwritten_business_card_v1"
MANUAL_READY_STAGE="manual_wechat_review_ready"

class CardApplicationIn(BaseModel):
    product_code:str=Field(min_length=2,max_length=50)
    card_excerpt:str=Field(min_length=8,max_length=700)
    separate_need:str|None=Field(default=None,max_length=400)
    historic_quote:str|None=Field(default=None,max_length=250)
    contact_id:str=Field(min_length=5,max_length=40)
    manual_message:str=Field(min_length=20,max_length=1450)

def confirmed(conn,customer_id,code=None,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if repo.conn is not conn:raise ValueError("Card evidence repository connection mismatch")
    try:
        rows=repo.rows("intake_progress_card",customer_id,SOURCE_KIND)
    except Exception as exc:
        if not repo.index and "no such table" in str(exc).lower(): return []
        raise
    items=[dict(r) for r in rows]
    return [x for x in items if x["product_code"]==code.upper()] if code else items

def attest_and_prepare(database,uid,customer_id,payload:CardApplicationIn):
    """Authenticated owner acknowledges actual handwritten notes once,
    creates a manually reviewable WeChat task; NEVER dispatches.
    """
    code=payload.product_code.strip().upper()
    note=payload.card_excerpt.strip()
    message=payload.manual_message.strip()
    def work(conn):
        BUSINESS._active_owner(conn,uid,customer_id)
        cust=conn.execute("SELECT * FROM customers WHERE id=?",(customer_id,)).fetchone()
        if not cust or cust["merged_into"] or cust["stop_reason"] or cust["stop_note"]:
            raise HTTPException(409,"客户合并或有真实停止开发原因")
        if (cust["excluded"] and
              cust["exclude_reason"]!="新接入客户待核验，禁止自动发信；人工确认准入后方可解除"):
            raise HTTPException(409,"非普通新客暂挂，不允许建立开发任务")
        if cust["status"] in ("不再开发","无效联系人","暂停"):
            raise HTTPException(409,"客户当前状态不允许开发")
        import customer_lifecycle_service as LIFECYCLE
        classification=LIFECYCLE.classify_customer(conn,customer_id)
        if classification["state"]=="do_not_contact":
            raise HTTPException(409,"客户处于真实禁联状态")
        contact=conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (payload.contact_id,customer_id)).fetchone()
        if not contact or not contact["name"] or not contact["wechat"] or contact["is_do_not_send"]:
            raise HTTPException(409,"必须指定本客户已录入微信号的非禁联具名联系人")
        import luoke_business_context as LBC
        sellable={str(x.get("code") or "").upper() for x in LBC.allowed_products(conn)}
        active=conn.execute(
            "SELECT 1 FROM discovery_products WHERE product_code=? AND is_active=1",
            (code,)).fetchone()
        if not active or code not in sellable:
            raise HTTPException(422,"产品不在当前澜晶启用且可供应产品库")
        # Owner attestation must refer to exact FIRSTHAND notes that were
        # already recorded when this customer was created. No arbitrary
        # AI claim can turn a website keyword into reported buyer interest.
        source=" ".join((str(cust["notes"] or ""),str(cust["profile_md"] or "")))
        if not re.search(r"名片|business\s*card",source,re.I):
            raise HTTPException(409,"没有早于确认动作保存的原始名片证据")
        if not re.search(r"(?<![A-Z0-9])"+re.escape(code)+r"(?![A-Z0-9])",source,re.I):
            raise HTTPException(409,"名片原始记录未出现该具体产品")
        if not re.search(r"对\s*"+re.escape(code)+r"\s*感兴趣|interest\s+in\s+"+re.escape(code),
                         source,re.I):
            raise HTTPException(409,"原始名片没有明确表达该产品兴趣")
        if code not in note.upper():
            raise HTTPException(422,"确认内容必须包含具体产品名")
        if (payload.historic_quote and
                payload.historic_quote not in source):
            raise HTTPException(409,"历史报价不在原名片记录内，不能补写")
        old=confirmed(conn,customer_id,code)
        if old:
            existing=old[0]
            if existing["contact_id"]!=payload.contact_id or existing["card_excerpt"]!=note:
                raise HTTPException(409,"该客户已有不同的名片证据，请人工复核来源")
            return {"ok":True,"created":False,"customer_id":customer_id,
                    "evidence_id":existing["id"],"task_id":existing["manual_task_id"],
                    "channel":"wechat","sent":False,"approved":False}
        if conn.execute(
            """SELECT 1 FROM events WHERE customer_id=? AND channel='wechat'
            AND direction='inbound' AND (event_type='opt_out' OR outcome='拒绝')
            LIMIT 1""",(customer_id,)).fetchone():
            raise HTTPException(409,"存在微信渠道明确拒绝联系记录")
        import datetime
        stamp=now_str()
        eid="CAVE-"+customer_id+"-"+code.replace("/","-")
        tid=IdGen(conn,"tasks","TSK").next()
        # Owner-authenticated manual task. Note: no WhatsApp registration or
        # WeChat delivery proof. No task is eligible for automatic dispatch.
        due=datetime.datetime.now().date().isoformat()
        details=("【待人工审核｜微信首封；禁止自动发送】\n"
                 "To: "+contact["name"]+" | WeChat: "+contact["wechat"]+
                 " | 联系人 "+contact["id"]+"\n"
                 "证据：用户提供的名片手写记录，客户表示对 "+code+" 感兴趣；"
                 "另需确认 "+(payload.separate_need or "具体应用")+"。"
                 "这是历史交流线索，不证明当前采购/技术配方；不声称以前见过面。\n"
                 "发送前请人工检查微信账号存在、用户本人选择是否发送。\n"
                 "【待审核英文微信消息】\n"+message)
        conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,priority,note,
                 kind,status,created_at,updated_at,is_send,
                 assigned_user_id,created_by_user_id,worker_state,task_type)
               VALUES(?,?,?,?,'P0',?,'action','open',?,?,0,?,?,'manual_only',
                      'manual_wechat_first_touch_review')""",
            (tid,customer_id,"审核微信首封（名片明确需求："+code+"）",
             due,details,stamp,stamp,uid,uid))
        conn.execute(
            """INSERT INTO crm_card_application_evidence
               (id,customer_id,owner_user_id,source_kind,product_code,
                card_excerpt,separate_need,historic_quote,contact_id,
                manual_task_id,confirmed_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (eid,customer_id,uid,SOURCE_KIND,code,note,
             payload.separate_need,payload.historic_quote,
             payload.contact_id,tid,stamp))
        trial=conn.execute(
            "SELECT stage,outbox_id FROM crm_intake_trial_jobs WHERE customer_id=?",
            (customer_id,)).fetchone()
        if trial and trial["stage"]=="needs_human" and not trial["outbox_id"] and (
              trial["stage"]!="awaiting_approval"):
            conn.execute(
                """UPDATE crm_intake_trial_jobs SET stage=?,last_error='',
                   next_attempt_at=?,updated_at=? WHERE customer_id=?
                     AND stage='needs_human' AND outbox_id IS NULL""",
                (MANUAL_READY_STAGE,stamp,stamp,customer_id))
        AUDIT.log_change(
            conn,"crm_card_application_evidence",eid,"owner_attested",
            None,code,actor=uid,
            reason="用户已明确确认名片手写直接需求证据；不是官网或订单事实，也未发送",
            evidence={"source_kind":SOURCE_KIND,"contact_id":payload.contact_id,
                      "channel":"wechat","manual_review_task_id":tid})
        return {"ok":True,"created":True,"customer_id":customer_id,
                "evidence_id":eid,"task_id":tid,"channel":"wechat",
                "contact_id":payload.contact_id,"sent":False,"approved":False}
    return BUSINESS._tx(database,work)
