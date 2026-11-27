"""Safely replace a confirmed cancelled Email MCP durable ID with new, unapproved draft."""
from __future__ import annotations
import json
import re

import email_outbox_service as EOS
import luoke_business_context as LBC
from db import IdGen,now_str

FIELDS=("id","customer_id","contact_id","task_id","reply_to_inbound_id",
        "in_reply_to","references_json","to_addr","cc","subject","body_text",
        "body_html","attachments_json","send_at_beijing","send_at_utc",
        "status","approval_status","content_hash","created_at","updated_at",
        "ai_provider","ai_model","ai_prompt_version","ai_context_hash","ai_metadata_json")


def source_order_sellable_codes(text: str, sellable: dict[str,str]) -> list[str]:
    """Extract exact approved catalog grades in their original customer-copy order."""
    mentions=sorted(
        (match.start(),code)
        for upper,code in sellable.items()
        for match in re.finditer(
            r"(?<![A-Za-z0-9-])"+re.escape(upper)+r"(?![A-Za-z0-9-])",
            str(text or ""),re.I
        )
    )
    return list(dict.fromkeys(code for _,code in mentions))[:3]


def broker_proves_never_attempted(row,durable):
    # A user may also cancel an IMMEDIATE dispatch that was first deferred
    # because SMTP connect/login failed. Such a broker job has no SMTP attempt,
    # but mode='immediate' and retry_count=1. Require explicit CRM evidence.
    deferred_immediate = (
        durable.get("mode")=="immediate"
        and row.get("delivery_status")=="smtp_presend_retry_pending"
        and int(durable.get("retry_count") or 0)<=1
    )
    return bool(
        row.get("status") in {"approved","awaiting_approval","cancelled"}
        and not any(row.get(x) for x in ("sent_at","smtp_message_id","crm_event_id"))
        and row.get("smtp_status") not in {"sent","sending","partial"}
        and durable.get("external_id")==row.get("id")
        and durable.get("status")=="cancelled"
        and (durable.get("mode")=="scheduled" or deferred_immediate)
        and (durable.get("to_addr") or "").lower().strip()==(row.get("to_addr") or "").lower().strip()
        and not any(durable.get(x) for x in ("sent_at","smtp_message_id","smtp_status","last_attempt_at"))
        and (int(durable.get("retry_count") or 0)==0 or deferred_immediate)
    )


def broker_proves_presend_failure(row,durable):
    """A failed IMMEDIATE job with a proven connect/login failure, before SMTP MAIL FROM.

    SMTP Message-ID is preallocated during MIME construction and is *not*
    evidence of an SMTP attempt; the durable last_attempt_at must be null.
    Never use this path for the ambiguous read/send timeout after DATA.
    """
    failure_prefix="SMTP pre-send connection/login failed:"
    return bool(
        row.get("status") == "failed"
        and row.get("smtp_status") == "failed"
        and row.get("archive_status") in (None,"not_attempted")
        and not row.get("sent_at")
        and not row.get("crm_event_id")
        and str(row.get("error") or "").startswith(failure_prefix)
        and durable.get("external_id") == row.get("id")
        and durable.get("mode") == "immediate"
        and durable.get("status") == "failed"
        and durable.get("smtp_status") == "failed"
        and durable.get("archive_status") in (None,"not_attempted")
        and not durable.get("sent_at")
        and not durable.get("last_attempt_at")
        and int(durable.get("retry_count") or 0) == 0
        and str(durable.get("error") or "").startswith(failure_prefix)
        and durable.get("error") == row.get("error")
        and str(durable.get("smtp_message_id") or "") == str(row.get("smtp_message_id") or "")
        and (durable.get("to_addr") or "").strip().lower()
            == (row.get("to_addr") or "").strip().lower()
    )


def presend_absence_corroborated(row,durable,by_message_id,by_recipient):
    """Sent folder absence is additional evidence, not a delivery guarantee."""
    if not broker_proves_presend_failure(row,durable):
        return False
    for data in (by_message_id,by_recipient):
        if (data.get("ok") is not True
                or data.get("status") != "history_search"
                or str(data.get("folder") or "").lower() != "sent"
                or int(data.get("total_matches") or 0) != 0):
            return False
    return True


def restore_cancelled_schedule_for_review(conn, original, durable, *,
                                          reason="人工取消定时后保留原稿回待审核"):
    """Copy the EXACT cancelled scheduled message to a fresh unapproved ID.

    This is not AI regeneration, scheduling or a resend. Durable broker proof
    is mandatory, and the cancelled external_id can never be reused.
    """
    if (original.get("status") != "cancelled"
            or not original.get("email_mcp_msgid")
            or not broker_proves_never_attempted(original,durable)
            or durable.get("mode") != "scheduled"):
        raise ValueError("邮件服务尚未证明旧定时任务已取消且从未尝试 SMTP，不能恢复审核稿")
    from qev_delivery_policy import invalid_addresses,available
    if available(conn) and invalid_addresses(conn,original):
        raise ValueError("QEV 确认原收件邮箱无效；需核实新联系人，不能恢复原稿")
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    current=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                         (original["id"],)).fetchone()
    if (not current or current["status"]!="cancelled"
            or current["content_hash"]!=original.get("content_hash")
            or current["to_addr"]!=original.get("to_addr")
            or current["email_mcp_msgid"]!=original.get("email_mcp_msgid")):
        raise ValueError("原邮件已发生变化，停止恢复，请刷新")
    for row in conn.execute(
        "SELECT id,status,ai_metadata_json FROM email_outbox WHERE customer_id=?",
        (original["customer_id"],)
    ):
        try:
            metadata=json.loads(row["ai_metadata_json"] or "{}")
        except (TypeError,ValueError):
            continue
        if isinstance(metadata,dict) and metadata.get("supersedes_email_id")==original["id"]:
            return {"ok":True,"already_exists":True,"old_id":original["id"],
                    "new_id":row["id"],"status":row["status"],
                    "sent":row["status"] in {"sent","sent_archive_failed"}}
    if EOS.successful_sibling_dispatch(conn,original):
        raise ValueError("同一待办已有实际发送记录，禁止建立重复邮件")
    try:
        metadata=json.loads(original.get("ai_metadata_json") or "{}")
    except (TypeError,ValueError):
        metadata={}
    if not isinstance(metadata,dict):
        metadata={}
    new_id=IdGen(conn,"email_outbox","EML").next()
    metadata.update({
        "supersedes_email_id":original["id"],
        "restored_cancelled_schedule_original":True,
        "new_manual_approval_required":True,
        "original_cancelled_send_at_beijing":original.get("send_at_beijing"),
        "replacement_reason":str(reason)[:240],
    })
    candidate={key:original.get(key) for key in FIELDS}
    candidate.update({
        "id":new_id,"status":"awaiting_approval",
        "approval_status":"awaiting_approval",
        "ai_metadata_json":json.dumps(metadata,ensure_ascii=False),
        "created_at":now_str(),"updated_at":now_str(),
    })
    # Never carry over an expired dispatch time. The user must select and
    # separately approve a new schedule before any dispatch.
    if str(candidate.get("send_at_beijing") or "")[:16] <= now_str()[:16]:
        candidate["send_at_beijing"]=None
        candidate["send_at_utc"]=None
    candidate["content_hash"]=EOS.compute_content_hash(candidate)
    conn.execute(
        f"INSERT INTO email_outbox({','.join(FIELDS)}) VALUES({','.join('?' for _ in FIELDS)})",
        tuple(candidate.get(key) for key in FIELDS),
    )
    import multi_sales_email_policy as MULTI_EMAIL
    MULTI_EMAIL.freeze_new_draft(conn, new_id)
    conn.execute(
        "UPDATE email_outbox SET error=?,updated_at=? WHERE id=? AND status='cancelled'",
        (f"邮件服务已取消旧定时；原文案保存为待审核邮件 {new_id}，必须重新人工批准",
         now_str(),original["id"]),
    )
    return {"ok":True,"already_exists":False,"old_id":original["id"],
            "new_id":new_id,"status":"awaiting_approval",
            "strategy":"exact_original_copy_for_review",
            "approved":False,"scheduled":False,"sent":False}


def reconcile_wrong_stage_replacements(conn, *, limit=20):
    """Retire only untouched, unapproved cold drafts for known quote followups.

    The ordinary CRM follow-up worker owns any subsequent copy generation.
    It is never launched from this repair, and real customer's mail is never
    manually generated/sent by the engineering assistant.
    """
    candidates=conn.execute(
        """SELECT e.* FROM email_outbox e JOIN tasks t ON e.task_id=t.id
           WHERE t.task_type='opportunity_follow_quote_sample'
             AND t.status='open'
             AND e.status='awaiting_approval'
             AND e.approval_status='awaiting_approval'
             AND e.ai_prompt_version LIKE 'initial-outreach-%'
             AND e.approved_at IS NULL AND e.review_held_at IS NULL
             AND e.created_at=e.updated_at
           ORDER BY e.created_at,e.id LIMIT ?""",
        (max(1,min(int(limit),50)),),
    ).fetchall()
    changed=[]
    import services as SV
    for record in candidates:
        row=dict(record)
        meta=json.loads(row.get("ai_metadata_json") or "{}")
        prior=str(meta.get("supersedes_email_id") or "")
        predecessor=conn.execute(
            "SELECT id,status,task_id,ai_prompt_version FROM email_outbox WHERE id=?",
            (prior,),
        ).fetchone() if prior else None
        if (not predecessor or predecessor["status"]!="cancelled"
                or predecessor["task_id"]!=row["task_id"]
                or not str(predecessor["ai_prompt_version"] or "").startswith(
                    "customer-followup-")
                or EOS.compute_content_hash(row)!=row["content_hash"]):
            continue
        if conn.execute(
            """UPDATE email_outbox SET status='cancelled',approval_status='revoked',
               error=?,needs_attention=0,updated_at=?
               WHERE id=? AND status='awaiting_approval'
                 AND approval_status='awaiting_approval'
                 AND approved_at IS NULL AND review_held_at IS NULL
                 AND created_at=updated_at AND content_hash=?""",
            ("报价跟进任务被旧版重建器错误生成为首次开发邮件；"
             "已终止错误版本，等待正常 CRM 跟进 Worker 重新生成",
             now_str(),row["id"],row["content_hash"]),
        ).rowcount!=1:
            continue
        # The cancelled original generation must not be permanently reused.
        conn.execute(
            """UPDATE email_followup_generation
               SET outbox_id=NULL,status='stale',updated_at=?
               WHERE task_id=? AND outbox_id=?""",
            (now_str(),row["task_id"],prior),
        )
        conn.execute(
            """UPDATE tasks SET processing_state='idle',worker_state='pending',
               next_worker_at=NULL,requires_approval=1,updated_at=?
               WHERE id=? AND status='open'
                 AND processing_state IN ('awaiting_approval','idle')""",
            (now_str(),row["task_id"]),
        )
        SV.log_change(conn,"email_outbox",row["id"],"status",
            row["status"],"cancelled",
            actor="wrong_stage_replacement_reconciler",
            reason="报价跟进与首次开发文案错配；原稿未批准且未人工修改，自动停止并移交正确跟进 Worker")
        changed.append({"email_id":row["id"],"task_id":row["task_id"],
                        "supersedes":prior,"sent":False})
    return {"ok":True,"retired":len(changed),"items":changed,"sent":False}


def rebuild(conn,original,durable,reason="取消旧排程后重建草稿"):
    """Return a replacement with a NEW external_id; caller must commit."""
    from_cancelled = broker_proves_never_attempted(original,durable)
    from_presend_failure = broker_proves_presend_failure(original,durable)
    if not from_cancelled and not from_presend_failure:
        raise ValueError("无法证明旧任务从未进入 SMTP 正式发送；保持锁定")
    current=conn.execute("SELECT * FROM email_outbox WHERE id=?",(original["id"],)).fetchone()
    if not current or dict(current)["status"]!=original["status"] or dict(current)["content_hash"]!=original["content_hash"]:
        raise ValueError("旧邮件状态或内容已变化，请刷新")
    for record in conn.execute("SELECT id,ai_metadata_json,status FROM email_outbox WHERE customer_id=?",(original["customer_id"],)):
        try: meta=json.loads(record["ai_metadata_json"] or "{}")
        except (ValueError,TypeError): continue
        if meta.get("supersedes_email_id")==original["id"]:
            return {"ok":True,"already_exists":True,"old_id":original["id"],
                    "new_id":record["id"],"status":record["status"],
                    "sent":record["status"] in {"sent","sent_archive_failed"}}
    if EOS.successful_sibling_dispatch(conn,original):
        raise ValueError("该待办已有真实发送记录，禁止再建立邮件")
    candidate=dict(original)
    try: meta=json.loads(original.get("ai_metadata_json") or "{}")
    except (ValueError,TypeError): meta={}
    if not isinstance(meta,dict): meta={}
    strategy="copy_for_new_review"
    if LBC.PUBLIC_BRAND=="lanjing" and meta.get("workflow") in {
        "lanjing-development-activation-v1","selected_legacy_first_touch_v1",
    }:
        import lanjing_initial_outreach_service as FIRST
        import lanjing_personal_continuity as CONTINUITY
        company,history=FIRST._facts(conn,original["customer_id"],original.get("to_addr"))
        if FIRST._restriction_errors(company,history,original.get("to_addr")):
            raise ValueError("客户禁联或历史联系人限制")
        strength=CONTINUITY.classify(history,recipient_email=original.get("to_addr") or "")
        if not strength["has_personal_relationship"]:
            contact=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",
                                 (original.get("contact_id"),original["customer_id"])).fetchone()
            if not contact or FIRST._contact_errors(dict(contact)):
                raise ValueError("联系人尚未完成澜晶邮箱核验")
            _,products=FIRST._products(conn,history)
            if not products:raise ValueError("没有已核对的产品匹配")
            # Retain the exact relevant grades already selected for this
            # customer where they remain in Lanjing's approved catalog.
            # Replacing an old draft must not swap UV/HALS for unrelated AO
            # products just because generic product ordering starts with AO.
            sellable={str(x["code"]).upper():str(x["code"])
                      for x in LBC.allowed_products(conn) if x.get("code")}
            # Match *every* currently sellable catalog code in the source
            # body, in source order.  A prefix-only regex previously lost
            # important standalone grades (DBDPE, BDP, SEED, BPS, etc.).
            source_body=str(original.get("body_text") or "")
            priority=source_order_sellable_codes(source_body,sellable)
            codes=priority or [r["code"] for r in products[:3]]
            copy=CONTINUITY.copy_for_customer(strength,contact["name"],codes)
            candidate["subject"]=copy["subject"]
            candidate["body_text"]=LBC.ensure_email_signature(copy["body"])
            candidate["body_html"]=LBC.ensure_email_html_signature(candidate["body_text"])
            meta.update({"personal_continuity":None,"continuity_stage":"first_touch",
                         "relationship_policy":"strict_verified_personal_exchanges"})
            strategy="lanjing_normal_first_touch"
    if LBC.PUBLIC_BRAND=="lanjing":
        # Replacement is a NEW customer-facing message. A copy of an old
        # template or old approved body is not accepted as Provider work.
        import email_ai_provider as AIP
        from lanjing_verified_research_outreach_service import _ai_first_touch_copy
        from lanjing_development_followup_service import _generate_ai_followup
        import lanjing_initial_outreach_service as FIRST
        owner=conn.execute(
            "SELECT * FROM customers WHERE id=?",(original["customer_id"],)
        ).fetchone()
        who=conn.execute(
            "SELECT * FROM contacts WHERE customer_id=? AND id=?",
            (original["customer_id"],original.get("contact_id"))
        ).fetchone()
        if not owner or not who:
            raise ValueError("缺真实客户和已验证联系人，禁止重建模板邮件")
        owner,who=dict(owner),dict(who)
        if FIRST._contact_errors(who):
            raise ValueError("联系人资格不合格，禁止重建")
        try:
            checked,timeline=FIRST._facts(conn,owner["id"],who["email"])
        except Exception:
            checked,timeline=owner,{"evidence":[]}
        if FIRST._restriction_errors(checked,timeline,who["email"]):
            raise ValueError("客户当前存在真实禁发限制")
        linked=conn.execute(
            "SELECT * FROM tasks WHERE id=? AND customer_id=?",
            (original.get("task_id"),owner["id"]),
        ).fetchone()
        linked=dict(linked) if linked else {}
        task_type=str(linked.get("task_type") or "")
        quote_followup=task_type=="opportunity_follow_quote_sample"
        followup=quote_followup or task_type in {
            "no_reply_followup","opportunity_contact_followup",
            "lanjing_sent_followup","referral_followup",
        } or bool(meta.get("is_followup"))
        if quote_followup:
            import email_followup_service as FUP
            import email_reply_builder as ERB
            composed=FUP.compose_quotation_replacement(conn,owner,who,linked)
            parent={**composed["parent"],
                    "message_id":composed["parent"].get("smtp_message_id")}
            if not parent["message_id"]:
                raise ValueError("没有原已发报价的 SMTP Message-ID，禁止伪造跟进线程")
            candidate["subject"]=composed["subject"]
            candidate["body_text"]=ERB.build_reply_body(
                LBC.ensure_email_signature(composed["body"]),parent)
            candidate["body_html"]=ERB.build_reply_html(
                LBC.ensure_email_signature(composed["body"]),parent)
            msg,refs=ERB.reply_thread_fields(parent)
            candidate["in_reply_to"]=msg
            candidate["references_json"]=json.dumps(refs,ensure_ascii=False)
            candidate["ai_context_hash"]=composed["context_hash"]
            meta["provider_audit"]=composed["provider_audit"]
            meta["is_followup"]=True
            meta["followup_stage"]="quote_sample"
            meta["quoted_sent_outbox_id"]=parent["id"]
            result=(candidate["subject"],candidate["body_text"])
        elif followup:
            earlier=conn.execute(
                """SELECT * FROM email_outbox WHERE customer_id=? AND
                   status='sent' AND smtp_message_id IS NOT NULL
                   ORDER BY sent_at DESC LIMIT 1""",(owner["id"],)
            ).fetchone()
            if not earlier:
                raise ValueError("缺已确认发送的原邮件，不能生成AI跟进")
            task=linked or {"id":original.get("task_id"),
                                          "action":"Follow up on prior email"}
            result=_generate_ai_followup(conn,checked,who,dict(earlier),
                                         task,timeline)
        else:
            result=_ai_first_touch_copy(conn,checked,who)
            result=result[:2] if result[2]=="ai_provider" else None
        if not result:
            raise ValueError("AI Provider不可用或稿件未通过安全校验，保留旧邮件")
        if not quote_followup:
            candidate["subject"],body=result
            candidate["body_text"]=LBC.ensure_email_signature(body)
            candidate["body_html"]=LBC.ensure_email_html_signature(
                candidate["body_text"])
        candidate["ai_provider"]=AIP.current_mode()
        candidate["ai_model"]=AIP.current_model()
        candidate["ai_prompt_version"]=(
            AIP.FOLLOWUP_PROMPT_VERSION if followup else
            AIP.INITIAL_OUTREACH_PROMPT_VERSION)
        meta["copy_origin"]="ai_provider"
        meta["ai_provider_required"]=True
        strategy="ai_authored_replacement_review"
    if not candidate.get("send_at_beijing") or candidate["send_at_beijing"][:16]<=now_str()[:16]:
        from agent_work_service import _safe_send_time
        customer=conn.execute("SELECT * FROM customers WHERE id=?",(original["customer_id"],)).fetchone()
        safe=_safe_send_time(dict(customer),"email") if customer else {}
        candidate["send_at_beijing"]=safe.get("send_at_beijing")
        candidate["send_at_utc"]=None
        if not candidate["send_at_beijing"]:
            raise ValueError("缺少客户时区，无法安全安排新邮件时间")
    meta.update({
        "supersedes_email_id":original["id"],
        "superseded_broker_status":durable["status"],
        "superseded_broker_mode":durable["mode"],
        "prior_failed_presend":from_presend_failure,
        "replacement_reason":reason[:240],"new_manual_approval_required":True
    })
    # Provider inference is now finished. Only NOW acquire the SQLite write
    # lock and revalidate every decisive link before changing the original or
    # reserving a new email ID. This avoids blocking the autonomous worker
    # for the entire remote Model latency.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    current=conn.execute("SELECT * FROM email_outbox WHERE id=?",
                         (original["id"],)).fetchone()
    if (not current or current["status"]!=original["status"]
            or current["content_hash"]!=original["content_hash"]
            or current["to_addr"]!=original["to_addr"]
            or current["contact_id"]!=original.get("contact_id")
            or current["task_id"]!=original.get("task_id")):
        raise ValueError("AI 编稿期间原邮件状态、版本或关联主体已改变，必须重新核查")
    for record in conn.execute(
        "SELECT id,ai_metadata_json,status FROM email_outbox WHERE customer_id=?",
        (original["customer_id"],)
    ):
        try: seen=json.loads(record["ai_metadata_json"] or "{}")
        except (ValueError,TypeError):continue
        if isinstance(seen,dict) and seen.get("supersedes_email_id")==original["id"]:
            return {"ok":True,"already_exists":True,"old_id":original["id"],
                    "new_id":record["id"],"status":record["status"],
                    "sent":record["status"] in {"sent","sent_archive_failed"}}
    if EOS.successful_sibling_dispatch(conn,original):
        raise ValueError("AI 编稿期间同一待办已有实际发送，禁止新建邮件")
    if LBC.PUBLIC_BRAND=="lanjing":
        from lanjing_initial_outreach_service import _contact_errors
        live=conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (original.get("contact_id"),original["customer_id"])
        ).fetchone()
        if not live or _contact_errors(dict(live)):
            raise ValueError("AI 编稿期间联系人核验/禁发状态发生变化")
        company=conn.execute("SELECT * FROM customers WHERE id=?",
                             (original["customer_id"],)).fetchone()
        if not company or company["excluded"] or company["merged_into"]:
            raise ValueError("AI 编稿期间客户被排除或合并")
    eid=IdGen(conn,"email_outbox","EML").next()
    candidate.update({"id":eid,"status":"awaiting_approval",
                      "approval_status":"awaiting_approval","ai_metadata_json":json.dumps(meta,ensure_ascii=False),
                      "created_at":now_str(),"updated_at":now_str()})
    candidate["content_hash"]=EOS.compute_content_hash(candidate)
    if LBC.PUBLIC_BRAND=="lanjing":
        import lanjing_initial_outreach_service as FIRST
        errors=FIRST.approval_errors(conn,candidate)+EOS.outbound_closing_errors(candidate,conn=conn)
        if not EOS.signature_payload_consistent(candidate,conn=conn):errors.append("签名不匹配")
        if errors:raise ValueError("新草稿校验失败："+ "；".join(errors[:3]))
    old_failure_note=(
        f"发送前连接/登录失败，原错误：{str(original.get('error') or '')[:240]}；"
        f"旧任务已封存，改由待审批邮件 {eid} 重新确认发送"
        if from_presend_failure else
        f"旧任务已取消，改用新待审批邮件 {eid}"
    )
    changed=conn.execute(
        """UPDATE email_outbox SET status='cancelled',approval_status='revoked',
           approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
           needs_attention=0,error=?,updated_at=?
           WHERE id=? AND status=? AND content_hash=?""",
        (old_failure_note,now_str(),original["id"],
         original["status"],original["content_hash"])
    ).rowcount
    if changed!=1:raise ValueError("邮件被并发修改，已终止")
    conn.execute(f"INSERT INTO email_outbox({','.join(FIELDS)}) VALUES({','.join('?' for _ in FIELDS)})",
                 tuple(candidate.get(col) for col in FIELDS))
    import multi_sales_email_policy as MULTI_EMAIL
    MULTI_EMAIL.freeze_new_draft(conn, eid)
    return {"ok":True,"already_exists":False,"old_id":original["id"],
            "new_id":eid,"status":"awaiting_approval",
            "strategy":strategy,
            "recovery_kind":"pre_send_connection_failure" if from_presend_failure else "cancelled",
            "approved":False,"sent":False}
