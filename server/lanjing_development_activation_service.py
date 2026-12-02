"""Activate historical positive buying signals into Lanjing's approval-only funnel."""
from __future__ import annotations
import datetime as dt
import json
from zoneinfo import ZoneInfo
import lanjing_initial_outreach_service as FIRST
import lanjing_pool_research_service as POOL
import lanjing_personal_continuity as CONTINUITY
import lanjing_historical_referral_intelligence as REFERRAL
import lanjing_contact_priority as CONTACT_PRIORITY
from db import IdGen, get_conn, now_str

VERSION = "lanjing-development-activation-v2-simple-category-intro"
FIRST_TOUCH_WORKFLOW_VERSIONS=(
    "lanjing-development-activation-v1",VERSION)
TYPE = "lanjing_development_activate"
MAX_ACTIVE = 12
PER_CYCLE = 2
NO_MX_RECHECKED_NOTE = "完整 DNS MX 应答复核无可用邮件服务器；30天后自动复查，禁止发信"
BUYER = ("purchase", "purchas", "procurement", "sourcing", "buyer", "采购", "commercial", "technical", "研发")

def now_bj():
    return dt.datetime.now(ZoneInfo("Asia/Shanghai"))

def contact_choice(history, customer, *, conn=None):
    if conn is not None:
        import lanjing_unified_contact_directory as DIRECTORY
        snapshot=DIRECTORY.load(conn,customer["id"])
        if snapshot is not None:
            rows=snapshot["contacts"]
            # One indexed merged read. Old archived roles/referrals cannot
            # outrank fresh Lanjing verification for actual permission.
            # A known unverified buyer halts generic referral fallback.
            buyer_exists=any(int(x["role_score"])>=65 for x in rows)
            eligible=[x for x in rows if x["eligible_for_lanjing"]
                      and x["current_contact_id"] and
                      (not buyer_exists or int(x["role_score"])>=65)]
            eligible.sort(key=lambda x:(
                CONTACT_PRIORITY.priority(x)[0],
                -int(x["role_score"]),x["email"]))
            for rec in eligible:
                if FIRST._restriction_errors(customer,history,rec["email"]):
                    continue
                role_score=int(rec["role_score"])
                legacy_ids=json.loads(rec["luoke_contact_ids_json"])
                return (role_score,legacy_ids[0] if legacy_ids else None,
                        rec["email"],bool(json.loads(
                            rec["explicit_referral_refs_json"])),
                        rec["current_contact_id"])
            return None
    choices = []
    business_rank = {}
    # Never permit current 'is_primary' on info@ to beat an existing named
    # procurement route from either archive. The route may still be unusable
    # because of MX/suppression; in that case return no public fallback.
    intelligence=REFERRAL.relationship_routes(conn,customer,history)
    routes={r["email"]:r for r in intelligence["routes"]}
    for item in history.get("contacts", []):
        if item.get("legacy_is_do_not_send"):
            continue
        role = str(item.get("role") or "").casefold()
        note = str(item.get("legacy_email_status") or "").casefold()
        for address in item.get("email_addresses", []):
            address = address.strip().lower()
            if intelligence["has_buyer_path"] and address not in routes:
                continue
            if not FIRST._EMAIL.fullmatch(address) or FIRST._restriction_errors(customer,history,address):
                continue
            score = (500-90*routes[address]["level"]
                     if address in routes else 0)
            score += 20 if any(x in role for x in BUYER) else 0
            is_referred = any(x in note for x in ("转介","转介绍","referr","请联系","直接回复"))
            score += 45 if is_referred else 0
            score -= (12 if address.startswith("info@") else
                      18 if address.startswith(("sales@","marketing@")) else 0)
            choices.append((score,item["legacy_contact_id"],address,is_referred,None))
            business_rank[address]=min(
                business_rank.get(address,90),
                CONTACT_PRIORITY.priority({"email":address,
                                           "role":item.get("role"),
                                           "name":item.get("name")})[0])
    # Keep verified Lanjing contact intelligence from real historical replies
    # and first-party research in the active selection path.
    if conn is not None:
        for row in conn.execute(
            """SELECT * FROM contacts WHERE customer_id=? AND
               verify_result='通过' AND email_mx=1 AND verified_at IS NOT NULL
               AND is_do_not_send=0 ORDER BY id""",(customer["id"],)
        ):
            contact=dict(row)
            if not CONTACT_PRIORITY.cold_referral_eligible(contact):
                continue
            address=str(contact.get("email") or "").strip().lower()
            if intelligence["has_buyer_path"] and address not in routes:
                continue
            if not FIRST._EMAIL.fullmatch(address):
                continue
            if (FIRST._restriction_errors(customer,history,address)
                    or FIRST._contact_errors(contact)):
                continue
            role=str(contact.get("role") or "").casefold()
            source=str(contact.get("source") or "")
            score=(500-90*routes[address]["level"]
                   if address in routes else 0)
            score+=(100 if source.startswith("LUOKE_REPLIED_CONTACT:") else
                   60 if source.startswith("Agent官网研究:") else 25)
            score+=45 if contact.get("is_primary") else 0
            score+=40 if any(x in role for x in BUYER) else 0
            score-=(18 if address.startswith("info@") else
                    24 if address.startswith(("sales@","marketing@")) else 0)
            choices.append((score,None,address,
                            bool(source.startswith("LUOKE_REPLIED_CONTACT:")),
                            contact["id"]))
            business_rank[address]=min(
                business_rank.get(address,90),
                CONTACT_PRIORITY.priority(contact)[0])
    # Quality of an independently verified company mailbox only decides
    # eligibility. Source/business role outranks stored primary, MX and stale
    # legacy score; within the SAME class historical relationship may break ties.
    choices=[x for x in choices if business_rank.get(x[2],90)<30]
    return sorted(choices,key=lambda x:(
        business_rank.get(x[2],12),-x[0],x[2]))[0] if choices else None

def candidates(conn):
    FIRST._scope(conn)
    items = []
    for row in conn.execute(
        """SELECT c.*,l.legacy_customer_id FROM customers c
           JOIN lanjing_history_links l ON l.lanjing_customer_id=c.id
           WHERE c.source_primary='shared_knowledge_luoke'
             AND c.excluded=0 AND c.status='待开发'
             AND COALESCE(c.merged_into,'')='' ORDER BY c.id"""
    ):
        cust=dict(row)
        cid=cust["id"]
        if conn.execute("SELECT 1 FROM tasks WHERE customer_id=? AND task_type=?",(cid,TYPE)).fetchone():
            continue
        if FIRST._has_touch(conn,cid) or FIRST._has_customer_inbound(conn,cid):
            continue
        if FIRST._active_draft(conn,cid) or FIRST._pending_whatsapp(conn,cid):
            continue
        if conn.execute("SELECT 1 FROM tasks WHERE customer_id=? AND status='open' "
                        "AND task_type NOT IN ('lanjing_pool_research',?," 
                        "'lanjing_existing_product_application_research')",
                        (cid,TYPE)).fetchone():
            continue
        try:
            customer,history=FIRST._facts(conn,cid)
            if (FIRST._restriction_errors(customer,history)
                    or not POOL._historical_research_allowed(cust["legacy_customer_id"],conn=conn)):
                continue
            _,products=FIRST._products(conn,history)
            who=contact_choice(history,customer,conn=conn)
            # A warm verified contact may be introduced to Lanjing's actual
            # product families without falsely claiming a grade purchase.
            if not who:
                continue
            score=POOL._historical_priority(cust)
            real_replies=sum(
                e.get("evidence_kind")=="customer_reply"
                and e.get("direction") in ("in","inbound")
                and not POOL.AUTOMATED_REPLY.search(str(e.get("summary") or "")[:130])
                for e in history.get("evidence",[])
            )
            if not (real_replies or who[3] or score["buyer_request_evidence_count"]):
                continue
            items.append({
                "customer":customer,"legacy_id":cust["legacy_customer_id"],
                "legacy_contact_id":who[1],"address":who[2],
                "existing_contact_id":who[4],
                "referral":who[3],"product_codes":[p["code"] for p in products[:3]],
                "signals":score["signals"],"evidence_refs":score["evidence_refs"],
                "score":score["buyer_request_evidence_count"]*1000
                        + (250 if who[3] else 0) + (120 if real_replies else 0) + score["score"]
            })
        except (RuntimeError,LookupError,KeyError,TypeError,ValueError):
            continue
    return sorted(items,key=lambda x:(-x["score"],x["customer"]["id"]))

def review_dates(current, amount):
    dates=[]
    if current.weekday()<5 and current.hour<19:
        dates.append((current+dt.timedelta(minutes=12)).strftime("%Y-%m-%d %H:%M:%S"))
    for offset in range(1,8):
        date=current.date()+dt.timedelta(days=offset)
        if date.weekday()>4:continue
        for time in ("09:30:00","11:00:00","15:00:00"):
            dates.append(date.isoformat()+" "+time)
            if len(dates)>=amount:return dates
    return dates[:amount]

def _verify_staged(conn, contact_id, *, recheck_technical_no_mx=False):
    """Recheck staged warm-buyer contact using independent MX evidence.

    This method may release ONLY the temporary technical hold created by
    official-site research. It must never override a human stop, a historic
    prohibition, an invalid MX, or unrelated do-not-send flags.
    """
    import crm_contact_research_service as RESEARCH
    import services as SV

    contact=dict(conn.execute("SELECT * FROM contacts WHERE id=?",(contact_id,)).fetchone())
    customer,history=FIRST._facts(conn,contact["customer_id"],contact.get("email") or "")
    address=contact.get("email") or ""
    if (FIRST._restriction_errors(customer,history,address)
            or not POOL._historical_research_allowed(history["company"]["legacy_customer_id"],conn=conn)):
        return {"ready":False,"contact_id":contact_id,"blocked":"history_or_contact_suppression"}
    temporary_hold=bool(
        contact.get("verify_result")=="待核验" and
        str(contact.get("verify_note") or "")==RESEARCH.PENDING_VERIFY_NOTE and
        str(contact.get("source") or "").startswith(RESEARCH.SOURCE_PREFIX+":") and
        RESEARCH._official_source_for_domain(
            str(contact["source"]).split(":",1)[1],customer.get("domain"))
    )
    technical_no_mx_hold=bool(
        recheck_technical_no_mx and contact.get("is_do_not_send")
        and contact.get("verify_result")=="无MX"
        and contact.get("verify_note") in (
            "邮箱 MX 不可达，请更换有效联系人",NO_MX_RECHECKED_NOTE)
        and str(contact.get("source") or "").startswith(RESEARCH.SOURCE_PREFIX+":")
        and RESEARCH._official_source_for_domain(
            str(contact["source"]).split(":",1)[1],customer.get("domain"))
        and str(contact.get("email_status") or "").lower()!="bounce"
        and not conn.execute(
            """SELECT 1 FROM email_bounces
               WHERE customer_id=? AND lower(trim(recipient))=lower(trim(?))
               LIMIT 1""",(contact["customer_id"],address)).fetchone()
    )
    machine_hold=temporary_hold or technical_no_mx_hold
    if contact.get("is_do_not_send") and not machine_hold:
        return {"ready":False,"contact_id":contact_id,"blocked":"explicit_do_not_send"}
    if contact.get("verify_result") in ("退信","封禁","语法非法") or (
            contact.get("verify_result")=="无MX" and not technical_no_mx_hold):
        return {"ready":False,"contact_id":contact_id,"blocked":"invalid_mx_or_bounced"}
    if not temporary_hold and not FIRST._contact_errors(contact):
        return {"ready":True,"contact_id":contact_id,"verified":"existing"}

    if machine_hold and conn.execute(
        """SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=?
             AND field='is_do_not_send' AND actor NOT IN
              ('lanjing_research_verifier','lanjing_contact_dnd_reclass_v1','system','agent') LIMIT 1""",
        (contact_id,)
    ).fetchone():
        return {"ready":False,"contact_id":contact_id,"blocked":"human_opt_out_history"}

    from router_write import EC
    try:
        result=EC.check(address,check_mx=True)
        status=result.get("result")
        mx=result.get("mx_status")
        if mx=="error":
            return {"ready":False,"contact_id":contact_id,"blocked":"mx_lookup_transient"}
        if status not in ("通过","无MX","语法非法"):
            return {"ready":False,"contact_id":contact_id,"blocked":"mx_inconclusive"}
        ready=status=="通过" and mx=="ok"
        conn.execute("BEGIN IMMEDIATE")
        fresh=dict(conn.execute("SELECT * FROM contacts WHERE id=?",(contact_id,)).fetchone())
        if (fresh["email"]!=address or
                fresh["verify_result"]!=contact["verify_result"] or
                fresh["is_do_not_send"]!=contact["is_do_not_send"] or
                fresh["verify_note"]!=contact["verify_note"]):
            conn.rollback()
            return {"ready":False,"contact_id":contact_id,"blocked":"concurrent_contact_change"}
        # Research temporary holds are the only ones we can clear.
        allowed=(0 if machine_hold and ready else
                 1 if not ready else int(bool(fresh["is_do_not_send"])))
        conn.execute(
            "UPDATE contacts SET verify_result=?,email_mx=?,verified_at=?,verify_note=?,"
            "is_do_not_send=? WHERE id=?",
            (status,1 if ready else 0,now_str(),
             ("官网来源/历史转介 + MX 核验通过；澜晶邮件仍需人工审批"
              if ready else NO_MX_RECHECKED_NOTE),
             allowed,contact_id))
        SV.log_change(conn,"contacts",contact_id,"verify_result",str(contact["verify_result"]),status,
            reason="历史有效回复/转介联系人二次 MX 预检；仅研究临时技术暂挂可解除，未发送",
            actor="lanjing_warm_contact_preflight")
        if int(bool(contact.get("is_do_not_send")))!=allowed:
            SV.log_change(conn,"contacts",contact_id,"is_do_not_send",
                int(bool(contact.get("is_do_not_send"))),allowed,
                reason=("独立 MX 检查通过，技术暂挂不等于拒绝联系" if ready
                        else "独立邮箱技术核验失败：无 MX 或格式非法"),
                actor="lanjing_warm_contact_preflight")
        conn.commit()
        return {"ready":ready and not bool(allowed),"contact_id":contact_id,
                "verified":status,"blocked":None if ready and not allowed else "invalid_mx_or_bounced"}
    except Exception as exc:
        conn.rollback()
        return {"ready":False,"contact_id":contact_id,
                "blocked":"mx_verification_unavailable:"+type(exc).__name__}


from ai_mail_validation_log import audited as _audit_ai_mail
@_audit_ai_mail("retained_activation")
def _make_approval_draft(conn, task_id, account):
    """Create AI-authored reviewable first-touch using original approval gates."""
    import agent_work_service as AWS
    import email_outbox_service as EOS
    import lanjing_generic_recipient_review as GENERIC_REVIEW
    customer,history=FIRST._facts(conn,account["customer"]["id"],account["address"])
    generic_check=GENERIC_REVIEW.before_new_cold_draft(
        conn,customer["id"],account["address"])
    if not generic_check["allowed"]:
        return {"created":False,"blocked":"better_contact_requires_review",
                "recipient_review":generic_check,"provider_called":False}
    old_referral_block=REFERRAL.relationship_first_touch_block(
        conn,customer,history,account["address"])
    if old_referral_block:
        return {"created":False,"blocked":"historical_referral_route_already_known"}
    if FIRST._restriction_errors(customer,history) or not POOL._historical_research_allowed(account["legacy_id"],conn=conn):
        return {"created":False,"blocked":"historical_stop_or_review"}
    if FIRST._has_touch(conn,customer["id"]) or FIRST._has_customer_inbound(conn,customer["id"]):
        return {"created":False,"blocked":"already_contacted_or_replied"}
    if FIRST._active_draft(conn,customer["id"]):
        return {"created":False,"blocked":"existing_active_draft"}
    contact=conn.execute(
        "SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=?",
        (customer["id"],account["address"])
    ).fetchone()
    contact=dict(contact) if contact else {}
    if FIRST._contact_errors(contact):
        return {"created":False,"blocked":"contact_not_verified","provider_called":False}
    import email_generation_preflight as PRE
    admission=PRE.new_first_touch(conn,customer,contact)
    if not admission["allowed"]:
        return {"created":False,**admission}
    _,products=FIRST._products(conn,history)
    # Lack of verified customer-specific grade interest is normal for first
    # contact. The Provider uses Lanjing's confirmed SELLABLE product families
    # for a brief, non-presumptive intro; never invent a buyer's grade demand.
    continuity=CONTINUITY.classify(history,recipient_email=account["address"])
    eligible={str(x["code"]).upper():str(x["code"]) for x in products if x.get("code")}
    prior=(continuity["sampled_codes"]
           if continuity["stage"] in ("sample_shipped","sample_discussed")
           else continuity["quoted_codes"])
    relevant=[eligible[str(code).upper()] for code in prior if str(code).upper() in eligible]
    matched=relevant[:3] if relevant else account["product_codes"][:3]
    # Mandatory routed Codex Provider; no deterministic template fallback.
    from lanjing_verified_research_outreach_service import _ai_first_touch_copy
    import email_ai_provider as AIP
    packed_history=REFERRAL.provider_history_pack(
        history,company_domain=customer.get("domain") or "")
    warm={
        "personal_continuity":continuity if continuity.get("has_personal_relationship") else None,
        "evidence":REFERRAL.provider_incremental_evidence(
            history,packed_history,limit=16),
        "full_historical_relationship":packed_history,
        "allowed_products":[{"code":code} for code in matched],
        "product_matches":[{"code":code,"basis":(
                            "documented_quote_or_sample" if code in relevant
                            else "historical_only")}
                           for code in matched],
    }
    # The official-contact copy worker has a durable unchanged-evidence
    # reject guard. The retained-customer activation path MUST share it:
    # otherwise the same stalled customer is re-drafted by Codex on every
    # Orchestrator tick while the other worker's cache stays empty.
    import provider_efficiency_guard as EFFICIENCY
    import provider_skill_retrieval as SOURCE_SKILLS
    workflow_task="generate_initial_outreach_v1:development_activation"
    digest=EFFICIENCY.evidence_digest(
        customer,contact,{
            "full_historical_relationship":warm["full_historical_relationship"],
            "evidence":warm["evidence"],
            "personal_continuity":warm["personal_continuity"],
            "allowed_products":warm["allowed_products"],
            "product_matches":warm["product_matches"],
            "recipient":account["address"],
        },prompt_version=VERSION,model=AIP.current_model(),
        seller_catalogue_revision=EFFICIENCY.seller_catalogue_revision(conn),
        skill_source_revision=SOURCE_SKILLS.source_revision(AIP.LBC.SKILL_PATHS))
    if not EFFICIENCY.can_attempt(
            conn,customer["id"],digest,task_name=workflow_task):
        return {"created":False,"blocked":"identical_provider_copy_rejected",
                "provider_called":False}
    diagnostics={}
    if conn.in_transaction:
        conn.commit()
    subject,body,copy_origin=_ai_first_touch_copy(
        conn,customer,contact,warm_context=warm,
        rejection_info=diagnostics)
    if copy_origin!="ai_provider":
        EFFICIENCY.mark(conn,customer["id"],digest,copy_origin,
                        reason=",".join(diagnostics.get("reasons") or [copy_origin]),
                        task_name=workflow_task)
        return {"created":False,"blocked":copy_origin}
    if FIRST.copy_errors(subject,body):
        EFFICIENCY.mark(conn,customer["id"],digest,"copy_policy",
                        reason="first_touch_copy_policy",task_name=workflow_task)
        return {"created":False,"blocked":"first_touch_copy_policy"}
    provider=AIP.provider_status()
    draft={"subject":subject,"body":body,
           # Preserve the sender seen before this exact AI Provider request.
           "sender_binding":diagnostics.get("sender_binding"),
           "provider":{"mode":provider["mode"],
                       "model":provider["effective_model"]},
           "prompt_version":VERSION,
           "audit_reason":"Alex Li 原洛可客户个人关系延续；澜晶独立交易主体；报价样品依证据分层，人工批准前不可发送",
           "metadata":{"company_id":"LANJING","workflow":VERSION,
                       "legacy_customer_id":account["legacy_id"],
                       "legacy_evidence_refs":account["evidence_refs"][:5],
                       "referral_contact_id":account["legacy_contact_id"],
                       "official_contact_id":account.get("official_contact_id"),
                       "historical_only":True,"new_thread":True,
                       "personal_continuity":"alex_li" if continuity["has_personal_relationship"] else None,
                       "continuity_stage":continuity["stage"],
                       "continuity_evidence_refs":continuity["evidence_refs"],
                       "historical_quote_sent_verified":continuity["historical_sent_quote_verified"],
                        "historical_sample_shipped_verified":continuity["historical_sample_shipped_verified"],
                        "same_factory_verified":False,
                        "buyer_product_decision":diagnostics.get("buyer_product_decision"),
                        "buyer_product_provider_strategy":diagnostics.get(
                            "buyer_product_provider_strategy"),
                        "ai_provider_required":True,"copy_origin":copy_origin,
                       "cadence_days_after_actual_send":[7,15,30]}}
    result=AWS._create_email_draft(
        conn,customer,contact,task_id,"legacy_buyer_pool","not_contacted",
        draft,actor="lanjing_development_activation")
    if not result.get("created"):
        EFFICIENCY.mark(conn,customer["id"],digest,"approval_policy",
                        reason=str(result.get("blocked") or "approval_guard"),
                        task_name=workflow_task)
        return {"created":False,"blocked":str(result.get("blocked") or "approval_guard")}
    out=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",(result["outbox_id"],)).fetchone())
    # At draft creation the email is intentionally NOT approved. Full
    # pre_send_errors belongs to approval/dispatch, where its approval-hash and
    # send-time checks apply. Only enforce fresh recipient/policy + structural
    # signature/hash checks now.
    blockers=FIRST.approval_errors(conn,out)
    if not EOS.signature_payload_consistent(out,conn=conn):
        blockers.append("signature_payload_mismatch")
    if EOS.compute_content_hash(out)!=out["content_hash"]:
        blockers.append("draft_content_hash_mismatch")
    if blockers:
        # Roll back the invalid outbox, then commit the unchanged-evidence
        # rejection OUTSIDE that transaction. Never recreate on every tick.
        conn.rollback()
        EFFICIENCY.mark(conn,customer["id"],digest,"approval_policy",
                        reason="; ".join(blockers[:3]),task_name=workflow_task)
        return {"created":False,"blocked":"post_provider_draft_integrity",
                "reasons":blockers,"provider_called":True}
    conn.execute(
        "UPDATE tasks SET kind='waiting',task_type='first_touch',"
        "processing_state='awaiting_email_approval',is_send=1,"
        "requires_approval=1,updated_at=? WHERE id=?",
        (now_str(),task_id))
    conn.commit()
    EFFICIENCY.mark(conn,customer["id"],digest,"draft_created",
                    reason="awaiting_human_approval",task_name=workflow_task)
    return {"created":True,"outbox_id":result["outbox_id"],
            "status":"awaiting_approval","sent":False}

def promote_prepared(conn=None, *, limit=4):
    """Revisit stalled verified/referred historical leads; never send directly."""
    import email_ai_provider as AIP
    if AIP.quota_wait_state("generate_initial_outreach_v1"):
        return {"ok":True,"processed":0,"results":[],"drafts_created":0,"waiting":"provider_quota_wait","sent":False}
    own=conn is None
    conn=conn or get_conn()
    try:
        FIRST._scope(conn)
        output=[]
        pending=[dict(r) for r in conn.execute(
            "SELECT * FROM tasks WHERE task_type=? AND status='open' "
            "AND processing_state='contact_preflight' AND due_date<=? "
            "ORDER BY priority,due_date,id LIMIT ?",
            (TYPE,now_str(),max(0,min(int(limit),8)))
        )]
        for task in pending:
            try:
                cust,hist=FIRST._facts(conn,task["customer_id"])
                legacy=conn.execute(
                    "SELECT legacy_customer_id FROM lanjing_history_links WHERE lanjing_customer_id=?",
                    (task["customer_id"],)
                ).fetchone()
                if not legacy or not POOL._historical_research_allowed(legacy[0],conn=conn):
                    output.append({"task_id":task["id"],"blocked":"historical_suppression"})
                    continue
                contact=contact_choice(hist,cust,conn=conn)
                referral=REFERRAL.explicit_referral(
                    hist,company_domain=cust.get("domain") or "")
                _,products=FIRST._products(conn,hist)
                if not contact:
                    reason=("historical_referral_verification_required"
                            if referral["known"] else "verified_contact_missing")
                    staged=(REFERRAL.stage_explicit_referral_candidates(
                        conn,cust,hist) if referral["known"] else None)
                    # Do not let the same impossible 'contact_preflight' row
                    # monopolize every 3-minute dispatch. Hand it to the
                    # bounded replacement worker; never relax an old referral.
                    conn.execute(
                        """UPDATE tasks SET processing_state='needs_contact_replacement',
                           action=?,requires_approval=0,
                           next_worker_at=NULL,updated_at=?
                           WHERE id=? AND status='open'
                             AND processing_state='contact_preflight'""",
                        ("优先核实已有采购转介，禁止退回公共邮箱"
                         if referral["known"] else
                         "自主核验官网采购联系人，禁止未核实地址发送",
                         now_str(),task["id"]))
                    conn.commit()
                    output.append({"task_id":task["id"],"blocked":reason,
                                   "referral_staged":staged})
                    continue
                ref=dict(conn.execute(
                    "SELECT * FROM contacts WHERE customer_id=? AND lower(trim(email))=?",
                    (task["customer_id"],contact[2])
                ).fetchone() or {})
                if not ref:
                    output.append({"task_id":task["id"],"blocked":"missing_staged_contact"})
                    continue
                check=_verify_staged(conn,ref["id"])
                if not check.get("ready"):
                    blocked=check.get("blocked") or "contact_pending_verification"
                    if blocked in ("invalid_mx_or_bounced","explicit_do_not_send",
                                   "human_opt_out_history","history_or_contact_suppression"):
                        conn.execute(
                            "UPDATE tasks SET processing_state='needs_contact_replacement',"
                            "action='核对或更换有效采购联系人后再推进澜晶邮件',"
                            "note=note||?,updated_at=? WHERE id=? AND "
                            "processing_state='contact_preflight'",
                            ("\\n联系人自动预检拦截："+blocked+"；原地址禁止投递。",now_str(),task["id"])
                        )
                        conn.commit()
                    else:
                        # Transient DNS errors should not make the loop stall
                        # every few minutes or hide the task forever.
                        retry=(now_bj()+dt.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
                        conn.execute(
                            "UPDATE tasks SET due_date=?,processing_state='contact_preflight',"
                            "note=note||?,updated_at=? WHERE id=?",
                            (retry,"\\nMX 预检临时失败，六小时后重试："+blocked,now_str(),task["id"])
                        )
                        conn.commit()
                    output.append({"task_id":task["id"],"blocked":blocked})
                    continue
                priority=POOL._historical_priority(
                    {**cust,"legacy_customer_id":legacy[0]})
                account={"customer":cust,"legacy_id":legacy[0],
                         "legacy_contact_id":contact[1],"address":contact[2],
                         "referral":contact[3],"product_codes":[p["code"] for p in products[:3]],
                         "evidence_refs":priority["evidence_refs"]}
                prepared=_make_approval_draft(conn,task["id"],account)
                if prepared.get("blocked")=="provider_quota_wait":
                    output.append({"task_id":task["id"],**prepared})
                    break
                if prepared.get("blocked") in (
                    "identical_provider_copy_rejected",
                    "provider_copy_rejected_cached",
                    "provider_copy_rejected",
                    "first_touch_copy_policy","post_provider_draft_integrity"):
                    # No new evidence / unchanged rejected Provider copy:
                    # defer only this task, allowing P3/P4 to fill capacity.
                    # The same specialist checks source changes again at
                    # the next bounded interval; never call Provider here.
                    due=(now_bj()+dt.timedelta(hours=12)).strftime(
                        "%Y-%m-%d %H:%M:%S")
                    conn.execute(
                        """UPDATE tasks SET due_date=?,next_worker_at=?,
                           kind='waiting',requires_approval=0,
                           updated_at=?,action=? WHERE id=?
                           AND status='open'
                           AND processing_state='contact_preflight'""",
                        (due,due,now_str(),
                         "等待新证据或生成条件变化后重新评估首封邮件",
                         task["id"]))
                    conn.commit()
                    prepared={**prepared,"deferred_until":due,
                              "provider_called":False}
                output.append({"task_id":task["id"],**prepared})
            except Exception as exc:
                conn.rollback()
                reason=type(exc).__name__+":"+str(exc)[:150]
                retry=(now_bj()+dt.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
                conn.execute("""UPDATE tasks SET due_date=?,next_worker_at=?,updated_at=?
                    WHERE id=? AND status='open' AND processing_state='contact_preflight'""",
                    (retry,retry,now_str(),task["id"]))
                SV.log_change(conn,"tasks",task["id"],"next_worker_at",task.get("next_worker_at"),retry,
                    reason="邮件生成/入库异常退避："+reason,actor="lanjing_development_activation")
                conn.commit()
                output.append({"task_id":task["id"],"blocked":reason,"deferred_until":retry})
        return {"ok":True,"items":output,
                "created":sum(x.get("created",False) for x in output),
                "sent":False}
    finally:
        if own:conn.close()


def repair_pending_development_closings(conn, *, apply: bool = False) -> dict:
    """Repair HTML-only sign-off loss in unapproved Lanjing activation drafts.

    Never edits sent/scheduled/approved emails. Rebinds content hashes and
    resets any stale approval only after checking the original row version.
    """
    import email_outbox_service as EOS
    import luoke_business_context as LBC
    import services as SV

    FIRST._scope(conn)
    if LBC.PUBLIC_BRAND != "lanjing":
        raise RuntimeError("Lanjing-only email repair")
    # Read, never seed/modify signature settings before BEGIN IMMEDIATE.
    # Signature service's load_runtime() writes INSERT OR IGNORE, which would
    # otherwise leave an implicit transaction open and break the repair lock.
    signature_settings = conn.execute(
        """SELECT signature_text,signature_html
           FROM email_signature_settings WHERE company_id='LANJING'"""
    ).fetchone()
    if not signature_settings:
        raise RuntimeError("Lanjing signature configuration missing")
    LBC.EMAIL_SIGNATURE_TEXT = signature_settings["signature_text"]
    LBC.EMAIL_SIGNATURE_HTML = signature_settings["signature_html"]
    rows = [dict(row) for row in conn.execute(
        """SELECT * FROM email_outbox
           WHERE status='awaiting_approval'
             AND approval_status='awaiting_approval'
           ORDER BY id"""
    )]
    candidates = []
    for row in rows:
        try:
            metadata = json.loads(row.get("ai_metadata_json") or "{}")
        except (TypeError, ValueError):
            continue
        if metadata.get("workflow") not in FIRST_TOUCH_WORKFLOW_VERSIONS:
            continue
        body = str(row.get("body_text") or "")
        if body.count("Best regards,") != 1:
            continue
        if "Best regards," in str(row.get("body_html") or ""):
            continue
        if not body.rstrip().endswith(LBC.EMAIL_SIGNATURE_TEXT.strip()):
            continue
        html = LBC.ensure_email_html_signature(body)
        if html.count("Best regards,") != 1:
            raise RuntimeError("HTML greeting still missing or duplicated")
        after = {**row, "body_html": html}
        digest = EOS.compute_content_hash(after)
        if digest == row["content_hash"]:
            raise RuntimeError("Changed HTML did not update content hash")
        candidates.append((row, html, digest))
    if apply and candidates:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for row, html, digest in candidates:
                changed = conn.execute(
                    """UPDATE email_outbox SET body_html=?,content_hash=?,
                       approval_status='awaiting_approval',
                       approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
                       updated_at=?
                       WHERE id=? AND status='awaiting_approval'
                         AND approval_status='awaiting_approval'
                         AND content_hash=?""",
                    (html, digest, now_str(), row["id"], row["content_hash"]),
                ).rowcount
                if changed != 1:
                    raise RuntimeError("Draft changed during repair; transaction aborted")
                SV.log_change(
                    conn, "email_outbox", row["id"], "body_html",
                    "HTML sign-off missing", "HTML sign-off restored",
                    reason="澜晶首封开发待审批邮件 HTML Best regards 修复；同步内容哈希，未发送",
                    actor="lanjing_html_closing_repair",
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True, "candidates":len(candidates),
            "updated": len(candidates) if apply else 0,
            "ids":[row["id"] for row,_,_ in candidates],
            "sent":False,"approved":False}


def revise_pending_personal_continuity(conn, *, apply: bool = False) -> dict:
    """Update only untouched approval-stage generic activation templates.

    Compare-and-swap protects simultaneous human editing; every revision
    invalidates prior approvals. This never modifies sent/scheduled messages,
    attachments, routing, approval decisions, or Luoke's archived records.
    """
    import email_outbox_service as EOS
    import luoke_business_context as LBC
    import services as SV

    FIRST._scope(conn)
    if LBC.PUBLIC_BRAND != "lanjing":
        raise RuntimeError("Personal continuity rewrite only permitted in LANJING")
    current_sig = conn.execute(
        "SELECT signature_text,signature_html FROM email_signature_settings WHERE company_id='LANJING'"
    ).fetchone()
    if not current_sig:
        raise RuntimeError("Lanjing signature settings unavailable")
    LBC.EMAIL_SIGNATURE_TEXT=current_sig["signature_text"]
    LBC.EMAIL_SIGNATURE_HTML=current_sig["signature_html"]
    pending=[dict(x) for x in conn.execute(
        """SELECT * FROM email_outbox WHERE status='awaiting_approval'
             AND approval_status='awaiting_approval'
             ORDER BY id"""
    )]
    proposed=[]
    skipped=[]
    for old in pending:
        try:
            metadata=json.loads(old.get("ai_metadata_json") or "{}")
        except (TypeError, ValueError):
            skipped.append((old["id"],"metadata_unreadable"))
            continue
        if (metadata.get("workflow") not in FIRST_TOUCH_WORKFLOW_VERSIONS
                or metadata.get("personal_continuity")):
            continue
        # The original deterministic template is uniquely identifiable.
        # Anything an operator has edited manually must remain untouched.
        authored=str(old.get("body_text") or "").split(
            "\n\nBest regards,",1
        )[0]
        if (not authored.startswith("Dear ") or
                "I am Alex Li from Qingdao Lanjing Chemical Co., Ltd. in China." not in authored or
                "We offer additives for plastic and polymer applications." not in authored or
                "Would you be the right colleague for this" not in authored):
            skipped.append((old["id"],"possible_human_edit"))
            continue
        customer,history=FIRST._facts(conn,old["customer_id"],old["to_addr"])
        if FIRST._restriction_errors(customer,history,old["to_addr"]):
            skipped.append((old["id"],"customer_suppression"))
            continue
        continuity=CONTINUITY.classify(history,recipient_email=old["to_addr"])
        if not continuity["has_personal_relationship"]:
            skipped.append((old["id"],"no_personal_relationship_evidence"))
            continue
        contact=conn.execute(
            "SELECT * FROM contacts WHERE id=? AND customer_id=?",
            (old["contact_id"],old["customer_id"])
        ).fetchone()
        contact=dict(contact) if contact else {}
        if FIRST._contact_errors(contact):
            skipped.append((old["id"],"contact_not_verified"))
            continue
        _,products=FIRST._products(conn,history)
        eligible={str(x["code"]).upper():str(x["code"]) for x in products if x.get("code")}
        related=continuity["sampled_codes"] if continuity["stage"] in ("sample_shipped","sample_discussed") else continuity["quoted_codes"]
        matched=[eligible[str(c).upper()] for c in related if str(c).upper() in eligible][:3]
        if not matched:
            matched=[x["code"] for x in products[:3]]
        copy=CONTINUITY.copy_for_customer(continuity,str(contact.get("name") or ""),matched)
        if FIRST.copy_errors(copy["subject"],copy["body"]):
            skipped.append((old["id"],"copy_policy"))
            continue
        after=dict(old)
        after["subject"]=copy["subject"]
        after["body_text"]=LBC.ensure_email_signature(copy["body"])
        after["body_html"]=LBC.ensure_email_html_signature(after["body_text"])
        metadata.update({
            "personal_continuity":"alex_li",
            "continuity_stage":continuity["stage"],
            "continuity_evidence_refs":continuity["evidence_refs"],
            "historical_quote_sent_verified":continuity["historical_sent_quote_verified"],
            "historical_sample_shipped_verified":continuity["historical_sample_shipped_verified"],
            "same_factory_verified":False,
        })
        after["ai_metadata_json"]=json.dumps(metadata,ensure_ascii=False)
        after["content_hash"]=EOS.compute_content_hash(after)
        blockers=FIRST.approval_errors(conn,after)
        blockers+=EOS.outbound_closing_errors(after,conn=conn)
        if not EOS.signature_payload_consistent(after,conn=conn):
            blockers.append("signature_mismatch")
        if blockers:
            skipped.append((old["id"],"policy_blocked:"+",".join(blockers[:2])))
            continue
        proposed.append((old,after))
    if apply and proposed:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for before,after in proposed:
                count=conn.execute(
                    """UPDATE email_outbox SET subject=?,body_text=?,body_html=?,
                       ai_metadata_json=?,content_hash=?,approved_content_hash=NULL,
                       approved_at=NULL,approved_by=NULL,updated_at=?
                       WHERE id=? AND status='awaiting_approval'
                         AND approval_status='awaiting_approval' AND content_hash=?""",
                    (after["subject"],after["body_text"],after["body_html"],
                     after["ai_metadata_json"],after["content_hash"],now_str(),
                     before["id"],before["content_hash"])
                ).rowcount
                if count!=1:
                    raise RuntimeError("Draft modified concurrently; abort and reread")
                SV.log_change(
                    conn,"email_outbox",before["id"],"body_text",
                    "generic_first_touch","alex_li_personal_continuity",
                    reason="真实洛可个人历史关系分层改写澜晶首封待审批邮件；原报价/寄样与原工厂不可无证据承诺；没有发送",
                    actor="lanjing_personal_continuity",
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok":True,"eligible":len(proposed),
            "updated":len(proposed) if apply else 0,
            "drafts":[{"id":old["id"],"customer_id":old["customer_id"],
                       "stage":json.loads(after["ai_metadata_json"])["continuity_stage"]}
                      for old,after in proposed],
            "skipped":skipped,"sent":False,"approved":False}


def recover_replacement_contacts(conn=None, *, limit=1, current=None, research_fn=None):
    """Own blocked warm-contact tasks: find a new official channel, never unblock the old one."""
    import crm_contact_research_service as RESEARCH
    own = conn is None
    conn = conn or get_conn()
    current = current or now_bj()
    stamp = current.strftime("%Y-%m-%d %H:%M:%S")
    items = []
    try:
        FIRST._scope(conn)
        pending = [dict(r) for r in conn.execute(
            "SELECT * FROM tasks WHERE task_type=? AND status='open' "
            "AND processing_state='needs_contact_replacement' AND due_date<=? "
            "ORDER BY priority,due_date,id LIMIT ?", (TYPE,stamp,max(0,min(int(limit),2))))]
        for task in pending:
            attempt = int(task.get("attempt_index") or 0)
            delay = dt.timedelta(hours=6 if attempt < 1 else 48) if attempt < 2 else dt.timedelta(days=30)
            blocked = "no_verified_alternative"
            try:
                customer,history = FIRST._facts(conn,task["customer_id"])
                legacy = history["company"]["legacy_customer_id"]
                if FIRST._restriction_errors(customer,history) or not POOL._historical_research_allowed(legacy,conn=conn):
                    blocked = "historical_suppression"
                    delay = dt.timedelta(days=30)
                elif FIRST._has_touch(conn,customer["id"]) or FIRST._active_draft(conn,customer["id"]) or FIRST._has_customer_inbound(conn,customer["id"]):
                    blocked = "existing_business_successor"
                    conn.execute("UPDATE tasks SET status='cancelled',processing_state='superseded',updated_at=? WHERE id=?",
                                 (stamp,task["id"]))
                    conn.commit()
                    items.append({"task_id":task["id"],"blocked":blocked})
                    continue
                elif (referral:=REFERRAL.explicit_referral(
                        history,company_domain=customer.get("domain") or ""))["known"]:
                    # An authenticated old customer has ALREADY supplied a
                    # route to procurement. This is a relationship/recipient
                    # verification job, not an open invitation to re-contact
                    # the generic company mailbox from scratch.
                    staged=REFERRAL.stage_explicit_referral_candidates(
                        conn,customer,history)
                    conn.commit()
                    selected=contact_choice(history,customer,conn=conn)
                    chosen=(conn.execute(
                        """SELECT * FROM contacts WHERE customer_id=?
                           AND lower(trim(email))=?""",
                        (customer["id"],selected[2])).fetchone()
                        if selected else None)
                    verified=(dict(chosen) if chosen else None)
                    if (selected and verified
                            and not FIRST._contact_errors(verified)
                            and not FIRST._restriction_errors(
                                customer,history,selected[2])):
                        _,products=FIRST._products(conn,history)
                        priority=POOL._historical_priority(
                            {**customer,"legacy_customer_id":legacy})
                        result=_make_approval_draft(conn,task["id"],{
                            "customer":customer,"legacy_id":legacy,
                            "legacy_contact_id":selected[1],
                            "address":selected[2],
                            "referral":True,
                            "product_codes":[x["code"] for x in products[:3]],
                            "evidence_refs":priority["evidence_refs"]})
                        if result.get("created"):
                            items.append({"task_id":task["id"],
                                          "historical_referral":True,**result})
                            continue
                    # No valid new-company authorization for the historical
                    # route: preserve hard stops and request a narrowly
                    # scoped review, not endless generic website searches.
                    conn.execute(
                        """UPDATE tasks SET processing_state='needs_human',
                           kind='action',is_send=0,
                           action='核实历史采购转介邮箱及禁发限制，不重复向公共邮箱转介',
                           updated_at=?,note=note||?
                           WHERE id=? AND status='open'
                             AND processing_state='needs_contact_replacement'""",
                        (stamp,"\n历史客户已给出采购转介："+
                         ", ".join(x["email"] for x in referral["targets"][:5])+
                         "。需核实旧邮箱硬限制和当前新公司联系资格。",task["id"]))
                    conn.commit()
                    items.append({"task_id":task["id"],
                                  "blocked":"historical_referral_verification_required",
                                  "staged":staged,"needs_human":True})
                    continue
                else:
                    def alternatives():
                        return [dict(r) for r in conn.execute(
                            "SELECT * FROM contacts WHERE customer_id=? AND trim(COALESCE(email,''))<>'' "
                            "AND COALESCE(verify_result,'') NOT IN ('退信','封禁','无MX','语法非法') "
                            "AND (COALESCE(is_do_not_send,0)=0 OR (verify_result='待核验' AND verify_note=?)) "
                            "ORDER BY CASE role_class WHEN '采购' THEN 0 WHEN 'R&D' THEN 1 ELSE 2 END,id",
                            (customer["id"],RESEARCH.PENDING_VERIFY_NOTE))
                            if str(r["source"] or "").startswith(RESEARCH.SOURCE_PREFIX+":")
                            and RESEARCH._official_source_for_domain(
                                str(r["source"]).split(":",1)[1],customer.get("domain"))]
                    choices = alternatives()
                    if not choices:
                        if conn.in_transaction:
                            conn.commit()
                        research = RESEARCH.research_customer_contacts(
                            conn,customer["id"],research_fn=research_fn,allow_official_referral=True)
                        conn.commit()
                        attempt += 1
                        choices = alternatives()
                    _,products = FIRST._products(conn,history)
                    result = {}
                    for contact in choices[:3]:
                        verified = _verify_staged(conn,contact["id"])
                        conn.commit()
                        if not verified.get("ready"):
                            blocked = verified.get("blocked") or blocked
                            continue
                        account = {"customer":customer,"legacy_id":legacy,
                                   "legacy_contact_id":None,"official_contact_id":contact["id"],
                                   "address":contact["email"],"referral":True,
                                   "product_codes":[p["code"] for p in products[:3]],
                                   "evidence_refs":[contact["source"]]}
                        result = _make_approval_draft(conn,task["id"],account)
                        if result.get("created"):
                            items.append({"task_id":task["id"],"replacement_contact_id":contact["id"],**result})
                            break
                        blocked = result.get("blocked") or blocked
                        conn.rollback()
                        if blocked in ("approval_cap_reached","approval_capacity_reserved"):
                            delay = dt.timedelta(minutes=10)
                            break
                    else:
                        result = {}
                    if result.get("created"):
                        continue
            except Exception as exc:
                conn.rollback()
                blocked = type(exc).__name__+":"+str(exc)[:120]
            due = (current+delay).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """UPDATE tasks SET kind='waiting',is_send=0,due_date=?,next_worker_at=?,
                   attempt_index=?,max_attempts=3,last_worker_at=?,updated_at=?,
                   note=note||? WHERE id=? AND status='open'
                   AND processing_state='needs_contact_replacement'""",
                (due,due,attempt,stamp,stamp,
                 "\nAgent 联系人替换核验："+blocked+"；原禁发地址保持禁用；下一节点："+due+
                 " 北京时间。成功：官网新渠道独立核验后准备待审批稿；失败：有限重试后每30天复核。",
                 task["id"]))
            conn.commit()
            items.append({"task_id":task["id"],"blocked":blocked,"next_check":due})
        return {"ok":True,"items":items,"created":sum(bool(x.get("created")) for x in items),
                "sent":False,"approved":False}
    finally:
        if own:
            conn.close()


def activate(conn=None, *, max_items=PER_CYCLE, current=None):
    own=conn is None
    conn=conn or get_conn()
    current=current or now_bj()
    try:
        pending=conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status='open' AND (task_type=? OR "
            "(task_type='first_touch' AND note LIKE '洛可历史有效回复/转介优先开发%'))",
            (TYPE,)
        ).fetchone()[0]
        limit=max(0,min(max_items,PER_CYCLE,MAX_ACTIVE-pending))
        chosen=candidates(conn)[:limit]
        slots=review_dates(current,len(chosen))
        out=[]
        for account,due in zip(chosen,slots):
            try:
                staged=(
                    {"contact_id":account["existing_contact_id"]}
                    if account.get("existing_contact_id") else
                    FIRST.stage_contact(conn,account["customer"]["id"],
                                        account["legacy_contact_id"],account["address"])
                )
                conn.commit()
            except Exception as exc:
                conn.rollback()
                out.append({"customer_id":account["customer"]["id"],"blocked":str(exc)[:160]})
                continue
            ident=IdGen(conn,"tasks","TSK").next()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,status,is_send,
                   task_type,processing_state,requires_approval,note,created_at,updated_at)
                   VALUES(?,?,?,?,'action','A','open',0,?,'contact_preflight',1,?,?,?)""",
                (ident,account["customer"]["id"],"准备并审核澜晶首次开发方案",due,TYPE,
                 "洛可历史有效回复/转介优先开发；联系人："+account["address"]
                 +"；历史来源："+str(account.get("legacy_contact_id") or account.get("existing_contact_id") or "unknown")
                 +"；产品："+", ".join(account["product_codes"])
                 +"；证据："+", ".join(account["evidence_refs"][:3])
                 +"。需要独立核验联系人；任何邮件均须人工批准。"
                 +"首封实际发送后再安排第7、15、30天复核与跟进。",
                 now_str(),now_str()))
            conn.commit()
            verified=_verify_staged(conn,staged["contact_id"])
            draft={"created":False,"blocked":"contact_pending_verification"}
            if verified["ready"]:
                try:
                    draft=_make_approval_draft(conn,ident,account)
                except Exception as exc:
                    conn.rollback()
                    draft={"created":False,"blocked":str(exc)[:260]}
            out.append({"customer_id":account["customer"]["id"],
                        "customer_name":account["customer"]["name"],
                        "task_id":ident,"date":due,"contact_id":staged["contact_id"],
                        "email":account["address"],"priority":account["score"],
                        "verification":verified,"draft":draft})
        return {"ok":True,"created":out,"count":len([x for x in out if x.get("task_id")]),
                "version":VERSION,"approved":False,"sent":False}
    finally:
        if own:conn.close()
