"""AQ-04D guarded human-only transfer of approved-first-touch *proposal* to the
existing Lanjing Email Outbox *awaiting_approval* state.

No automatic contact verification, customer promotion, scheduled sends, or dispatch.
"""
from __future__ import annotations
import json
import sqlite3
from db import IdGen,now_str
import aq04c_commercial_pilot as P
import lanjing_initial_outreach_service as INITIAL
import luoke_business_context as LBC
import email_outbox_service as EOS
import services as SV
import aq04e_local_send_plan as LOCAL_SEND

VERSION="aq04d-explicit-human-handoff-v1"
CONFIRMATION="我确认该客户已由人工晋升并核验邮箱，仅创建待审批邮件，不授权发送"

def _existing(conn,custid):
    # Covers pending, approved, sent, failed and cancelled: any earlier thread
    # must be inspected manually before trying a second first touch.
    row=conn.execute(
        """SELECT id,status,approval_status,created_at FROM email_outbox
           WHERE customer_id=? ORDER BY COALESCE(created_at,'') DESC,id DESC LIMIT 1""",
        (custid,),
    ).fetchone()
    return dict(row) if row else None

def _real_external_touch(conn,customer_id):
    """Ignore internal Prospect Discovery promotion event, not actual communications."""
    evt=conn.execute(
        """SELECT 1 FROM events WHERE customer_id=?
           AND direction IN ('out','outbound')
           AND NOT (channel='other' AND event_type='准备'
                    AND source='Prospect Discovery' AND subject='潜客发现入库')
           LIMIT 1""",(customer_id,),
    ).fetchone()
    sent=conn.execute(
        """SELECT 1 FROM email_outbox WHERE customer_id=?
           AND (sent_at IS NOT NULL OR smtp_message_id IS NOT NULL
                OR status IN ('sent','sent_archive_failed')) LIMIT 1""",
        (customer_id,),
    ).fetchone()
    wa=conn.execute(
        """SELECT 1 FROM whatsapp_outbox WHERE customer_id=?
           AND (sent_event_id IS NOT NULL OR extension_status='sent'
                OR status='sent') LIMIT 1""",(customer_id,),
    ).fetchone()
    return bool(evt or sent or wa)


def preflight(conn,cid):
    if LBC.PUBLIC_BRAND!="lanjing":
        return {"eligible":False,"stage":"wrong_company_runtime","reasons":["发件业务上下文未切换为澜晶"],"existing_outbox":None}
    try:
        prop=P.get_one(conn,cid)
    except ValueError as e:
        return {"eligible":False,"stage":"review_requires_refresh","reasons":[str(e)],"existing_outbox":None}
    stage=prop["stage"]
    reasons=[]
    custid=prop["commercial_actuals"].get("customer_id")
    if stage!="ready_for_explicit_outbox_handoff":
        reasons.append({
            "needs_human_promotion":"必须先通过 AQ-02C 显式人工晋升正式客户",
            "needs_contact_verification":"必须先在正式客户联系人模块完成真实邮箱及 MX 核验",
            "review_requires_refresh":"证据、官网联系人或审核结果变化，必须刷新",
            "already_in_outbox":"该客户已有邮件Outbox，禁止重复创建首次开发邮件",
        }.get(stage,"CRM阶段未完成"))
    if not custid:reasons.append("没有可审计的新潜客→正式客户对应关系")
    record=conn.execute("SELECT * FROM aq04c_review_proposals WHERE candidate_id=?",(cid,)).fetchone()
    if not record:reasons.append("独立审核草稿尚未保存")
    elif record["review_hash"]!=prop["review_hash"] or record["policy_hash"]!=prop["policy_hash"]:
        reasons.append("独立提案审核哈希已变化")
    if custid:
        existing=_existing(conn,custid)
    else:
        existing=None
    if existing:reasons.append("该客户已有发件队列记录，禁止重复首次开发")
    if custid and _real_external_touch(conn,custid):
        reasons.append("已有真实澜晶触达记录")
    if custid and INITIAL._has_customer_inbound(conn,custid):
        reasons.append("已收到客户来信，必须优先回复原询盘")
    if custid and INITIAL._pending_whatsapp(conn,custid):
        reasons.append("已有 WhatsApp 待办或待发送记录，禁止并行开发")
    contactid=None
    customer=None
    contact=None
    if custid:
        r=conn.execute("SELECT * FROM customers WHERE id=?",(custid,)).fetchone()
        customer=dict(r) if r else None
        r=conn.execute(
            "SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=?",
            (custid,prop["recipient_email"].lower()),
        ).fetchone()
        contact=dict(r) if r else None
        if not contact:reasons.append("无匹配的正式CRM联系人")
        else:
            contactid=contact["id"]
            reasons.extend(INITIAL._contact_errors(contact))
        if customer and (customer.get("excluded") or customer.get("merged_into") or customer.get("status") in ("暂停","不再开发","无效联系人")):
            reasons.append("CRM客户已禁联或合并")
    if custid and contact:
        try:
            _,history=INITIAL._facts(conn,custid,prop["recipient_email"],require_link=False)
            reasons.extend(INITIAL._restriction_errors(customer,history,prop["recipient_email"]))
        except Exception as e:
            reasons.append("历史关系限制检查不可用："+type(e).__name__)
    # Use the same configured signature as actual Lanjing SMTP.
    if str(LBC.EMAIL_SIGNATURE_TEXT).strip() not in prop["full_body_preview"]:
        reasons.append("当前运行时签名与预览签名不一致")
    try:
        rendered=prop["full_body_preview"]
        html=LBC.ensure_email_html_signature(rendered)
        mock={"to_addr":prop["recipient_email"],"cc":None,"subject":prop["subject"],
              "body_text":rendered,"body_html":html,"attachments_json":"[]",
              "send_at_beijing":None,"references_json":"[]","in_reply_to":None}
        if not EOS.signature_payload_consistent(mock):
            reasons.append("纯文本/HTML签名不一致")
        reasons.extend(EOS.outbound_closing_errors(mock))
        reasons.extend(INITIAL.copy_errors(prop["subject"],prop["body_text"]))
        if customer and contact and not reasons:
            reasons.extend(INITIAL.approval_errors(conn,{**mock,"customer_id":custid,
                                                         "contact_id":contactid,"reply_to_inbound_id":None}))
    except Exception as e:
        reasons.append("Outbox签名和首封政策预检失败："+type(e).__name__)
    return {"eligible":not reasons,"stage":stage,"reasons":list(dict.fromkeys(reasons)),
            "candidate_id":cid,"customer_id":custid,"contact_id":contactid,
            "recipient_email":prop["recipient_email"],"revision":prop["revision"],
            "review_hash":prop["review_hash"],"policy_hash":prop["policy_hash"],
            "existing_outbox":existing,
            "confirmation_required":CONFIRMATION,"approval_only":True,
            "dispatch_authorized":False,"suggested_copy":{"subject":prop["subject"],
                                                            "body_text":prop["full_body_preview"]}}

def author_ai_copy(conn,cid):
    """Author from audited human-reviewed category before acquiring write lock."""
    import email_ai_provider as AIP
    from lanjing_verified_research_outreach_service import _ai_first_touch_copy
    state=preflight(conn,cid)
    if not state.get("eligible"):
        raise ValueError("商业身份或人工审核资格不满足，禁止AI生成")
    customer=conn.execute("SELECT * FROM customers WHERE id=?",
                          (state["customer_id"],)).fetchone()
    contact=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                         (state["contact_id"],state["customer_id"])).fetchone()
    if not customer or not contact:
        raise ValueError("缺失经过核验的目标公司或收件人")
    customer,contact=dict(customer),dict(contact)
    reviewed=P.get_one(conn,cid)
    context={"evidence":[{"type":"approved_human_category_review",
                           "candidate_id":cid,
                           "human_approved_review_hash":state["review_hash"],
                           "category_summary":str(reviewed.get("summary") or "")[:350]}],
             "allowed_products":[],"product_matches":[]}
    subject,body,reason=_ai_first_touch_copy(conn,customer,contact,
                                              warm_context=context)
    if reason!="ai_provider":
        raise ValueError("AI Provider未生成经验证的客户专属文案；不允许模板替代")
    body=LBC.ensure_email_signature(body)
    return {"subject":subject,"body_text":body,
            "provider_mode":AIP.current_mode(),"provider_model":AIP.current_model(),
            "prompt_version":AIP.INITIAL_OUTREACH_PROMPT_VERSION,
            "preflight_review_hash":state["review_hash"]}


def handoff(conn,cid,*,revision,review_hash,policy_hash,confirmation,
            preparation_origin="human_web",ai_copy=None):
    """Put a fully checked proposal into human approval, never schedule/send.

    The chat-requested preparation channel is distinct from a human clicking
    the confirmation UI; do not misstate that an operator entered that phrase.
    """
    if preparation_origin == "human_web":
        if confirmation!=CONFIRMATION:
            raise ValueError("必须明确确认仅创建待审批邮件，不授权发送")
    elif preparation_origin == "assistant_on_user_request":
        if confirmation!="user_requested_prepare_approval_drafts":
            raise ValueError("助手准备草稿必须有本轮用户继续开发指令")
    else:
        raise ValueError("不支持的开发稿准备来源")
    if LBC.PUBLIC_BRAND=="lanjing" and (
          not ai_copy or ai_copy.get("provider_mode") not in ("codex","http","antigravity")
          or not ai_copy.get("subject") or not ai_copy.get("body_text")):
        raise ValueError("必须先使用真实AI Provider生成合格邮件，禁止旧模板移交")
    # Caller controls BEGIN IMMEDIATE and commit so evaluation, checks and insert
    # happen on the same SQLite write lock: duplicate requests cannot race.
    state=preflight(conn,cid)
    if not state["eligible"]:
        raise ValueError("AQ-04D 移交前置条件未满足："+"；".join(state["reasons"][:5]))
    if (int(revision)!=int(state["revision"]) or
        review_hash!=state["review_hash"] or policy_hash!=state["policy_hash"]):
        raise ValueError("草稿或审核证据版本已变化，请刷新后重试")
    prop=P.get_one(conn,cid)
    custid=state["customer_id"]
    contactid=state["contact_id"]
    if ai_copy and ai_copy.get("preflight_review_hash")!=state["review_hash"]:
        raise ValueError("AI写作后审核证据已更新，必须重新生成")
    body=(ai_copy["body_text"] if ai_copy else prop["full_body_preview"])
    html=LBC.ensure_email_html_signature(body)
    customer=conn.execute("SELECT country,tz,owner_user_id FROM customers WHERE id=?",(custid,)).fetchone()
    if not customer:raise ValueError("找不到已审查的正式客户，不能安排当地时间")
    plan=LOCAL_SEND.proposed(
        customer["country"],customer["tz"],conn=conn,
        owner_user_id=customer["owner_user_id"],defer_on_collision_error=True,
    )
    final_slot=SV.finalize_outbox_schedule_slot(
        conn,
        country=customer["country"],
        tz=customer["tz"],
        send_at_beijing=plan.get("send_at_beijing"),
        owner_user_id=customer["owner_user_id"],
        is_reply=False,
        is_manual=False,
    )
    if final_slot.get("collision_retry_needed"):
        plan["send_at_beijing"]=None
        plan["send_local"]=None
        plan["collision_retry_needed"]=True
        plan["collision_error"]=final_slot.get("collision_error")
    elif final_slot.get("send_at_beijing"):
        plan["send_at_beijing"]=final_slot["send_at_beijing"]
        if final_slot.get("send_local"):
            plan["send_local"]=final_slot["send_local"]
    email={"to_addr":state["recipient_email"],"cc":None,
           "subject":ai_copy["subject"] if ai_copy else prop["subject"],
           "body_text":body,"body_html":html,"attachments_json":"[]",
           "send_at_beijing":plan["send_at_beijing"],"send_at_utc":None,"references_json":"[]",
           "in_reply_to":None,"reply_to_inbound_id":None}
    hashval=EOS.compute_content_hash(email)
    emailid=IdGen(conn,"email_outbox","EML").next()
    now=now_str()
    handoff_meta={"workflow":VERSION,"company_id":"LANJING","aq04d_candidate_id":cid,
                  "proposal_revision":revision,"review_hash":review_hash,
                  "policy_hash":policy_hash,
                  "operator_confirmation":preparation_origin=="human_web",
                  "preparation_origin":preparation_origin,
                  "user_requested_approval_draft_preparation":preparation_origin=="assistant_on_user_request",
                  "purchase_proof":False,"dispatch_authorized":False,
                  "client_local_send_at":plan["send_local"],
                  "client_timezone":plan["tz"],
                  "copy_origin":"ai_provider" if ai_copy else "non_lanjing",
                  "ai_provider_required":LBC.PUBLIC_BRAND=="lanjing"}
    if plan.get("collision_retry_needed"):
        handoff_meta["schedule_collision_retry_needed"]=True
        handoff_meta["schedule_collision_error"]=plan.get("collision_error")
        handoff_meta["local_send_reason"]="collision_check_retry_needed"
    conn.execute(
        """INSERT INTO email_outbox(
           id,customer_id,contact_id,task_id,to_addr,cc,subject,body_text,body_html,
           attachments_json,send_at_beijing,send_at_utc,status,approval_status,
           content_hash,references_json,created_at,updated_at,ai_metadata_json,ai_provider,ai_model,ai_prompt_version
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (emailid,custid,contactid,None,email["to_addr"],None,email["subject"],
         email["body_text"],email["body_html"],"[]",plan["send_at_beijing"],None,
         "awaiting_approval","awaiting_approval",hashval,"[]",now,now,
         json.dumps(handoff_meta,ensure_ascii=False),
         ai_copy.get("provider_mode") if ai_copy else None,
         ai_copy.get("provider_model") if ai_copy else None,
         ai_copy.get("prompt_version") if ai_copy else None),
    )
    import multi_sales_email_policy as MULTI_EMAIL
    MULTI_EMAIL.freeze_new_draft(conn, emailid)
    SV.log_change(conn,"email_outbox",emailid,"created",None,"awaiting_approval",
                  actor="web" if preparation_origin=="human_web" else "agent",
                  reason=("AQ-04D 人工显式转交首次开发邮件" if preparation_origin=="human_web"
                          else "用户在会话中要求继续开发；助手仅创建待人工批准的首次开发草稿")
                  + "；尚未批准/安排发送；无SKU采购证明")
    return {"created":True,"outbox_id":emailid,"status":"awaiting_approval",
            "approval_status":"awaiting_approval","sent":False,"scheduled":False,
            "customer_id":custid,"candidate_id":cid}
