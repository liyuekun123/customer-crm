"""Original CRM personal email draft editor; no outbound dispatch routes.

Only the signed employee's immutable mailbox and owned customer are accepted.
All changes invalidate historical approvals and preserve reply threading by
refusing a reply edit until the original thread-safe renderer is available.
"""
from __future__ import annotations

import html
import json
import re
import os
from datetime import datetime,timedelta
from email.utils import getaddresses

from fastapi import HTTPException
from pydantic import BaseModel,Field

import email_outbox_service as EOS
import email_local_hours_policy as LOCAL_HOURS
import email_engagement_service as ENG
import multi_sales_mailbox as MAIL
import multi_sales_formal_business as BUSINESS
import services as AUDIT
import email_reply_builder as ERB
import multi_sales_sent_parent_proof as SENT_PARENT
import multi_sales_personal_attachments_m633 as PERSONAL_FILES
import multi_sales_personal_release_m672 as PERSONAL_RELEASE
import first_touch_commercial_writing as VOICE
from db import now_str


class DraftPatchIn(BaseModel):
    contact_id:str|None=None
    task_id:str|None=None
    to_addr:str|None=Field(default=None,max_length=254)
    cc:str|None=Field(default=None,max_length=800)
    subject:str|None=Field(default=None,max_length=400)
    body_text:str|None=Field(default=None,max_length=30000)
    attachments:list[str]|None=None
    send_at_beijing:str|None=Field(default=None,max_length=50)
    manual_send_time_override:bool|None=None
    expected_content_hash:str|None=Field(default=None,min_length=64,max_length=64)
    reason:str|None=Field(default=None,max_length=300)


class RevokeIn(BaseModel):
    reason:str|None=Field(default=None,max_length=300)


class ApprovalIn(BaseModel):
    expected_content_hash:str=Field(min_length=64,max_length=64)
    reason:str|None=Field(default=None,max_length=300)
    approved_by:str|None=None
    confirm_country_policy_exception:bool=False


def _mine(conn,uid,email_id,*,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Draft identity connection mismatch")
    row=repository.parent(email_id) if repository else conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
    if not row:raise HTTPException(404,"邮件不存在")
    data=dict(row)
    BUSINESS._active_owner(conn,uid,data["customer_id"],repository=repository.identity_store if repository else None)
    if not data.get("mailbox_account_id") or data.get("sales_owner_user_id")!=uid:
        raise HTTPException(403,"邮件发件身份未冻结为当前员工本人邮箱")
    binding=repository.binding(uid,data["mailbox_account_id"]) if repository else conn.execute("""SELECT permission,active FROM user_channel_bindings
        WHERE user_id=? AND account_id=?""",(uid,data["mailbox_account_id"])).fetchone()
    if not binding or binding[0]!="owner" or not binding[1]:
        raise HTTPException(403,"只能操作本人独立邮箱，不可代理修改其他员工邮件")
    try:
        mailbox=MAIL.bound_employee_identity_mailbox(conn,uid,data["mailbox_account_id"],repository=repository.identity_store if repository else None)
    except MAIL.MailboxIdentityError as exc:
        raise HTTPException(403,"当前员工没有此邮箱的独立访问权限") from exc
    return data,mailbox


def change_review_hold(database,uid,email_id,*,held):
    """Web and bearer API share the same owner-checked, non-sending review hold."""
    def work(conn):
        row,_mailbox=_mine(conn,uid,email_id)
        if row["status"] not in ("draft","awaiting_approval") or row.get("approval_status")=="approved":
            raise HTTPException(409,"只有本人未批准的待审核邮件可以挂起或恢复")
        old=row.get("review_held_at")
        if bool(old)==held:
            return {"ok":True,"changed":0,"item":row}
        if not held:
            import lanjing_held_review_policy as HELD_POLICY
            if not HELD_POLICY.manual_resume_allowed(conn,email_id):
                raise HTTPException(409,
                    "业务安全/联系人核验挂起不能直接恢复旧稿；"
                    "请由 CRM 核实新联系人后创建新的待审批邮件")
        stamp=now_str()
        new=stamp if held else None
        import approval_draft_persistence as DRAFT_DB
        changed=DRAFT_DB.review_hold_cas(conn,email_id=email_id,uid=uid,held=held,stamp=stamp)
        if changed!=1:
            raise HTTPException(409,"邮件状态已改变，请刷新后重试")
        if not held:
            HELD_POLICY.record_manual_resume(conn,email_id,old,stamp)
        AUDIT.log_change(conn,"email_outbox",email_id,"review_held_at",old,new,
            reason=("本人挂起待审；不批准、不排程、不发送" if held else
                    "本人恢复待审；需要重新审批"),actor=uid)
        updated=conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone()
        return {"ok":True,"changed":1,"item":dict(updated)}
    return BUSINESS._tx(database,work)


def _rewrite_preview_context(conn,saved):
    """Expose ONLY review-facing fields for the signed owner of this draft.

    Do not expose raw provider audits, full evidence/receipt contents, arbitrary
    customer histories, secrets or internal mailbox/SMTP transport metadata.
    Without this small allowlist the UI cannot inherit the last user guidance.
    """
    try:
        meta=json.loads(saved.get("ai_metadata_json") or "{}")
    except (ValueError,TypeError):
        return {}
    if not isinstance(meta,dict):
        return {}
    prior=meta.get("review_rewrite") or {}
    if not isinstance(prior,dict):
        return {}
    old_id=str(prior.get("source_email_id") or "")
    if not re.fullmatch(r"EML-[0-9A-Za-z_-]+",old_id):
        return {}
    guidance=str(prior.get("user_guidance") or "")[:2000]
    inherited_from=""
    if not guidance:
        # Owner may rewrite an unsent draft several times. Recover the last
        # explicit instruction from the SAME customer, employee and frozen
        # mailbox, never another staff member's unapproved message.
        ancestor=old_id
        seen={str(saved.get("id") or "")}
        for _ in range(4):
            if ancestor in seen or not re.fullmatch(r"EML-[0-9A-Za-z_-]+",ancestor):
                break
            seen.add(ancestor)
            row=conn.execute(
                """SELECT ai_metadata_json FROM email_outbox
                   WHERE id=? AND customer_id=? AND sales_owner_user_id=?
                     AND mailbox_account_id=?""",
                (ancestor,saved.get("customer_id"),saved.get("sales_owner_user_id"),
                 saved.get("mailbox_account_id"))).fetchone()
            if not row:break
            try:old_meta=json.loads(row[0] or "{}")
            except (ValueError,TypeError):break
            old_rewrite=old_meta.get("review_rewrite") if isinstance(old_meta,dict) else None
            if not isinstance(old_rewrite,dict):break
            guidance=str(old_rewrite.get("user_guidance") or "")[:2000]
            if guidance:
                inherited_from=ancestor
                break
            ancestor=str(old_rewrite.get("source_email_id") or "")
    choice=meta.get("buyer_product_decision") or {}
    impact=meta.get("review_rewrite_impact") or {}
    if not isinstance(choice,dict):choice={}
    if not isinstance(impact,dict):impact={}
    return {
        "review_rewrite":{
            "source_email_id":old_id,
            "user_guidance":guidance,
            "user_guidance_inherited_from":inherited_from or None,
        },
        "buyer_product_decision":{
            "primary_product":str(choice.get("primary_product") or "")[:55],
            "pre_model_primary_product":str(
                choice.get("pre_model_primary_product") or "")[:55],
        },
        "buyer_product_provider_strategy":str(
            meta.get("buyer_product_provider_strategy") or "")[:700],
        "review_rewrite_impact":{
            "same_product_focus":(
                impact.get("same_product_focus")
                if isinstance(impact.get("same_product_focus"),bool) else None),
            "description":str(impact.get("description") or "")[:280],
        },
    }


def preview(conn,uid,email_id):
    """Read ONLY an employee's own frozen-mailbox draft for the original UI.

    A shared customer is not permission to read a colleague's email. The
    response deliberately excludes SMTP/transport internal details, raw
    attachment paths, private audit/provider metadata, and secret tokens.
    The attachment viewer separately validates actual stored ownership.
    """
    before,_mailbox=_mine(conn,uid,email_id)
    try:
        attachments=json.loads(before.get("attachments_json") or "[]")
    except (ValueError,TypeError) as exc:
        raise HTTPException(409,"邮件附件列表格式无效") from exc
    if not isinstance(attachments,list) or not all(isinstance(x,str) for x in attachments):
        raise HTTPException(409,"邮件附件列表格式无效")
    # Do not give a browser a private server file path, even though the
    # authenticated file-open API validates it before returning the bytes.
    file_names=[os.path.basename(p.replace("\\","/")).strip() for p in attachments]
    digest=EOS.compute_content_hash(before)
    release=PERSONAL_RELEASE.inspect(conn,uid,before["mailbox_account_id"])
    import multi_sales_legacy_approval_restore as LEGACY_RESTORE
    legacy_recoverable=LEGACY_RESTORE.eligible(conn,uid,before,release=release)
    has_intent=_has_personal_handoff(conn,email_id)
    handoff_state=None
    from database_access import table_exists
    if table_exists(conn,"personal_email_handoff_intents"):
        intent=conn.execute('''SELECT state FROM personal_email_handoff_intents
             WHERE email_id=? AND sales_owner_user_id=?''',(email_id,uid)).fetchone()
        handoff_state=intent['state'] if intent else None
    can_continue_handoff=bool(handoff_state in ('prepared','needs_reconcile')
        and not (conn.execute('''SELECT 1 FROM personal_email_immediate_intents
            WHERE email_id=?''',(email_id,)).fetchone() if table_exists(
            conn,"personal_email_immediate_intents") else None))
    voice_stage=("ongoing" if before.get("in_reply_to") or
                 before.get("reply_to_inbound_id") or
                 "followup" in str(before.get("ai_prompt_version") or "").lower()
                 else "first_touch")
    return {"id":before["id"],"customer_id":before["customer_id"],
        "ai_metadata":_rewrite_preview_context(conn,before),
        "human_voice_advisories":VOICE.human_voice_review(
            before.get("subject"),before.get("body_text"),
            stage=voice_stage),
        "contact_id":before.get("contact_id"),"task_id":before.get("task_id"),
        "to_addr":before.get("to_addr"),"cc":before.get("cc"),
        "subject":before.get("subject"),"body_text":before.get("body_text"),
        "body_html":before.get("body_html"),"status":before.get("status"),
        "approval_status":before.get("approval_status"),
        "content_hash":before.get("content_hash"),
        "approval_valid":(before.get("approval_status")=="approved" and
            before.get("approved_content_hash")==digest and
            before.get("content_hash")==digest and bool(digest)),
        "send_at_beijing":before.get("send_at_beijing"),
        "manual_send_time_override":LOCAL_HOURS.owner_manual_time(before),
        "mailbox_account_id":before["mailbox_account_id"],
        "attachments":file_names,"attachments_count":len(file_names),
        # Opaque, draft-local tokens: original absolute employee-private
        # paths never leave this authenticated read-only endpoint.
        "attachment_items":[{"ref":f"existing:{index}","name":name}
                            for index,name in enumerate(file_names)],
        "send_available":bool(release["immediate_send_available"]
            and not has_intent and before.get("reply_to_inbound_id")
            and not before.get("send_at_beijing")
            and before.get("status")=="approved"
            and before.get("approval_status")=="approved"
            and before.get("approved_content_hash")==digest),
        "legacy_approval_restorable":legacy_recoverable,
        "personal_handoff_state":handoff_state,
        "approval_available":bool((release["approval_available"] or legacy_recoverable)
            and not has_intent
            and before.get("status") in ("draft","awaiting_approval")),
        "schedule_available":bool(release["schedule_available"]
            and (not has_intent or can_continue_handoff)
            and before.get("status")=="approved"
            and before.get("approval_status")=="approved"
            and before.get("approved_content_hash")==digest
            and before.get("content_hash")==digest),
        "immediate_send_available":release["immediate_send_available"],
        "approval_block_reason":(
            "" if legacy_recoverable else release["approval_block_reason"]),
        "schedule_block_reason":release["schedule_block_reason"],
        "scope":"signed_employee_own_mailbox","read_only":True}


def _emails(value,*,allow_many):
    if not value:return
    emails=[v for _,v in getaddresses([value])]
    if not emails or (not allow_many and len(emails)!=1):
        raise HTTPException(422,"邮箱地址格式不正确")
    for address in emails:
        if not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+\.[^\s@,;<>]+",address):
            raise HTTPException(422,"邮箱地址格式不正确")


def _verified_thread_edit(conn,before,submitted,account):
    """Rebuild a reply from its original inbound, NEVER from an arbitrary Re:.

    The existing mailbox, correspondent, contact and task are immutable.
    Editing the new authored text retains Message-ID ancestry and a visible
    quote regenerated from the actual, same-account received message.
    """
    inbound_id=before.get("reply_to_inbound_id")
    if not inbound_id:
        raise HTTPException(409,"跟进引用缺少可核验的原始收件记录；请由原版线程修复功能处理")
    inbound_row=conn.execute("SELECT * FROM email_inbound WHERE id=?",(inbound_id,)).fetchone()
    if not inbound_row:
        raise HTTPException(409,"关联原邮件已不存在，拒绝破坏原线程")
    parent=dict(inbound_row)
    if (parent.get("customer_id")!=before["customer_id"] or
         parent.get("mailbox_account_id")!=before["mailbox_account_id"] or
         str(parent.get("from_addr") or "").strip().casefold()!=
         str(before.get("to_addr") or "").strip().casefold()):
        raise HTTPException(409,"原邮件所属客户、个人邮箱或收件人不匹配")
    # The physical IMAP account attribution alone is not enough if historical
    # data was wrongly backfilled. The parent To/CC must also contain the
    # current employee's actual mailbox. Ambiguous BCC replies need manual
    # reconciliation rather than silently quoting an Alex-addressed email.
    try:
        recipients=json.loads(parent.get("to_json") or "[]")
        copied=json.loads(parent.get("cc_json") or "[]")
    except (ValueError,TypeError) as exc:
        raise HTTPException(409,"原始来信收件人记录不可验证") from exc
    if not isinstance(recipients,list) or not isinstance(copied,list):
        raise HTTPException(409,"原始来信收件人格式不正确")
    addressed={addr.casefold() for name,addr in getaddresses(
        [str(v) for v in recipients+copied]) if addr}
    if account["address_normalized"].casefold() not in addressed:
        raise HTTPException(409,"原来信 To/CC 不包含当前员工邮箱，拒绝构造回复")
    message_id,refs=ERB.reply_thread_fields(parent)
    if not message_id:
        raise HTTPException(409,"原邮件缺少真实 Message-ID")
    if before.get("in_reply_to") and before["in_reply_to"]!=message_id:
        raise HTTPException(409,"已存储的原线程标识与真实来信不一致")
    if before.get("references_json") not in (None,"","[]"):
        try:stored_refs=json.loads(before["references_json"])
        except (ValueError,TypeError) as exc:
            raise HTTPException(409,"原邮件引用链损坏") from exc
        if stored_refs!=refs:
            raise HTTPException(409,"草稿 References 与实际收到的父邮件不一致")
    # Subject, CC and the future dispatch time are editable outbound fields;
    # none of them changes the proven inbound correspondent or RFC ancestry
    # (In-Reply-To / References remain locked). Any edit updates content_hash
    # and requires fresh human approval before sending.
    for key in ("contact_id","task_id","to_addr"):
        if key in submitted and (submitted[key] or None)!=(before.get(key) or None):
            raise HTTPException(409,"回复邮件不能在编辑正文时改变原联系人、收件人或线程元数据")
    # Attachment additions/changes likewise do not affect RFC ancestry.
    # edit() resolves existing:index tokens and validates every attachment
    # against the signed employee's private attachment store.
    if "body_text" not in submitted or submitted["body_text"]==before.get("body_text"):
        return {}
    try:signature=MAIL.signature_snapshot(conn,account["id"])
    except MAIL.MailboxIdentityError as exc:
        raise HTTPException(409,"本人邮箱签名未设置") from exc
    authored=ERB.editable_reply_text(submitted["body_text"] or "").strip()
    personal=signature["signature_text"].strip()
    if authored.endswith(personal):authored=authored[:-len(personal)].rstrip()
    if not authored:
        raise HTTPException(409,"回复正文不能留空")
    if authored.count("Best regards,")+personal.count("Best regards,")>1:
        raise HTTPException(409,"重复落款；请保留本人签名一次")
    fresh_text=ERB.build_reply_body(authored,parent,signature_text=personal)
    fresh_html=ERB.build_reply_html(authored,parent,
        signature_text=personal,signature_html=signature["signature_html"])
    if not ERB.has_matching_parent_quote(fresh_text,fresh_html,parent):
        raise HTTPException(409,"生成的新正文未包含可验证的直接父邮件引用")
    stale=conn.execute("""SELECT 1 FROM email_reply_analysis
          WHERE reply_outbox_id=? AND status='stale' LIMIT 1""",(before["id"],)).fetchone()
    if stale:
        raise HTTPException(409,"该回复草稿已经过期，禁止编辑旧线程")
    return {"body_text":fresh_text,"body_html":fresh_html,
        "reply_to_inbound_id":inbound_id,"in_reply_to":message_id,
        "references_json":json.dumps(refs,ensure_ascii=False),
        "signature_snapshot_hash":signature["snapshot_hash"]}


def _verified_outbound_followup_body_edit(conn,before,submitted,account):
    """Edit only newly authored text in a reply to an actually SENT email.

    An outbound follow-up has no inbound ID. The existing strict outbound
    parent proof, not an invented inbound record, establishes its RFC parent.
    """
    parent=SENT_PARENT.exact_parent(conn,before)
    if not parent:
        raise HTTPException(409,"跟进原始已发邮件或引用不可验证，拒绝修改正文；可单独修改发送时间")
    try:signature=MAIL.signature_snapshot(conn,account["id"])
    except MAIL.MailboxIdentityError as exc:
        raise HTTPException(409,"本人邮箱签名未设置") from exc
    authored=ERB.editable_reply_text(submitted["body_text"] or "").strip()
    personal=signature["signature_text"].strip()
    if authored.endswith(personal):authored=authored[:-len(personal)].rstrip()
    if not authored:
        raise HTTPException(409,"跟进正文不能留空")
    if authored.count("Best regards,")+personal.count("Best regards,")>1:
        raise HTTPException(409,"重复落款；请保留本人签名一次")
    # Build a visible quote from the verified SENT source. No additional
    # inbound message, sender identity or RFC ancestor is fabricated.
    quoted_parent={
        "from_addr":account["address_normalized"],
        "received_at_bj":parent.get("sent_at"),
        "to_json":json.dumps([parent["to_addr"]],ensure_ascii=False),
        "subject":parent.get("subject"),
        "body_text":parent.get("body_text"),
        "body_html":parent.get("body_html"),
    }
    fresh_text=ERB.build_reply_body(authored,quoted_parent,signature_text=personal)
    fresh_html=ERB.build_reply_html(authored,quoted_parent,
        signature_text=personal,signature_html=signature["signature_html"])
    if (not ERB.has_matching_parent_quote(fresh_text,fresh_html,quoted_parent)
            or not SENT_PARENT.exact_parent(conn,{**before,
                "body_text":fresh_text,"body_html":fresh_html})):
        raise HTTPException(409,"重建跟进正文时无法保留可验证的原邮件引用")
    return {"body_text":fresh_text,"body_html":fresh_html,
            "signature_snapshot_hash":signature["snapshot_hash"]}


def _thread_authored_changed(before,submitted):
    """The UI submits a reply without its original visible quote each save."""
    if "body_text" not in submitted:return False
    old=ERB.editable_reply_text(before.get("body_text") or "").strip()
    new=ERB.editable_reply_text(submitted["body_text"] or "").strip()
    return old!=new


def _has_personal_handoff(conn,email_id):
    # Older isolated fixture databases predate the opt-in personal schema.
    # A missing migration never permits dispatch (writer requires the table),
    # but must not turn ordinary draft editing into an authentication 401.
    from database_access import table_exists
    for table in ("personal_email_handoff_intents","personal_email_immediate_intents"):
        if table_exists(conn,table):
            if conn.execute("SELECT 1 FROM "+table+" WHERE email_id=?",
                            (email_id,)).fetchone():
                return True
    return False


def delete(database,uid,email_id):
    """Owner-scoped delete of a strictly unapproved, unsent personal draft.

    A soft cancellation retains the original EML ID and evidence/approval
    history, while removing it from all active queues. Customer Intake
    first-touch is explicitly requeued for fresh procurement selection and
    new AI Provider drafting, never automagically approved or sent.
    """
    def work(conn):
        before,_account=_mine(conn,uid,email_id)
        if before["status"] not in ("draft","awaiting_approval"):
            raise HTTPException(409,"只允许删除未批准、未发送的草稿")
        if (before.get("approval_status") not in (None,"pending","awaiting_approval")
                or before.get("approved_at") or before.get("approved_content_hash")):
            raise HTTPException(409,"已批准过的邮件需按撤销流程处理")
        if (before.get("sent_at") or before.get("scheduled_at")
                or before.get("smtp_message_id") or before.get("email_mcp_msgid")
                or before.get("crm_event_id") or before.get("review_held_at")
                or _has_personal_handoff(conn,email_id)):
            raise HTTPException(409,"邮件已有发件/排程/线程交接记录，禁止直接删除")
        now=now_str()
        updated=conn.execute(
            """UPDATE email_outbox SET status='cancelled',
               approval_status='revoked',approved_at=NULL,
               approved_by=NULL,approved_content_hash=NULL,
               send_at_beijing=NULL,send_at_utc=NULL,
               updated_at=?
               WHERE id=? AND status IN ('draft','awaiting_approval')
                 AND approved_at IS NULL AND sent_at IS NULL
                 AND scheduled_at IS NULL AND smtp_message_id IS NULL""",
            (now,email_id)).rowcount
        if updated!=1:
            raise HTTPException(409,"草稿已变化，请刷新重试")
        import lanjing_deleted_first_touch_recovery as RECOVERY
        recovery=RECOVERY.on_deleted(conn,before)
        try:meta=json.loads(before.get("ai_metadata_json") or "{}")
        except (TypeError,ValueError):meta={}
        if (isinstance(meta,dict)
                and meta.get("workflow")=="lanjing-intake-timeboxed-first-touch-v1"
                and not recovery.get("requeued")):
            raise HTTPException(409,
                "首封任务状态已变化，旧稿未删除："+str(recovery.get("reason") or "unknown"))
        AUDIT.log_change(
            conn,"email_outbox",email_id,"deleted",
            before.get("subject") or before.get("to_addr") or "draft",
            "cancelled_unapproved_for_audit",
            reason="员工本人删除未批准草稿；保留历史，失效旧审核；不调用SMTP",
            actor=uid)
        return {"ok":True,"deleted":email_id,
                "audit_retained":True,"first_touch_recovery":recovery,
                "sent":False,"approved":False}
    return BUSINESS._tx(database,work)


def edit(database,uid,email_id,payload:DraftPatchIn):
    submitted=payload.model_dump(exclude_unset=True)
    submitted.pop("reason",None)
    expected_hash=submitted.pop("expected_content_hash",None)
    manual_time_choice=submitted.pop("manual_send_time_override",None)
    if manual_time_choice is not None and "send_at_beijing" not in submitted:
        raise HTTPException(422,"人工时间确认必须与北京时间一起提交")
    if not submitted:raise HTTPException(422,"邮件草稿没有修改内容")
    def work(conn):
        before,account=_mine(conn,uid,email_id)
        if _has_personal_handoff(conn,email_id):
            raise HTTPException(409,"个人邮件已建立持久交接意图，不能编辑")
        if before["status"] not in ("draft","awaiting_approval","approved"):
            raise HTTPException(409,"邮件不在可编辑状态")
        if (before.get("scheduled_at") or before.get("review_held_at")
                or before.get("email_mcp_msgid") or before.get("smtp_message_id")
                or before.get("sent_at") or before.get("crm_event_id")):
            raise HTTPException(409,"邮件已挂起、排程或进入发送阶段，不能直接编辑")
        current_hash=EOS.compute_content_hash(before)
        if before.get("content_hash") and before["content_hash"]!=current_hash:
            raise HTTPException(409,"草稿版本校验异常，请核对内容")
        if expected_hash is not None and (not before.get("content_hash")
                                          or expected_hash!=current_hash):
            raise HTTPException(409,"草稿已由其他操作修改；请关闭旧编辑窗口并重新加载最新版本")
        data={}
        is_thread=bool(before.get("reply_to_inbound_id") or before.get("in_reply_to")
                       or before.get("references_json") not in (None,"","[]"))
        if is_thread:
            # Subject/time/CC/attachment edits do not alter RFC In-Reply-To/References:
            # outbound follow-ups and inbound replies keep their verified thread parent.
            for key in ("contact_id","task_id","to_addr"):
                if key in submitted and (submitted[key] or None)!=(before.get(key) or None):
                    raise HTTPException(409,
                        "回复邮件不能在编辑时改变原联系人、收件人或线程元数据")
            if _thread_authored_changed(before,submitted):
                data.update(_verified_thread_edit(conn,before,submitted,account)
                    if before.get("reply_to_inbound_id") else
                    _verified_outbound_followup_body_edit(conn,before,submitted,account))
        for key in ("contact_id","task_id"):
            if key in submitted:
                ref=submitted[key]
                if ref and not conn.execute("SELECT 1 FROM "+
                      ("contacts" if key=="contact_id" else "tasks")+
                      " WHERE id=? AND customer_id=?",(ref,before["customer_id"])).fetchone():
                    raise HTTPException(422,"联系人或任务不属于该客户")
                data[key]=ref
        for key in ("to_addr","cc","subject","send_at_beijing"):
            if key in submitted:
                data[key]=(submitted[key] or "").strip() or None
        if "subject" in data and not data["subject"]:
            raise HTTPException(422,"邮件主题不能为空")
        _emails(data.get("to_addr"),allow_many=False)
        _emails(data.get("cc"),allow_many=True)
        if "send_at_beijing" in data and data["send_at_beijing"]:
            try:datetime.fromisoformat(data["send_at_beijing"].replace(" ","T"))
            except ValueError as exc:raise HTTPException(422,"预约时间格式错误") from exc
        if "attachments" in submitted:
            chosen=submitted["attachments"] or []
            if len(chosen)>10 or len(set(chosen))!=len(chosen):
                raise HTTPException(422,"邮件附件最多 10 个，不可重复")
            try:
                existing=json.loads(before.get("attachments_json") or "[]")
            except (TypeError,ValueError) as exc:
                raise HTTPException(409,"当前附件记录无法可靠读取") from exc
            if not isinstance(existing,list) or not all(isinstance(p,str) for p in existing):
                raise HTTPException(409,"当前附件记录格式错误")
            paths=[]
            for candidate in chosen:
                if re.fullmatch(r"existing:(0|[1-9][0-9]*)",candidate):
                    index=int(candidate.split(":",1)[1])
                    if index>=len(existing):
                        raise HTTPException(409,"引用的旧附件已不存在；请重新打开邮件")
                    candidate=existing[index]
                paths.append(str(PERSONAL_FILES.authorize_attachment(uid,candidate)))
            if len(set(paths))!=len(paths):
                raise HTTPException(422,"邮件附件不能重复引用同一个文件")
            data["attachments_json"]=json.dumps(paths,ensure_ascii=False)
        if not is_thread and "body_text" in submitted and (
                submitted["body_text"]!=before.get("body_text")
                or not before.get('sender_identity_hash')
                or not before.get('signature_snapshot_hash')):
            try:signature=MAIL.signature_snapshot(conn,account["id"])
            except MAIL.MailboxIdentityError as exc:
                raise HTTPException(409,"请先保存当前账号的独立邮件签名") from exc
            new_text=submitted["body_text"] or ""
            sig=signature["signature_text"].strip()
            if not sig:
                raise HTTPException(409,"当前账号的邮件签名为空")
            authored=(new_text.rstrip()[:-len(sig)].rstrip() if
                     new_text.rstrip().endswith(sig) else new_text.rstrip())
            if not authored:
                raise HTTPException(409,"邮件正文不能为空")
            best_regards=authored.count("Best regards,")+sig.count("Best regards,")
            if best_regards==0:
                authored+="\n\nBest regards,"
            elif best_regards!=1:
                raise HTTPException(409,"邮件必须且只能包含一次 Best regards, 落款")
            data["body_text"]=authored+"\n\n"+sig
            data["body_html"]=("<div>"+html.escape(authored).replace("\n","<br>" )+
                              "</div>"+signature["signature_html"])
            data["signature_snapshot_hash"]=signature["snapshot_hash"]
            # Account-less drafts migrated from the retired 4192 route had
            # no personal sender/sig snapshots. Only an authenticated owner
            # editing and SAVING the current message may re-freeze them;
            # never synthesize an approval or queue a physical job here.
            data["sender_identity_hash"]=MAIL.sender_snapshot_hash(account)
        elif is_thread and 'signature_snapshot_hash' in data:
            # A verified same-mailbox reply edit rebuilt from the actual
            # inbound Message-ID has just frozen a current signature.
            data['sender_identity_hash']=MAIL.sender_snapshot_hash(account)
        after={**before,**data}
        if manual_time_choice is not None:
            try:
                meta=json.loads(before.get("ai_metadata_json") or "{}")
                if not isinstance(meta,dict):raise ValueError("invalid metadata")
            except (TypeError,ValueError) as exc:
                raise HTTPException(409,"草稿元数据无法可靠读取") from exc
            previous=meta.get("owner_manual_send_time")
            marker_changed=False
            if manual_time_choice:
                if not after.get("send_at_beijing"):
                    raise HTTPException(422,"请先填写人工指定的北京时间")
                marker={"source":"crm_authenticated_editor","owner":uid,
                    "beijing_time":after["send_at_beijing"]}
                if not (isinstance(previous,dict) and all(
                        previous.get(k)==v for k,v in marker.items())
                        and previous.get("confirmed_at")):
                    meta["owner_manual_send_time"]={**marker,"confirmed_at":now_str()}
                    marker_changed=True
            else:
                if "owner_manual_send_time" in meta:
                    meta.pop("owner_manual_send_time")
                    marker_changed=True
            if marker_changed:
                data["ai_metadata_json"]=json.dumps(meta,ensure_ascii=False)
                after["ai_metadata_json"]=data["ai_metadata_json"]
        if "to_addr" in submitted or "cc" in submitted:
            # Signed 4193 edits have the same human-recipient authority as
            # the legacy editor. Keep the exact selected envelope for approval.
            try:
                meta=json.loads(after.get("ai_metadata_json") or "{}")
                if not isinstance(meta,dict):raise ValueError("invalid metadata")
            except (TypeError,ValueError) as exc:
                raise HTTPException(409,"草稿元数据无法可靠读取") from exc
            addresses=EOS.recipient_addresses(after)
            existing=meta.get("manual_recipient_authorization")
            if not (isinstance(existing,dict)
                    and existing.get("source")=="crm_user_editor"
                    and set(existing.get("addresses") or [])==set(addresses)):
                meta["manual_recipient_authorization"]={
                    "source":"crm_user_editor","actor":uid,
                    "addresses":addresses,"at":now_str(),
                }
                data["ai_metadata_json"]=json.dumps(meta,ensure_ascii=False)
                after["ai_metadata_json"]=data["ai_metadata_json"]
        new_hash=EOS.compute_content_hash(after)
        updates={key:value for key,value in data.items() if before.get(key)!=value}
        approval_changed=bool(updates) and (new_hash!=current_hash or
            any(key in updates for key in (
                "contact_id","task_id","ai_metadata_json")))
        if approval_changed:
            updates.update(content_hash=new_hash,status="awaiting_approval",
                approval_status="awaiting_approval",approved_at=None,
                approved_by=None,approved_by_user_id=None,
                approved_content_hash=None)
        if not updates:return {"ok":True,"changed":0,"item":before}
        updates["updated_at"]=now_str()
        conn.execute("UPDATE email_outbox SET "+",".join(k+"=?" for k in updates)+
                     " WHERE id=?",[*updates.values(),email_id])
        if "send_at_beijing" in data and set(data)<={
                "send_at_beijing","ai_metadata_json"} and new_hash!=current_hash:
            # Date/time belongs to content_hash but does not change the HTML
            # or any tracking token. Keep both hashes aligned in this same
            # owner-scoped draft transaction, without granting approval.
            ENG.rebind_on_schedule_edit(
                conn,before,{**after,"content_hash":new_hash},uid)
        AUDIT.log_changes(conn,"email_outbox",email_id,before,updates,
                          reason=payload.reason or "当前员工原版邮件草稿编辑（未发送）",actor=uid)
        updated=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",(email_id,)).fetchone())
        updated["approval_valid"]=EOS.approval_valid(updated)
        return {"ok":True,"changed":len(updates),"approval_invalidated":approval_changed,
                "item":updated,"email_sent":False}
    return BUSINESS._tx(database,work)



def _next_local_plan(conn,before):
    import email_local_hours_policy as LOCAL_HOURS
    customer=conn.execute("SELECT id,country,tz,owner_user_id FROM customers WHERE id=?",
                          (before["customer_id"],)).fetchone()
    return LOCAL_HOURS.next_plan(
        dict(customer) if customer else None,
        conn=conn,
        to_addr=before.get("to_addr"),
        mailbox_account_id=before.get("mailbox_account_id"),
        owner_user_id=before.get("sales_owner_user_id"),
        exclude_email_id=before.get("id"),
    )


def suggest_local_time(conn,uid,email_id):
    """Read-only employee-scoped suggestion for the draft editor.

    The browser fills the proposed Beijing time; only an explicit subsequent
    draft save can change the email or invalidate its existing approval.
    """
    before,_=_mine(conn,uid,email_id)
    if before["status"] not in ("draft","awaiting_approval","approved"):
        raise HTTPException(409,"邮件不在可编辑状态")
    if _has_personal_handoff(conn,email_id) or any(before.get(field) for field in
            ("scheduled_at","sent_at","email_mcp_msgid","smtp_message_id",
             "crm_event_id","review_held_at")):
        raise HTTPException(409,"邮件已进入排程或交接阶段，不能修改时间")
    try:plan=_next_local_plan(conn,before)
    except (ValueError,TypeError,OverflowError) as exc:
        raise HTTPException(409,"客户国家或时区不足以计算最近工作时间") from exc
    return {"email_id":email_id,"send_at_beijing":plan["send_at_beijing"],
            "send_local":plan["send_local"],"tz":plan["tz"],
            "reason":plan["reason"],"read_only":True,"updated":False}


def refresh_local_time(database,uid,email_id,expected_content_hash:str):
    """Owner-only safe draft time refresh, including actual replies; no dispatch."""
    import email_local_hours_policy as LOCAL_HOURS

    def work(conn):
        before,_=_mine(conn,uid,email_id)
        if (before["status"] not in ("draft","awaiting_approval","approved")
                or before.get("review_held_at")
                or _has_personal_handoff(conn,email_id)
                or any(before.get(field) for field in
                       ("scheduled_at","sent_at","email_mcp_msgid",
                        "smtp_message_id","crm_event_id"))):
            raise HTTPException(409,"邮件已挂起或进入交接/发送阶段，不能重新排期")
        digest=EOS.compute_content_hash(before)
        if before.get("content_hash")!=digest or expected_content_hash!=digest:
            raise HTTPException(409,"草稿版本已改变，请刷新页面")
        if before.get("send_at_beijing"):
            if LOCAL_HOURS.is_development(before):
                if not LOCAL_HOURS.plan_errors(conn,before,"schedule"):
                    raise HTTPException(409,"当前计划时间仍有效，无需修改")
            else:
                try:
                    planned=datetime.fromisoformat(str(before["send_at_beijing"]).replace("T"," "))
                    if planned.tzinfo is not None:raise ValueError("offset not allowed")
                except (ValueError,TypeError,OverflowError) as exc:
                    raise HTTPException(409,"当前回复计划时间格式无效，请在编辑器手动设置") from exc
                if planned.replace(tzinfo=LOCAL_HOURS.BJ)>datetime.now(
                        LOCAL_HOURS.BJ)+timedelta(minutes=2):
                    raise HTTPException(409,"当前计划时间尚未过期，无需更新")
        try:plan=_next_local_plan(conn,before)
        except (ValueError,TypeError,OverflowError) as exc:
            raise HTTPException(409,"客户国家或时区不足以计算工作时间") from exc
        old_time=before.get("send_at_beijing")
        new_time=plan["send_at_beijing"]
        if old_time==new_time:
            raise HTTPException(409,"无法计算不同的新时间")
        try:
            metadata=json.loads(before.get("ai_metadata_json") or "{}")
            if not isinstance(metadata,dict):raise ValueError("invalid metadata")
        except (ValueError,TypeError) as exc:
            raise HTTPException(409,"草稿元数据无法可靠读取") from exc
        metadata.update({"local_send_policy":LOCAL_HOURS.POLICY,
            "planned_client_local":plan["send_local"],"local_timezone":plan["tz"],
            "local_send_reason":plan["reason"],"dispatch_authorized":False,
            "tz_inferred":bool(plan.get("inferred_tz")),
            "tz_source":plan.get("tz_source") or "customer_field",
            "schedule_fallback_default":plan.get("tz_source")=="fallback_default_europe_berlin",
            "requires_human_reapproval_due_to_time_change":
                before["status"]=="approved"})
        metadata.pop("send_schedule_pending_timezone",None)
        metadata.pop("send_schedule_note",None)
        # An automated work-hours replan is not the owner's chosen slot.
        metadata.pop("owner_manual_send_time",None)
        changed={**before,"send_at_beijing":new_time}
        new_hash=EOS.compute_content_hash(changed)
        updated=conn.execute("""UPDATE email_outbox SET
            send_at_beijing=?,content_hash=?,ai_metadata_json=?,
            status='awaiting_approval',approval_status='awaiting_approval',
            approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
            approved_by_user_id=NULL,updated_at=?
            WHERE id=? AND sales_owner_user_id=? AND status=?
              AND content_hash=? AND COALESCE(send_at_beijing,'')=?""",
            (new_time,new_hash,json.dumps(metadata,ensure_ascii=False),now_str(),
             email_id,uid,before["status"],digest,old_time or "")).rowcount
        if updated!=1:
            raise HTTPException(409,"草稿被并发修改，请刷新")
        # This route previously changed the content hash without moving the
        # tracking manifest. A clean time-only edit must keep both frozen
        # hashes aligned; a previously corrupted manifest stays held until
        # the owner explicitly prepares a fresh tracking preview.
        ENG.rebind_on_schedule_edit(
            conn,before,{**changed,"content_hash":new_hash},uid)
        AUDIT.log_change(conn,"email_outbox",email_id,"send_at_beijing",
            old_time,new_time,reason="本人刷新客户工作时间；仍须人工批准，不排程不发送",
            actor=uid)
        return {"ok":True,"updated":True,"email_id":email_id,
            "send_at_beijing":new_time,"send_local":plan["send_local"],
            "tz":plan["tz"],"status":"awaiting_approval",
            "requires_reapproval":True,"remote_queued":False,"email_sent":False}
    return BUSINESS._tx(database,work,lock_wait=30)


def revoke_in_tx(store,uid,email_id,payload:RevokeIn):
    before,_=store.mine(uid,email_id)
    if store.has_handoff(email_id):
        raise HTTPException(409,"交接后须确认远端状态，不可直接撤销")
    if before["status"] not in ("draft","awaiting_approval","approved"):
        raise HTTPException(409,"不可撤销已安排或已发送的邮件")
    if before.get("approved_content_hash") is None and before.get("approval_status")!="approved":
        return {"ok":True,"changed":0,"email_sent":False}
    updates=dict(status="awaiting_approval",approval_status="awaiting_approval",
        approved_content_hash=None,approved_at=None,approved_by=None,
        approved_by_user_id=None,updated_at=now_str())
    store.revoke(uid,email_id,before,updates,payload.reason or "当前员工撤销本人邮件版本批准")
    return {"ok":True,"changed":1,"email_sent":False}


def revoke(database,uid,email_id,payload:RevokeIn):
    from manual_draft_repository import ManualDraftRepository
    return BUSINESS._tx(database,lambda conn:revoke_in_tx(ManualDraftRepository(conn),uid,email_id,payload))


def approve(database,uid,email_id,payload:ApprovalIn):
    """Fail closed until employee-specific commercial gates are integrated.

    Reusing the legacy global Alex approval handler is explicitly forbidden:
    it could reference the wrong country, signature or original email thread.
    """
    if os.environ.get("CRM_PERSONAL_APPROVAL_RELEASE_ENABLED")=="1":
        import multi_sales_personal_writer_m651 as WRITER
        return WRITER.approve(database,uid,email_id,payload)
    def work(conn):
        before,_=_mine(conn,uid,email_id)
        if EOS.compute_content_hash(before)!=payload.expected_content_hash:
            raise HTTPException(409,"邮件内容已变化，请刷新并重新审核")
        from multi_sales_original_approval_m634 import inspect as PREVIEW
        preflight=PREVIEW(conn,uid,email_id,expected_content_hash=payload.expected_content_hash)
        blockers=preflight["blocking_reasons"]
        if blockers:
            raise HTTPException(409,"；".join(blockers[:8]))
        raise HTTPException(409,"独立邮箱业务门禁已通过，但个人 SMTP 发件和实际发送授权尚未正式上线；目前只可审核预览，不能批准发出")
    return BUSINESS._tx(database,work)
