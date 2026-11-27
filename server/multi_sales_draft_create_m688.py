"""Create owner-scoped review drafts without dispatching messages."""
from __future__ import annotations
import html
import json
import os
import re
from fastapi import HTTPException
from pydantic import BaseModel, Field
import email_outbox_service as EOS
import multi_sales_mailbox as MAIL
import multi_sales_private_channels as PRIVATE
import multi_sales_personal_attachments_m633 as FILES
import multi_sales_formal_business as BUSINESS
import email_engagement_service as ENG
from db import IdGen, now_str

class NewDraft(BaseModel):
    contact_id:str=Field(min_length=1,max_length=100)
    task_id:str|None=None
    to_addr:str=Field(min_length=3,max_length=254)
    cc:str|None=Field(default=None,max_length=800)
    subject:str=Field(min_length=1,max_length=400)
    body_text:str=Field(min_length=1,max_length=30000)
    send_at_beijing:str|None=None
    attachments:list[str]=Field(default_factory=list,max_length=10)
    reason:str|None=None


def _manual_body_html(body: str) -> str:
    """Render user-entered URLs as links only when the tracking allowlist agrees.

    HTML-escape first: text entered in the ordinary manual editor cannot add
    arbitrary HTML or hidden destinations.
    """
    escaped = html.escape(body)
    def link(match):
        candidate = html.unescape(match.group(0))
        if not ENG._target_allowed(candidate):
            return match.group(0)
        safe = html.escape(candidate, quote=True)
        return '<a href="'+safe+'">'+safe+'</a>'
    escaped = re.sub(
        r'https://(?:www\.)?lanjingchemical\.com/[^\s<>]+',
        link, escaped, flags=re.I)
    return "<div>"+escaped.replace("\n","<br>")+"</div>"

def create_in_tx(store,uid,customer_id,payload:NewDraft):
    conn=store.conn
    store.start(uid,customer_id)
    accounts=store.account_ids(uid)
    if len(accounts)!=1:
        raise HTTPException(409,"无法确定唯一的本人邮箱")
    try:
        account=MAIL.bound_employee_identity_mailbox(conn,uid,accounts[0],repository=store)
    except MAIL.MailboxIdentityError as exc:
        raise HTTPException(403,"当前账户没有独立发件身份") from exc
    if account["verification_status"]!="verified":
        raise HTTPException(409,"本人邮箱身份尚未核验")
    try:signature=MAIL.signature_snapshot(conn,account["id"],repository=store)
    except MAIL.MailboxIdentityError:
        raise HTTPException(409,"请先配置本人邮件签名") from None
    customer=store.customer(customer_id)
    if not customer or customer[0] or customer[1]:
        raise HTTPException(409,"客户已禁联或合并")
    contact=store.contact(customer_id,payload.contact_id)
    to=payload.to_addr.strip().lower()
    if not contact or contact[1] or not contact[0] or contact[0].strip().lower()!=to:
        raise HTTPException(409,"收件人必须是本客户已登记且未禁联的联系人")
    from multi_sales_original_draft_m632 import _emails
    _emails(to,allow_many=False)
    _emails(payload.cc or "",allow_many=True)
    if payload.task_id:
        task=store.task(customer_id,payload.task_id)
        if (not task or task[0] not in (None,uid) or task[1]!="open"
                or task[2] or task[3] not in (None,"manual_only") or task[4]):
            raise HTTPException(409,"只能关联本人开放的非自动任务")
    if len(set(payload.attachments))!=len(payload.attachments):
        raise HTTPException(422,"附件不能重复")
    if store.dialect=="postgresql" and payload.attachments:
        raise HTTPException(409,"PostgreSQL附件授权尚未完成，保持禁止")
    chosen=[str(FILES.authorize_attachment(uid,p)) for p in payload.attachments]
    # Historical failed/unconfirmed 4193 test messages must not block a
    # NEW, human-reviewed message to the owner's *own* test inbox.
    # Never relax the duplicate protection for an actual prospect.
    if store.dialect=="postgresql" and os.environ.get("CRM_EMAIL_ENGAGEMENT_MODE")=="owner_test":
        raise HTTPException(409,"PostgreSQL owner-test授权尚未完成")
    owner_test = (
        os.environ.get("CRM_EMAIL_ENGAGEMENT_MODE") == "owner_test"
        and ENG.owner_test_permission_allowed(conn, uid, payload.contact_id))
    if store.busy(customer_id,payload.contact_id,owner_test):
        raise HTTPException(409,"该联系人已经存在未完成邮件")
    body=payload.body_text.rstrip()
    sig=signature["signature_text"].strip()
    if not sig:raise HTTPException(409,"签名不能为空")
    if body.endswith(sig):body=body[:-len(sig)].rstrip()
    if not body or not payload.subject.strip():
        raise HTTPException(422,"主题和正文不能为空")
    endings=len(re.findall(r"(?im)^\s*Best regards,\s*$",body))
    if endings==0:body+="\n\nBest regards,"
    elif endings!=1:
        raise HTTPException(409,"落款必须且只能出现一次")
    if payload.send_at_beijing:
        from datetime import datetime
        try:
            when=datetime.fromisoformat(payload.send_at_beijing.replace(" ","T"))
            if when.tzinfo is not None:raise ValueError()
        except ValueError:raise HTTPException(422,"北京时间格式无效") from None
    text=body+"\n\n"+sig
    rendered=_manual_body_html(body)+signature["signature_html"]
    fields={"to_addr":to,"cc":(payload.cc or "").strip(),
      "subject":payload.subject.strip(),"body_text":text,"body_html":rendered,
      "attachments_json":json.dumps(chosen,ensure_ascii=False),"references_json":"[]",
      "send_at_beijing":payload.send_at_beijing,
      "mailbox_account_id":account["id"],"sales_owner_user_id":uid,
      "sender_identity_hash":MAIL.sender_snapshot_hash(account),
      "signature_snapshot_hash":signature["snapshot_hash"]}
    digest=EOS.compute_content_hash(fields)
    eid=store.next_id()
    stamp=now_str()
    store.insert_draft(dict(id=eid,customer_id=customer_id,contact_id=payload.contact_id,
        task_id=payload.task_id,**fields,status="awaiting_approval",approval_status="awaiting_approval",
        content_hash=digest,created_at=stamp,updated_at=stamp,created_by_user_id=uid,
        ai_metadata_json=json.dumps({"origin":"employee_manual_draft",
            "manual_recipient_authorization":{"source":"crm_user_editor",
            "addresses":EOS.recipient_addresses(fields),"at":stamp}},ensure_ascii=False)))
    store.audit_draft(eid,payload.reason or "员工本人手动创建待审草稿",stamp,
        json.dumps({"created_by_user_id":uid,"mailbox_account_id":account["id"]}))
    return {"ok":True,"id":eid,"customer_id":customer_id,
        "status":"awaiting_approval","content_hash":digest,
        "sales_owner_user_id":uid,"mailbox_account_id":account["id"],
        "email_sent":False,"send_available":False}


def create(database,uid,customer_id,payload:NewDraft):
    from manual_draft_repository import ManualDraftRepository
    return BUSINESS._tx(database,lambda conn:create_in_tx(ManualDraftRepository(conn),uid,customer_id,payload))
