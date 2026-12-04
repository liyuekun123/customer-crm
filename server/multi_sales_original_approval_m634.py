"""Iris original CRM approval preflight: zero writes and zero SMTP calls.

Reuse the SAME business rule modules used by Alex's original router. Unlike
the approval mutation endpoint, this diagnostic is safe before outbound
transport commissioning: it NEVER marks a draft approved or scheduled.
"""
from __future__ import annotations

import json

import email_outbox_service as EOS
import email_engagement_service as ENG
import email_local_hours_policy as HOURS
import email_attachment_service as ATTACH
import lanjing_initial_outreach_service as INITIAL
import ai_reply_clarification_service as CLARIFICATION
import commercial_request_coverage_service as COVERAGE
import multi_sales_email_policy as POLICY
import multi_sales_mailbox as MAIL
import email_reply_builder as THREAD
import luoke_business_context as BRAND
import multi_sales_original_draft_m632 as DRAFT
import multi_sales_personal_release_m672 as PERSONAL_RELEASE
import multi_sales_sent_parent_proof as SENT_PARENT


def thread_errors(conn,row,*,repository=None):
    """Original thread gates, independent of transport or approval authority."""
    from approval_evidence_repository import EvidenceRepository
    store=repository or EvidenceRepository(conn)
    reasons=[]
    def append(items):reasons.extend(x for x in items if x not in reasons)
    if (not row.get('reply_to_inbound_id') and
            (row.get('in_reply_to') or
             row.get('references_json') not in (None,'','[]'))
            and not SENT_PARENT.exact_parent(conn,row,repository=store)):
        append(['邮件回复引用未匹配同一客户、联系人及本人邮箱的真实已发送邮件；禁止批准'])
    if row.get("reply_to_inbound_id"):
        parent=store.inbound_parent(row["reply_to_inbound_id"])
        if not parent:
            append(["回复的原始来信不存在"])
        else:
            inbound=dict(parent)
            if (inbound.get("mailbox_account_id")!=row["mailbox_account_id"] or
                inbound.get("customer_id")!=row["customer_id"] or
                inbound.get("message_id")!=row.get("in_reply_to")):
                append(["原线程与当前员工邮箱/客户/Message-ID 不匹配"])
            if not THREAD.has_matching_parent_quote(row.get("body_text"),row.get("body_html"),inbound):
                append(["回复正文缺少与真实父邮件一致的可见引用"])
            message_id,refs=THREAD.reply_thread_fields(inbound)
            try:stored=json.loads(row.get("references_json") or "[]")
            except (ValueError,TypeError):stored=[]
            if not message_id or stored!=refs:
                append(["References 未严格对应原始父邮件"])

    return reasons


def inspect(conn,uid,email_id,expected_content_hash:str=""):
    row,account=DRAFT._mine(conn,uid,email_id)
    return inspect_row(conn,uid,row,expected_content_hash)

def inspect_row(conn,uid,row,expected_content_hash="",*,repository=None,identity_repository=None,knowledge=None,health_reader=None):
    """Caller authenticates and owns the transaction; never grants write access."""
    email_id=row["id"]
    reasons=[]
    def append(messages):
        for message in messages or []:
            if message and str(message) not in reasons:reasons.append(str(message))
    try:
        ENG.require_consistent(conn, row,repository=repository)
    except ENG.EngagementError as exc:
        if repository is not None or not ENG.schedule_only_repairable(conn,row):
            append(["追踪邮件的审批快照已失效：" + str(exc)])

    digest=EOS.compute_content_hash(row)
    if row.get("content_hash")!=digest:
        append(["正式邮件内容哈希与当前正文不一致，请重新保存草稿"])
    if expected_content_hash and expected_content_hash!=digest:
        append(["审核页面的内容版本已过期，请刷新"])
    if row.get("status") not in ("draft","awaiting_approval","approved"):
        append(["邮件已进入发送或终结阶段，不能重新审批"])
    if row.get("review_held_at"):
        append(["邮件已挂起；请先恢复待审核"])
    if not row.get("to_addr") or not row.get("subject") or not row.get("body_text"):
        append(["必须填写有效的收件人、主题和正文"])
    import qev_delivery_policy as QEV_DELIVERY
    append(QEV_DELIVERY.errors(conn,row,repository=repository))
    if BRAND.PUBLIC_BRAND!="lanjing":
        append(["正式运行环境不是澜晶品牌配置，禁止邮箱审批"])

    try:MAIL.validate_outbox_account(conn,row,repository=identity_repository)
    except MAIL.MailboxIdentityError as exc:
        append(["独立发信邮箱/负责人/签名冻结校验未通过："+str(exc)])
    try:
        snapshot=MAIL.signature_snapshot(conn,row["mailbox_account_id"],repository=identity_repository)
        if (snapshot["signature_text"] not in (row.get("body_text") or "") or
            snapshot["signature_html"] not in (row.get("body_html") or "")):
            append(["正文未包含当前员工独立签名的完整纯文本及 HTML 版本"])
    except MAIL.MailboxIdentityError as exc:
        append(["员工独立签名不可用："+str(exc)])
    if not row.get("sender_identity_hash") or not row.get("signature_snapshot_hash"):
        append(["邮件缺少发件身份或签名版本锁定信息"])

    append(thread_errors(conn,row,repository=repository))

    # All existing original approval rule families, not a custom shortcut.
    checks=(
        ("客户联系与国家策略",lambda:INITIAL.approval_errors(conn,row,
                                         confirmed_country_exception=False,repository=repository,knowledge=knowledge)),
        ("产品技术主张",lambda:EOS.mandatory_ai_source_errors(row,conn,repository=repository)),
        ("任务用途",lambda:EOS.task_purpose_errors(conn,row,repository=repository)),
        ("正文落款",lambda:EOS.outbound_closing_errors(row,conn=conn,identity_repository=identity_repository)),
        ("客户要求澄清",lambda:CLARIFICATION.approval_errors(conn,row,repository=repository)),
        ("商业询盘覆盖",lambda:COVERAGE.approval_errors(conn,row,repository=repository)),
        ("个人邮箱身份",lambda:POLICY.approval_identity_errors(conn,row,identity_repository=identity_repository,repository=repository)),
        ("客户当地发送时间",lambda:HOURS.plan_errors(conn,row,"approve",repository=repository)),
        ("附件安全",lambda:ATTACH.validation_errors(row,conn=conn,repository=repository)),
    )
    for title,check in checks:
        try:append(check())
        except Exception:
            import logging
            logging.getLogger(__name__).exception("approval preflight check failed: %s (%s)", title, email_id)
            append([title+"无法完成可靠验证，邮件保持待审核"])
    if row.get("contact_id"):
        from approval_evidence_repository import EvidenceRepository
        contact=(repository or EvidenceRepository(conn)).linked_contact(row["contact_id"])
        if not contact or contact["customer_id"]!=row["customer_id"] or contact["is_do_not_send"]:
            append(["关联联系人不存在、不属于此客户或已被禁止发信"])

    # This step deliberately cannot approve even a passing diagnostic: SMTP
    # job rechecks and personal workflow authorization are commissioned
    # separately. An Alex worker must never see an Iris 'approved' row yet.
    release=PERSONAL_RELEASE.inspect(conn,uid,row["mailbox_account_id"],repository=identity_repository,health_reader=health_reader)
    return {"ok":True,"email_id":email_id,"scope":"current_employee_mailbox_only",
            "content_hash":digest,"business_checks_passed":not bool(reasons),
            "blocking_reasons":reasons,
            "approval_enabled":release["approval_available"],
            "schedule_enabled":release["schedule_available"],
            "send_enabled":False,"no_database_changes":True,
            "release":release}
