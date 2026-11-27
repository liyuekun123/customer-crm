"""Shared employee reply-review UI actions with exact inbound provenance.

The original CRM frontend has one reply-review modal for all roles.  Employee
requests operate on their OWN customer and verified inbound mailbox only.
No AI, WhatsApp, email generation, approval, scheduling or sending here.
"""
from __future__ import annotations

import json
import sqlite3
import sqlite_connection_policy as SQLITE
from contextlib import closing
from datetime import datetime
from email.utils import getaddresses
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel,Field

import multi_sales_original_views_m631 as VIEW
import multi_sales_private_channels as PRIVATE
import multi_sales_formal_business as BUSINESS
import multi_sales_mailbox as MAIL
import email_ai_service as REPLY_AI
import email_ai_provider as PROVIDER
import email_ai_sync as AI_SYNC
import multi_sales_provider_attribution_m709 as EXECUTION_SOURCE
import email_outbox_service as OUTBOX
import email_reply_builder as REPLY_THREAD
import email_reply_all_recipients as REPLY_ALL
from pathlib import Path
import services as AUDIT
from db import IdGen,now_str


class NextTaskIn(BaseModel):
    action:str=Field(min_length=1,max_length=500)
    due_date:str|None=Field(default=None,max_length=32)
    kind:Literal["action","follow_up","waiting"]="action"
    priority:str|None=Field(default="A",max_length=6)
    note:str|None=Field(default=None,max_length=2000)


class OpportunityIn(BaseModel):
    opportunity_id:str|None=Field(default=None,max_length=100)


class AnalyzeIn(BaseModel):
    create_draft:bool=True


class IgnoreIn(BaseModel):
    reason:str|None=Field(default=None,max_length=500)


class ReanalyzeIn(BaseModel):
    feedback:str=Field(min_length=3,max_length=4000)


class ManualDraftIn(BaseModel):
    reason:str|None=Field(default=None,max_length=500)
    subject:str|None=Field(default=None,max_length=500)
    body_text:str|None=Field(default=None,max_length=20000)


def _owned_inbound(conn,uid,inbound_id,*,allow_ignored=False):
    """Verified physical mailbox + *current* customer owner, no transcript leak."""
    VIEW._verified(conn,uid)
    predicate,args=PRIVATE.email_row(conn,uid,"i","email_inbound")
    row=conn.execute("""SELECT i.id,i.customer_id,i.mailbox_account_id,
         i.kind,i.match_status,i.ai_ignored_at,i.body_truncated,
         c.owner_user_id,c.excluded,c.merged_into
         FROM email_inbound i JOIN customers c ON c.id=i.customer_id
         WHERE i.id=? AND c.owner_user_id=? AND i.kind='reply'
           AND i.match_status='applied' AND """+predicate,
        (inbound_id,uid,*args)).fetchone()
    if not row:raise HTTPException(403,"无本人邮箱与客户归属双重核验的来信")
    if row["excluded"] or row["merged_into"]:
        raise HTTPException(409,"已排除或合并的客户不允许执行邮件回复处理")
    if row["body_truncated"]:
        raise HTTPException(409,"来信正文不完整，需要先核实原始邮件")
    if not allow_ignored and row["ai_ignored_at"]:
        raise HTTPException(409,"该邮件已经从 AI 待分析队列忽略")
    return dict(row)


def ignore_personal_inbound(db_path,uid,inbound_id,payload:IgnoreIn):
    """Idempotent AI-queue hide; the original email, tasks and state remain."""
    def execute(conn):
        row=_owned_inbound(conn,uid,inbound_id,allow_ignored=True)
        if row["ai_ignored_at"]:
            return {"ok":True,"changed":0,"inbound_id":inbound_id,
                    "email_sent":False}
        # An existing approved/queued AI draft must remain actionable; hiding
        # it here would mislead operators into thinking dispatch is cancelled.
        active=conn.execute("""SELECT o.id,o.status
            FROM email_reply_analysis a JOIN email_outbox o
              ON o.id=a.reply_outbox_id
            WHERE a.inbound_id=? AND o.status NOT IN
              ('cancelled','failed') LIMIT 1""",(inbound_id,)).fetchone()
        if active:
            raise HTTPException(409,"该来信已经关联待审核/排程邮件；请在邮件审核中处理")
        at=now_str()
        reason=(payload.reason or "本人明确不需要 AI 分析此封来信").strip()
        conn.execute("""UPDATE email_inbound
            SET ai_ignored_at=?,ai_ignored_reason=?,ai_ignored_by=?,updated_at=?
            WHERE id=? AND ai_ignored_at IS NULL""",
            (at,reason,uid,at,inbound_id))
        AUDIT.log_change(conn,"email_inbound",inbound_id,"ai_ignored_at",
            None,at,reason=reason,actor=uid)
        return {"ok":True,"changed":1,"inbound_id":inbound_id,
                "ignored_at":at,"email_sent":False}
    return BUSINESS._tx(db_path,execute)


def analyze_pending_personal(db_path,uid,*,limit=5):
    """Human-initiated, bounded, personally verified batch; no global worker."""
    if not 1<=int(limit)<=5:
        raise HTTPException(422,"每次最多分析 5 封本人已核验来信")
    conn=sqlite3.connect(Path(db_path).resolve().as_uri()+"?mode=ro",
                         uri=True,timeout=8)
    conn.row_factory=sqlite3.Row
    try:
        VIEW._verified(conn,uid)
        inbound,args=PRIVATE.email_row(conn,uid,"i","email_inbound")
        candidates=[row[0] for row in conn.execute("""SELECT i.id
            FROM email_inbound i
            JOIN customers c ON c.id=i.customer_id
            LEFT JOIN email_reply_analysis a ON a.inbound_id=i.id
            WHERE c.owner_user_id=? AND i.kind='reply'
              AND i.match_status='applied' AND i.ai_ignored_at IS NULL
              AND i.body_truncated=0 AND c.excluded=0
              AND c.merged_into IS NULL AND """+inbound+"""
              AND (a.id IS NULL OR a.status='failed')
            ORDER BY COALESCE(i.received_at_bj,i.created_at) DESC,i.id DESC
            LIMIT 100""",(uid,*args)).fetchall()]
        # The read-only initial selection is not authorization; before each
        # Provider call the single-message route rechecks the newest state.
    finally:conn.close()
    checked=0;analyzed=0;needs_review=0;drafts=0;failed=0;skipped=0;errors=[]
    for inbound_id in candidates:
        if checked>=limit:break
        # Check actual reply-review task, exact To/CC, signature and
        # address provenance before spending the user's Provider budget.
        with closing(SQLITE.read_only(Path(db_path).resolve(),timeout=8)) as check:
            check.row_factory=sqlite3.Row
            try:_ai_inbound(check,uid,inbound_id)
            except (HTTPException,sqlite3.Error,MAIL.MailboxIdentityError):
                skipped+=1
                continue
        checked+=1
        try:
            answer=analyze_personal_inbound(db_path,uid,inbound_id,
                                            AnalyzeIn(create_draft=True))
            analysis=answer.get("analysis") or {}
            analyzed+=1
            if analysis.get("needs_review"):needs_review+=1
            if analysis.get("created_draft"):drafts+=1
        except HTTPException as exc:
            failed+=1
            errors.append({"inbound_id":inbound_id,
                           "code":exc.status_code,"reason":"analysis_failed"})
    return {"ok":True,"checked":checked,"analyzed":analyzed,
            "needs_review":needs_review,"drafts_created":drafts,
            "failed":failed,"skipped":skipped,"errors":errors,
            "scope":"verified_own_inbound_only","email_sent":False}


def _ai_inbound(conn,uid,inbound_id):
    """Pre-provider source proof for a signed employee's *own* replied-to mail.

    Must match a current open customer reply-review task, not merely a shared
    customer or a guessed contact address. A BCC-only receipt is deliberately
    held for identity reconciliation, rather than quoting a colleague's mail.
    """
    VIEW._verified(conn,uid)
    mailbox,args=PRIVATE.email_row(conn,uid,"i","email_inbound")
    row=conn.execute("""SELECT i.*,c.owner_user_id,c.excluded,c.merged_into
         FROM email_inbound i JOIN customers c ON c.id=i.customer_id
         WHERE i.id=? AND c.owner_user_id=? AND i.kind='reply'
           AND i.match_status='applied' AND i.ai_ignored_at IS NULL
           AND i.body_truncated=0 AND """+mailbox,
         (inbound_id,uid,*args)).fetchone()
    if not row:raise HTTPException(403,"没有本人已核验的完整客户邮件")
    inbound=dict(row)
    if inbound["excluded"] or inbound["merged_into"]:
        raise HTTPException(409,"客户已排除或合并，不能生成回复草稿")
    if not inbound.get("mailbox_account_id"):
        raise HTTPException(409,"该邮件缺少独立物理邮箱归属")
    linked=next((r for r in VIEW._real_reply_tasks(conn,uid,limit=5000)
                 if r["event_id"]==inbound["event_id"] and
                    r["customer_id"]==inbound["customer_id"]),None)
    if not linked:
        raise HTTPException(409,"原客户回复不再处于待处理状态")
    try:
        account=MAIL.bound_mailbox(conn,uid,inbound["mailbox_account_id"],
                                   for_send=False)
        signature=MAIL.signature_snapshot(conn,account["id"])
    except MAIL.MailboxIdentityError as exc:
        raise HTTPException(409,"当前个人邮箱/签名没有通过核验") from exc
    if (account["permission"]!="owner" or
            account["verification_status"]!="verified" or
            not signature["signature_text"].strip() or
            not signature["signature_html"].strip()):
        raise HTTPException(409,"缺少已核验且有签名的本人邮箱")
    user=conn.execute("SELECT role,status FROM crm_users WHERE id=?",(uid,)).fetchone()
    if not user or user["status"]!="active" or user["role"] not in ("admin","sales"):
        raise HTTPException(403,"当前角色不可生成业务邮件")
    # Verified inbound physical mailbox is necessary but not sufficient:
    # the parent To/CC must actually contain this account's own address.
    try:
        recipients=json.loads(inbound.get("to_json") or "[]")
        copied=json.loads(inbound.get("cc_json") or "[]")
    except (TypeError,ValueError) as exc:
        raise HTTPException(409,"原来信收件人数据不可验证") from exc
    if not isinstance(recipients,list) or not isinstance(copied,list):
        raise HTTPException(409,"原来信收件人数据格式不可验证")
    addressed={mail.lower() for _name,mail in getaddresses(
        [str(v) for v in [*recipients,*copied]]) if mail}
    if account["address_normalized"].lower() not in addressed:
        raise HTTPException(409,"原来信 To/CC 没有当前本人邮箱")
    if not inbound.get("message_id") or not str(inbound.get("from_addr") or "").strip():
        raise HTTPException(409,"原来信缺少真实 Message-ID 或发送人")
    if inbound.get("contact_id"):
        contact=conn.execute("""SELECT email,is_do_not_send
            FROM contacts WHERE id=? AND customer_id=?""",
            (inbound["contact_id"],inbound["customer_id"])).fetchone()
        if (not contact or contact["is_do_not_send"] or
                str(contact["email"] or "").lower().strip()!=
                str(inbound["from_addr"] or "").lower().strip()):
            raise HTTPException(409,"来信人无法匹配有效的客户联系人")
    if inbound.get("outbox_id"):
        parent=conn.execute("""SELECT customer_id,mailbox_account_id
            FROM email_outbox WHERE id=?""",(inbound["outbox_id"],)).fetchone()
        if (not parent or parent["customer_id"]!=inbound["customer_id"] or
                parent["mailbox_account_id"]!=account["id"]):
            raise HTTPException(409,"原邮件线程与本人邮箱不匹配")
    return inbound,account,signature


def _ai_ready(conn,uid,inbound_id)->bool:
    try:_ai_inbound(conn,uid,inbound_id)
    except (HTTPException,sqlite3.Error,MAIL.MailboxIdentityError):return False
    provider=PROVIDER.provider_status()
    return bool(provider.get("enabled",True) and provider.get("configured"))


def analyze_personal_inbound(db_path,uid,inbound_id,payload:AnalyzeIn,*,background=False):
    if not payload.create_draft:
        raise HTTPException(422,"此按钮只创建待审核回复草稿")
    provider=PROVIDER.provider_status()
    if not provider.get("enabled",True) or not provider.get("configured"):
        raise HTTPException(423,"AI Provider 未启用或未配置")
    # Reuse the same process-wide lock as the autonomous inbound AI worker.
    # Neither path may create a duplicate personal draft for the same inbound.
    with AI_SYNC._lock:
        conn=sqlite3.connect(str(Path(db_path).resolve()),timeout=10)
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            inbound,account,signature=_ai_inbound(conn,uid,inbound_id)
            try:
                with EXECUTION_SOURCE.source(
                    actor_user_id=uid,
                    trigger=("background_reply_worker" if background
                             else "authenticated_employee_reply"),
                    inbound_id=inbound_id,
                    mailbox_account_id=account["id"]):
                    result=REPLY_AI.analyze_inbound(
                        conn,inbound_id,create_draft=True,actor=uid)
            except PROVIDER.ProviderQuotaError as exc:
                conn.rollback()
                raise HTTPException(423,"provider_quota_wait") from exc
            except REPLY_AI.EmailAIServiceError as exc:
                # The existing shared AI service records provider failure
                # backoff/audit in this connection; preserve those receipts,
                # otherwise repeated user clicks evade retry accounting.
                conn.commit()
                raise HTTPException(503,str(exc)) from exc
            draft_id=result.get("reply_outbox_id")
            if draft_id:
                row=conn.execute("""SELECT * FROM email_outbox
                     WHERE id=? AND reply_to_inbound_id=?""",
                     (draft_id,inbound_id)).fetchone()
                if not row:raise HTTPException(409,"AI 草稿未绑定原始客户来信")
                draft=dict(row)
                mid,refs=REPLY_THREAD.reply_thread_fields(inbound)
                expected_cc={mail.casefold() for _,mail in getaddresses([
                    REPLY_ALL.reply_all_cc(conn,inbound,inbound["from_addr"])
                    ]) if mail}
                present_cc={mail.casefold() for _,mail in getaddresses([
                    draft.get("cc") or ""
                    ]) if mail}
                if (draft.get("customer_id")!=inbound["customer_id"] or
                    draft.get("mailbox_account_id")!=account["id"] or
                    draft.get("sales_owner_user_id")!=uid or
                    draft.get("in_reply_to")!=mid or
                    json.loads(draft.get("references_json") or "[]")!=refs or
                    not expected_cc.issubset(present_cc) or
                    not REPLY_THREAD.has_matching_parent_quote(
                        draft.get("body_text"),draft.get("body_html"),inbound) or
                    draft.get("signature_snapshot_hash")!=signature["snapshot_hash"] or
                    OUTBOX.compute_content_hash(draft)!=draft.get("content_hash") or
                    draft["status"] not in ("draft","awaiting_approval","approved",
                                             "scheduled","sending","sent","delivery_unconfirmed")):
                    raise HTTPException(409,"AI 草稿未通过本人邮箱/线程/签名冻结验算")
                if draft["status"] in ("draft","awaiting_approval") and (
                       draft.get("approved_at") or draft.get("sent_at")):
                    raise HTTPException(409,"AI 草稿审批状态不一致")
            conn.commit()
            return {"ok":True,"analysis":{
                "status":result.get("status"),"reply_outbox_id":draft_id,
                "reused":bool(result.get("reused")),
                "created_draft":bool(result.get("created_draft")),
                "draft_status":draft["status"] if draft_id else None,
                "needs_review":result.get("status") in
                    ("needs_human","needs_review")},
                "email_sent":False,"scope":"verified_personal_inbound"}
        except Exception:
            conn.rollback()
            raise
        finally:conn.close()


def _verify_new_review_draft(conn,uid,inbound,account,signature,draft_id):
    """Post-write provenance proof. Caller must rollback on *any* failure."""
    row=conn.execute("""SELECT * FROM email_outbox
        WHERE id=? AND reply_to_inbound_id=?""",(draft_id,inbound["id"])).fetchone()
    if not row:raise HTTPException(409,"新草稿没有绑定原客户来信")
    draft=dict(row)
    mid,refs=REPLY_THREAD.reply_thread_fields(inbound)
    expected_cc={x.casefold() for _,x in getaddresses([
        REPLY_ALL.reply_all_cc(conn,inbound,inbound["from_addr"])]) if x}
    present_cc={x.casefold() for _,x in getaddresses([
        draft.get("cc") or ""]) if x}
    to_addresses={x.casefold() for _,x in getaddresses([
        draft.get("to_addr") or ""]) if x}
    if (draft.get("customer_id")!=inbound["customer_id"] or
        draft.get("mailbox_account_id")!=account["id"] or
        draft.get("sales_owner_user_id")!=uid or
        str(inbound.get("from_addr") or "").strip().casefold() not in to_addresses or
        draft.get("in_reply_to")!=mid or
        json.loads(draft.get("references_json") or "[]")!=refs or
        not expected_cc.issubset(present_cc) or
        not REPLY_THREAD.has_matching_parent_quote(
            draft.get("body_text"),draft.get("body_html"),inbound) or
        draft.get("signature_snapshot_hash")!=signature["snapshot_hash"] or
        OUTBOX.compute_content_hash(draft)!=draft.get("content_hash") or
        draft.get("status")!="awaiting_approval" or
        draft.get("approval_status")!="awaiting_approval" or
        draft.get("approved_at") or draft.get("sent_at") or
        draft.get("email_mcp_msgid") or draft.get("smtp_message_id") or
        draft.get("scheduled_at")):
        raise HTTPException(409,"新回复草稿未通过邮箱/线程/冻结签名/待审批验算")
    return draft


def _personal_analysis_action(db_path,uid,inbound_id,action,*,feedback=None,
                              subject=None,body_text=None,reason=None):
    """One shared guarded engine for analysis revision and *unapproved* draft.

    Never expose an old legacy global mail bridge through the signed tools.
    Legacy AI generates into a DB transaction, then a strict frozen-MIME
    proof must pass before we commit; otherwise the new draft is rolled back.
    """
    if action not in ("reanalyze","analysis-draft","manual-review-draft"):
        raise HTTPException(422,"未知回复处理动作")
    if action=="reanalyze":
        feedback=" ".join(str(feedback or "").split()).strip()
        if not 3<=len(feedback)<=4000:
            raise HTTPException(422,"请填写 3 至 4000 字符的业务判断")
        provider=PROVIDER.provider_status()
        if not provider.get("enabled",True) or not provider.get("configured"):
            raise HTTPException(423,"AI Provider 未启用或未配置")
    with AI_SYNC._lock:
        conn=sqlite3.connect(str(Path(db_path).resolve()),timeout=10)
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            inbound,account,signature=_ai_inbound(conn,uid,inbound_id)
            analysis=REPLY_AI.get_analysis(conn,inbound_id)
            if not analysis or analysis.get("status") not in (
                   "analyzed","needs_review"):
                raise HTTPException(409,"尚无可以修订或生成审核稿的有效分析")
            previous_id=analysis.get("reply_outbox_id")
            if previous_id:
                previous=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                                      (previous_id,)).fetchone()
                # Reanalysis in the shared service revokes old review drafts.
                # Do not make an operator-approved/scheduled/sent MIME
                # disappear through this tool; require explicit mail action.
                if action=="reanalyze":
                    raise HTTPException(409,
                        "已有审核稿；请先在待审批邮件中处理旧版本，再重新分析")
                if previous:
                    if previous["status"] not in ("draft","awaiting_approval"):
                        raise HTTPException(409,"此回复已有已排程或已处理的邮件")
                    if (previous["approved_at"] or previous["sent_at"] or
                            previous["email_mcp_msgid"]):
                        raise HTTPException(409,"已批准或已递交邮件不可重复生成")
                    # Reuse only a genuinely owned review draft.
                    _verify_new_review_draft(conn,uid,inbound,account,
                                             signature,previous_id)
                    return {"ok":True,"analysis":{
                        "status":analysis["status"],"reply_outbox_id":previous_id,
                        "created_draft":False,"reused":True},
                        "email_sent":False}
            try:
                if action=="reanalyze":
                    result=REPLY_AI.reanalyze_inbound(conn,inbound_id,
                                                      feedback=feedback,actor=uid)
                elif action=="analysis-draft":
                    result=REPLY_AI.create_draft_from_current_analysis(
                        conn,inbound_id,actor=uid)
                else:
                    result=REPLY_AI.create_manual_review_draft(
                        conn,inbound_id,actor=uid,
                        reason=reason,subject=subject,body_text=body_text)
            except PROVIDER.ProviderQuotaError as exc:
                conn.rollback()
                raise HTTPException(423,"provider_quota_wait") from exc
            except REPLY_AI.EmailAIServiceError as exc:
                conn.rollback()
                raise HTTPException(409,str(exc)) from exc
            draft_id=(result.get("revised_draft_id") or
                      result.get("reply_outbox_id"))
            if draft_id:
                _verify_new_review_draft(conn,uid,inbound,account,signature,draft_id)
            conn.commit()
            return {"ok":True,"analysis":{
                "status":result.get("status"),
                "revision_no":result.get("revision_no"),
                "reply_outbox_id":draft_id,"revised_draft_id":result.get(
                    "revised_draft_id"),"created_draft":bool(
                    result.get("created_draft") or result.get(
                        "manual_review_draft_created")),
                "needs_review":result.get("status") in (
                    "needs_review","needs_human")},
                "email_sent":False,"scope":"verified_personal_inbound"}
        except Exception:
            conn.rollback()
            raise
        finally:conn.close()


def reanalyze_personal_inbound(db_path,uid,inbound_id,payload:ReanalyzeIn):
    return _personal_analysis_action(db_path,uid,inbound_id,"reanalyze",
                                     feedback=payload.feedback)


def current_analysis_draft_personal(db_path,uid,inbound_id):
    return _personal_analysis_action(db_path,uid,inbound_id,"analysis-draft")


def manual_analysis_draft_personal(db_path,uid,inbound_id,payload:ManualDraftIn):
    return _personal_analysis_action(db_path,uid,inbound_id,
        "manual-review-draft",reason=payload.reason,subject=payload.subject,
        body_text=payload.body_text)


def _authorized(conn,uid,tid,*,require_open=True):
    VIEW._verified(conn,uid)
    # A finite filter is a safety *lower bound* on the set of visible tasks:
    # no UI-listed reply can be mutated without the same mailbox proof.
    for task in VIEW._real_reply_tasks(conn,uid,limit=5000):
        if task["id"]==tid:
            if require_open and task["status"]!="open":
                raise HTTPException(409,"回复任务已处理，不能重复操作")
            return task
    raise HTTPException(403,"本人没有该回复任务的已核验邮件归属")


def detail(conn,uid,tid):
    task=_authorized(conn,uid,tid)
    mail_pred,mail_params=PRIVATE.email_row(conn,uid,"i","email_inbound")
    event_pred,event_params=PRIVATE.event_row(conn,uid,"e")
    event=conn.execute("""SELECT e.id,e.customer_id,e.channel,e.direction,
        e.event_type,e.subject,e.body,e.summary,e.occurred_at_bj,
        ct.name contact_name,ct.email contact_email,
        ct.whatsapp contact_whatsapp,ct.phone contact_phone
        FROM events e LEFT JOIN contacts ct ON ct.id=e.contact_id
        WHERE e.id=? AND e.customer_id=? AND """+event_pred,
        (task["event_id"],task["customer_id"],*event_params)).fetchone()
    if not event:raise HTTPException(409,"未验证到对应客户回复事件")
    safe_event=dict(event)
    recent=[dict(r) for r in conn.execute("""SELECT e.id,e.channel,e.direction,
        e.subject,e.summary,e.body,e.occurred_at_bj
        FROM events e WHERE e.customer_id=? AND """+event_pred+
        " ORDER BY e.occurred_at_bj DESC,e.id DESC LIMIT 8",
        (task["customer_id"],*event_params))]
    open_tasks=[dict(r) for r in conn.execute("""SELECT t.id,t.action,t.kind,
        t.due_date,t.priority FROM tasks t
        WHERE t.customer_id=? AND t.id<>?
          AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)
          AND """+VIEW.HUMAN_ACTION_WHERE+
        " ORDER BY t.due_date,t.id LIMIT 20",
        (task["customer_id"],tid,uid))]
    inbound=None
    analysis=None
    if safe_event["channel"]=="email":
        hit=conn.execute("""SELECT i.id,i.received_at_bj,i.from_addr,
              i.message_id,i.mailbox_account_id
              FROM email_inbound i WHERE i.event_id=? AND i.customer_id=?
                AND i.kind='reply' AND i.match_status='applied'
                AND """+mail_pred+
             " ORDER BY i.received_at_bj DESC,i.id DESC LIMIT 1",
             (safe_event["id"],task["customer_id"],*mail_params)).fetchone()
        if not hit:raise HTTPException(409,"原始邮箱回复缺少本人入站匹配证明")
        inbound=dict(hit)
        ai=conn.execute("""SELECT status,reply_outbox_id
            FROM email_reply_analysis WHERE inbound_id=?""",
            (inbound["id"],)).fetchone()
        analysis=dict(ai) if ai else None
    can_ai=bool(inbound and _ai_ready(conn,uid,inbound["id"]))
    opportunities=[]
    for row in conn.execute("""SELECT id,title,stage,product_codes_json
         FROM sales_opportunities WHERE customer_id=? ORDER BY updated_at DESC,id DESC""",
         (task["customer_id"],)):
        value=dict(row)
        try:value["product_codes"]=json.loads(value.pop("product_codes_json") or "[]")
        except (TypeError,ValueError):value["product_codes"]=[]
        opportunities.append(value)
    return {"task":task,"reply_event":safe_event,"recent_events":recent,
        "open_tasks":open_tasks,"opportunities":opportunities,
        "email_inbound":inbound,"email_analysis":analysis,
        "whatsapp_assist":None,"whatsapp_identity":None,"ai_provider":None,
        "capabilities":{"can_mark_no_reply":True,"can_create_next":True,
                        "can_generate_email_draft":can_ai,
                        "can_generate_whatsapp_suggestion":False},
        "scope":"verified_own_reply_task_only"}


def no_reply_needed(db_path,uid,tid):
    def execute(conn):
        task=_authorized(conn,uid,tid)
        done=now_str()
        changed=conn.execute("""UPDATE tasks
             SET status='done',done_at=?,updated_at=?
             WHERE id=? AND status='open'""",
             (done,done,tid)).rowcount
        if changed!=1:raise HTTPException(409,"回复任务已被其他请求处理")
        AUDIT.log_change(conn,"tasks",tid,"status","open","done",
                         reason="本人判断已核验客户回复无需继续回复",
                         actor=uid)
        return {"ok":True,"task_id":tid,
                "customer_id":task["customer_id"],"status":"done",
                "email_sent":False}
    return BUSINESS._tx(db_path,execute)


def set_opportunity(db_path,uid,tid,payload:OpportunityIn):
    def execute(conn):
        task=_authorized(conn,uid,tid)
        BUSINESS._active_owner(conn,uid,task["customer_id"])
        selected=str(payload.opportunity_id or "").strip() or None
        if selected and not conn.execute("""SELECT 1 FROM sales_opportunities
            WHERE id=? AND customer_id=?""",
            (selected,task["customer_id"])).fetchone():
            raise HTTPException(409,"商机不属于当前客户")
        if selected and conn.execute("""SELECT 1 FROM tasks
            WHERE customer_id=? AND opportunity_id=? AND id<>?
              AND status='open' AND note LIKE '【客户新回复待处理】%'
              LIMIT 1""",(task["customer_id"],selected,tid)).fetchone():
            raise HTTPException(409,"该商机已有未处理的客户回复")
        old=task.get("opportunity_id")
        if old==selected:
            return {"ok":True,"changed":False,"task_id":tid,
                    "opportunity_id":selected}
        changed=conn.execute("""UPDATE tasks SET opportunity_id=?,updated_at=?
              WHERE id=? AND status='open' AND opportunity_id IS ?""",
              (selected,now_str(),tid,old)).rowcount
        if changed!=1:raise HTTPException(409,"回复任务归属已被更新")
        AUDIT.log_change(conn,"tasks",tid,"opportunity_id",old,selected,
                         reason="本人明确选择已核验回复所属商机",actor=uid)
        return {"ok":True,"changed":True,"task_id":tid,
                "opportunity_id":selected}
    return BUSINESS._tx(db_path,execute)


def create_next(db_path,uid,tid,payload:NextTaskIn):
    def execute(conn):
        task=_authorized(conn,uid,tid)
        BUSINESS._active_owner(conn,uid,task["customer_id"])
        action=payload.action.strip()
        if not action:raise HTTPException(422,"下一步任务不能为空")
        due=payload.due_date
        if due:
            try:
                parsed=datetime.fromisoformat(due.replace("T"," "))
                if parsed.tzinfo is not None:raise ValueError("Expected Beijing-local due time")
            except ValueError as exc:raise HTTPException(422,"下一步日期无效") from exc
        existing=conn.execute("""SELECT id FROM tasks WHERE customer_id=?
            AND COALESCE(opportunity_id,'')=COALESCE(?,'') AND status='open'
            AND id<>? AND kind=? AND action=?
            AND COALESCE(due_date,'')=COALESCE(?,'') ORDER BY id LIMIT 1""",
            (task["customer_id"],task.get("opportunity_id"),tid,payload.kind,
             action,due)).fetchone()
        created=not bool(existing)
        if existing:
            next_id=existing["id"]
        else:
            next_id=IdGen(conn,"tasks","TSK").next()
            stamp=now_str()
            conn.execute("""INSERT INTO tasks(
                id,customer_id,event_id,opportunity_id,action,due_date,
                kind,priority,note,status,is_send,worker_state,
                assigned_user_id,created_by_user_id,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,'open',0,'manual_only',?,?,?,?)""",
                (next_id,task["customer_id"],task["event_id"],
                 task.get("opportunity_id"),action,due,payload.kind,
                 payload.priority,payload.note,uid,uid,stamp,stamp))
            AUDIT.log_change(conn,"tasks",next_id,"status",None,"open",
                reason=f"本人从已核验回复任务 {tid} 创建下一步，需人工执行",
                actor=uid)
        done=now_str()
        closed=conn.execute("""UPDATE tasks SET status='done',
            done_at=?,updated_at=? WHERE id=? AND status='open'""",
            (done,done,tid)).rowcount
        if closed!=1:raise HTTPException(409,"原回复任务已完成，不能重复分流")
        AUDIT.log_change(conn,"tasks",tid,"status","open","done",
            reason=f"本人已把客户回复分流到下一步 {next_id}",actor=uid)
        return {"ok":True,"task_id":tid,"next_task_id":next_id,
            "created":created,"customer_id":task["customer_id"],
            "opportunity_id":task.get("opportunity_id"),
            "email_sent":False}
    return BUSINESS._tx(db_path,execute)
