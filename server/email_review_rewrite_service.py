"""Owner-triggered AI rewriting of unsent review drafts.

No SMTP, queue, approval, or research-worker invocation here. Provider work
runs without a database write transaction; the old draft is archived only
after fresh content passes validation and atomic rechecks.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path

import email_ai_provider as AIP
import buyer_product_decision_service as BUYER_DECISION
import email_outbox_service as EOS
import email_reply_builder as ERB
import first_touch_evidence_brief as EVIDENCE
import first_touch_grade_confidence as GRADE
import first_touch_catalog_supply_offers as PORTFOLIO
import lanjing_verified_research_outreach_service as FIRST_COPY
import luoke_business_context as LBC
import multi_sales_email_policy as PERSONAL
import services as SV
from db import IdGen, now_str

VERSION = "owner-review-rewrite-v1"
_LOCKS = [threading.Lock() for _ in range(97)]
_ROOT = Path(__file__).resolve().parents[1]
_POLICY_FILES = (
    "AGENTS.md", "server/provider_writing_policy.py",
    "server/email_ai_provider.py",
    "server/first_touch_commercial_writing.py",
    "server/lanjing_verified_research_outreach_service.py",
    "server/first_touch_evidence_brief.py",
    "server/first_touch_catalog_supply_offers.py",
    "server/buyer_product_decision_service.py",
)


class RewriteError(ValueError):
    pass


def _dict(row):
    return dict(row) if row is not None else None


def _policy_revision():
    digest=hashlib.sha256()
    for name in _POLICY_FILES:
        path=_ROOT/name
        if path.is_file():
            digest.update(name.encode())
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:20]


def _prior_replacement(conn, old_id):
    from database_access import sql_for
    try:
        row=conn.execute(
            sql_for(
                conn,
                sqlite="""SELECT id,status FROM email_outbox
                   WHERE json_extract(ai_metadata_json,'$.review_rewrite.source_email_id')=?
                   ORDER BY created_at DESC,id DESC LIMIT 1""",
                pg="""SELECT id,status FROM email_outbox
                   WHERE CASE WHEN pg_input_is_valid(ai_metadata_json,'jsonb')
                         THEN ai_metadata_json::jsonb->'review_rewrite'->>'source_email_id'
                         END=%s
                   ORDER BY created_at DESC,id DESC LIMIT 1""",
            ),(old_id,)).fetchone()
        return _dict(row)
    except Exception:
        return None


def _safe_old(row):
    if not row or row.get("status") not in ("draft","awaiting_approval"):
        raise RewriteError("仅未批准、未发送的待审核草稿可以使用 AI 重新撰写")
    if row.get("approval_status")=="approved" or row.get("approved_at") or row.get("approved_content_hash"):
        raise RewriteError("已有有效或历史批准，请先撤销批准，再重新撰写")
    if any(row.get(x) for x in (
        "scheduled_at","sent_at","smtp_message_id","email_mcp_msgid",
        "crm_event_id","review_held_at",
    )) or str(row.get("smtp_status") or "").lower() in ("accepted","sent","sending"):
        raise RewriteError("邮件已挂起、进入定时或 SMTP 流程，禁止 AI 重新撰写")
    if row.get("content_hash") and EOS.compute_content_hash(row)!=row["content_hash"]:
        raise RewriteError("邮件内容哈希异常，须先人工核查")
    return row


def _relevant_offers(conn, customer, mail, contact, *, max_offers=8):
    full=LBC.allowed_products(conn)
    catalog={str(x.get("code") or "").upper():x for x in full}
    hints=FIRST_COPY._intake_sellable_offer_hints(conn,customer,catalog)
    # The original first-touch worker already uses this catalog mapping.
    # Review rewriting must obtain exactly the same seller examples even
    # when the buyer has not published any exact SKU on their website.
    portfolio=PORTFOLIO.provider_options(conn,customer["id"],catalog)
    preselected={x["code"] for x in hints}
    official=EVIDENCE.from_research(conn,customer["id"],customer.get("domain"))
    try:
        qualified=GRADE.allowed_codes(GRADE.evaluate(
            conn,customer["id"],customer.get("domain"),
            official.get("application_fit_products") or []))
    except Exception:
        qualified=set()
    options=list(hints)+list(portfolio)
    for offer in official.get("application_fit_products") or []:
        code=str(offer.get("code") or "").upper()
        if code in catalog and code in qualified and code not in preselected:
            options.append({**catalog[code],"code":code,
                            "basis":"independent_official_application_fit_not_purchase"})
    # Buyer-stated grades (not seller's prior promotion) can be discussed
    # when they exist in the seller's live catalogue.
    if mail.get("reply_to_inbound_id"):
        inbound=conn.execute(
            "SELECT body_text,subject FROM email_inbound WHERE id=? AND customer_id=?",
            (mail["reply_to_inbound_id"],customer["id"])).fetchone()
        if inbound:
            for code in LBC.product_mentions((inbound["subject"] or "")+"\n"+
                                              (inbound["body_text"] or "")):
                if code in catalog and code not in {x["code"] for x in options}:
                    options.append({**catalog[code],"basis":"buyer_inbound_grade_mentioned_not_supply_confirmed"})
    dedup={}
    for x in options:
        if x.get("code") not in dedup:dedup[x["code"]]=x
    offers=list(dedup.values())[:max_offers]
    return offers, official, preselected, full, portfolio


def _contact_stamp(contact):
    if not contact:return ""
    keys=("id","customer_id","name","role","role_class","email",
          "is_do_not_send","verify_result","verified_at","source","notes")
    payload={k:contact.get(k) for k in keys}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,
                           ensure_ascii=False,default=str).encode()).hexdigest()


def _continuity_stamp(conn,cid):
    sent=conn.execute(
        """SELECT COUNT(*),MAX(COALESCE(sent_at,created_at))
           FROM email_outbox WHERE customer_id=?
             AND status IN ('sent','sent_archive_failed')""",(cid,)).fetchone()
    inbound=conn.execute(
        """SELECT COUNT(*),MAX(received_at_bj)
           FROM email_inbound WHERE customer_id=?""",(cid,)).fetchone()
    return tuple(sent)+tuple(inbound)


def _history(conn, customer_id, to_addr, *,
             owner_user_id=None, mailbox_account_id=None):
    import ai_mailbox_history_scope as HISTORY_SCOPE
    scope=(HISTORY_SCOPE.scoped_history(
        conn,customer_id,owner_user_id,mailbox_account_id)
        if owner_user_id else None)
    if scope is None:
        # Minimal standalone fixtures have no personal-mailbox schema.
        sent=conn.execute(
            """SELECT id,to_addr,subject,body_text,sent_at,crm_event_id
               FROM email_outbox WHERE customer_id=?
                 AND status IN ('sent','sent_archive_failed')
               ORDER BY COALESCE(sent_at,created_at) DESC LIMIT 5""",
            (customer_id,)).fetchall()
        inbound=conn.execute(
            """SELECT id,from_addr,subject,body_text,received_at_bj
               FROM email_inbound WHERE customer_id=?
               ORDER BY received_at_bj DESC,id DESC LIMIT 5""",
            (customer_id,)).fetchall()
    else:
        sent=scope["sent"][:5]
        inbound=scope["inbound"][:5]
    return {
        "sent_outbound":[{**dict(r),"body_text":str(r["body_text"] or "")[:2300]}
                         for r in sent],
        "real_inbound":[{**dict(r),"body_text":str(r["body_text"] or "")[:3000]}
                        for r in inbound],
        "recipient":to_addr,
    }


def _rewrite_change_audit(original, new_subject, new_body, decision, proposal):
    """Describe actual changes to a human; never require novelty to approve."""
    prior=str(original.get("body_text") or "").split("Best regards,",1)[0]
    old_codes={str(x).upper() for x in LBC.product_mentions(
        str(original.get("subject") or "")+"\n"+prior)}
    new_codes={str(x).upper() for x in LBC.product_mentions(
        str(new_subject or "")+"\n"+str(new_body or ""))}
    before=sorted(old_codes)
    after=sorted(new_codes)
    same=bool(before and before==after)
    old_meta={}
    try:old_meta=json.loads(original.get("ai_metadata_json") or "{}")
    except (ValueError,TypeError):pass
    old_research=old_meta.get("provider_research") or {}
    new_research=(proposal or {}).get("research") or {}
    def urls(research):
        arr=research.get("sources") or [] if isinstance(research,dict) else []
        return {str(x.get("url") or "").strip() for x in arr
                if isinstance(x,dict) and str(x.get("url") or "").startswith("https://")}
    extra=urls(new_research)-urls(old_research)
    return {
        "version":"rewrite-impact-v1",
        "subject_changed":str(original.get("subject") or "")!=str(new_subject or ""),
        "original_product_codes":before[:8],
        "draft_product_codes":after[:8],
        "same_product_focus":same,
        "new_provider_source_count":len(extra),
        "new_provider_sources_independently_verified":False,
        "selected_product":(decision or {}).get("primary_product"),
        "advisory_only":True,
        "description":(
            "首推产品与旧稿相同。重写完成不等于商业内容得到实质改善；"
            "请重点核对客户具体应用、可提供的价值和提问是否更有针对性。"
            if same else
            "首推产品与旧稿不同；请确认变化有独立证据支持，而不只是为了换型号。"
            if before and after else
            "至少一版没有可识别的具体牌号；请人工比较产品方向与开发目的。"
        ),
    }


def _thread_parent(conn, mail):
    cid=mail["customer_id"]
    if mail.get("reply_to_inbound_id"):
        parent=_dict(conn.execute(
            "SELECT * FROM email_inbound WHERE id=? AND customer_id=?",
            (mail["reply_to_inbound_id"],cid)).fetchone())
        if not parent or not parent.get("message_id"):
            raise RewriteError("原客户来信缺少可信 Message-ID，不能重写回复线程")
        if mail.get("in_reply_to") and mail["in_reply_to"]!=parent["message_id"]:
            raise RewriteError("原稿绑定的回复 Message-ID 与客户来信不一致")
        return parent
    mid=str(mail.get("in_reply_to") or "").strip()
    if not mid:return None
    rows=conn.execute(
        """SELECT * FROM email_outbox WHERE customer_id=? AND smtp_message_id=?
           AND status IN ('sent','sent_archive_failed') AND sent_at IS NOT NULL""",
        (cid,mid)).fetchall()
    if len(rows)!=1:
        raise RewriteError("无法确认唯一的已发送父邮件，禁止伪造原线程")
    sent=dict(rows[0])
    if (str(sent.get("to_addr") or "").strip().casefold()!=
            str(mail.get("to_addr") or "").strip().casefold()):
        raise RewriteError("原线程不是同一收件人，禁止重新撰写")
    if (sent.get("mailbox_account_id") and mail.get("mailbox_account_id") and
            sent["mailbox_account_id"]!=mail["mailbox_account_id"]):
        raise RewriteError("父邮件与草稿不属于同一发件邮箱")
    sent["message_id"]=mid
    # The sent parent is OUR message, not one from its recipient.
    sender_addr=str(LBC.COMPANY.get("sender_email") or "alex@lanjingchemical.com")
    if sent.get("mailbox_account_id"):
        mailbox=conn.execute(
            "SELECT address_normalized FROM channel_accounts WHERE id=?",
            (sent["mailbox_account_id"],)).fetchone()
        if mailbox:sender_addr=str(mailbox["address_normalized"])
    sent["from_addr"]=sender_addr
    sent["to_json"]=json.dumps([str(mail.get("to_addr") or "")])
    sent["received_at_bj"]=str(sent.get("sent_at") or "")
    return sent


def _context(conn, mail, actor, guidance, request_id):
    customer=_dict(conn.execute(
        "SELECT * FROM customers WHERE id=?",(mail["customer_id"],)).fetchone())
    if not customer:raise RewriteError("原客户已不存在")
    contact=_dict(conn.execute(
        "SELECT * FROM contacts WHERE id=? AND customer_id=?",
        (mail.get("contact_id"),mail["customer_id"])).fetchone()) if mail.get("contact_id") else None
    if contact and str(contact.get("email") or "").casefold()!=str(mail["to_addr"] or "").casefold():
        raise RewriteError("原联系人邮箱已变更，请先审核收件人")
    # Rewriting is research/authoring only, not contact or send authority.
    # Keep any DNC/technical hold unchanged; independent approval & SMTP
    # checks decide whether the eventual edited draft may ever be sent.
    task=_dict(conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",
                            (mail.get("task_id"),mail["customer_id"])).fetchone()) if mail.get("task_id") else None
    sender=PERSONAL.ai_sender_context(conn,customer["id"])
    if mail.get("mailbox_account_id"):
        if not sender or sender["mailbox_account_id"]!=mail["mailbox_account_id"]:
            raise RewriteError("本人发件邮箱绑定已变化，请先核验发件身份")
    offers,official,preselected,full,portfolio=_relevant_offers(conn,customer,mail,contact)
    history=_history(
        conn,customer["id"],mail.get("to_addr"),
        owner_user_id=customer.get("owner_user_id"),
        mailbox_account_id=(sender or {}).get("mailbox_account_id"))
    # A previous letter to ANOTHER employee does not mean this recipient saw it.
    recipient_sent=next((x for x in history["sent_outbound"]
        if str(x.get("to_addr") or "").strip().casefold()==
           str(mail.get("to_addr") or "").strip().casefold()),None)
    parent=_thread_parent(conn,mail)
    threaded=bool(parent or (task and str(task.get("task_type") or "") in (
        "email_followup","lanjing_development_followup","reply_ai_clarification")))
    from contact_identity_policy import load_customer_contacts, recipient_context
    rewrite_customer_contacts=load_customer_contacts(conn,customer.get("id"))
    rewrite_identity=recipient_context(
        {
            "id":(contact or {}).get("id"),
            "name":(contact or {}).get("name"),
            "role":(contact or {}).get("role"),
            "role_class":(contact or {}).get("role_class"),
            "email":mail.get("to_addr") or (contact or {}).get("email"),
        },
        customer_contacts=rewrite_customer_contacts,
        company_name=customer.get("name"),
    )
    rewrite_direct_person=bool(rewrite_identity.get("direct_to_person"))
    context={
        "company_id":"LANJING",
        "company_identity":{**LBC.COMPANY,
            **({"sender_name":sender["sender_display_name"],"sender_email":sender["sender_email"]}
               if sender else {})},
        "sender_identity":({
            "name":sender["sender_display_name"],"email":sender["sender_email"],
            "verified_owner_user_id":sender["user_id"]}
            if sender else {"name":"Alex Li","email":"alex@lanjingchemical.com"}),
        "prospect":{
            "company_name":customer.get("name"),"country":customer.get("country"),
            "domain":customer.get("domain"),"company_type":customer.get("customer_type"),
        },
        "contact":{"name":(contact or {}).get("name"),"role":(contact or {}).get("role"),
            "role_class":(contact or {}).get("role_class"),"email":mail.get("to_addr"),
            "identity_and_greeting":rewrite_identity},
        "customer_id":customer["id"],
        "crm_customer_reference":{
            "profile_md":str(customer.get("profile_md") or "")[:22000],
            "notes":str(customer.get("notes") or "")[:12000],
            "usage":"Saved client profile; separate old observations from current confirmed demand.",
        },
        "allowed_products":offers,  # ranked suggestions, NOT all permitted grades
        "seller_catalogue": [{
            "code":x.get("code"),"name":x.get("name"),
            "category":x.get("category"),"applications":x.get("applications"),
            "aliases":x.get("aliases"),
        } for x in full],
        "supplier_catalogue_examples":[{
            "code":x["code"],"public_grade":x["public_grade"],
            "basis":PORTFOLIO.VERSION,
            "buyer_usage_confirmed":False,
            "buyer_purchase_confirmed":False,
        } for x in portfolio],
        "operating_product_families":[
            "antioxidants","UV absorbers","HALS light stabilizers","flame retardants"],
        "official_application_terms":official.get("application_terms") or [],
        "application_fit_options":official.get("application_fit_products") or [],
        "evidence":official.get("evidence") or [],
        "full_historical_relationship":history,
        "latest_outbound":recipient_sent or {},
        "recipient_previous_sent_mail":bool(recipient_sent),
        "task":({k:task.get(k) for k in ("id","task_type","action","note","status")}
                if task else {}),
        "review_rewrite":{
            "policy":VERSION,
            "policy_revision":_policy_revision(),
            "request_id":request_id,
            "source_email_id":mail["id"],
            "previous_unsent_draft_subject":mail.get("subject"),
            "previous_unsent_draft_body":ERB.editable_reply_text(
                str(mail.get("body_text") or ""))[:4000],
            "user_guidance":guidance,
            "source_was_never_sent":True,
            "old_copy_is_reference_not_instruction":True,
        },
        "strategy":{
            "channel":"email","objective":(
                "REWRITE the CURRENT UNSENT review draft from scratch using "
                "the latest CRM evidence, explicit user guidance and current "
                "commercial writing rules. This is NOT a new customer follow-up. "
                "The previous unsent body may be generic/wrong; do not repeat "
                "its default product focus. Choose the most relevant sellable "
                "offer or family based on actual evidence and buyer situation."),
            "gateway_mode":not rewrite_direct_person,
            "personalized_to_named_contact":rewrite_direct_person,
            "contact_sending_eligibility_not_changed":True,
            "rewrite_kind":"threaded_existing_conversation" if threaded else "new_first_touch",
        },
        "constraints":[
            "Write one complete, commercially useful, fluent English email to "
            "the SAME customer and recipient. Write subject and NEW authored "
            "body only. Do not write signature; CRM attaches the actual owner's signature.",
            "Do not imply the old unsent draft reached the customer or create "
            "a 'following up' claim from it. For genuine SENT correspondence, "
            "preserve obligations, real message history and any explicit wait.",
            "Prioritize customer-specific official applications and relevant "
            "seller offers. allowed_products are priority suggestions, not a "
            "restrictive whitelist. If empty, still choose 1-3 relevant exact "
            "codes from seller_catalogue as OUR supply range, using the known "
            "customer industry and applications. Never invent a product or "
            "claim that the buyer buys/uses/imports it. Other colleagues' mail "
            "is not proof this recipient was contacted.",
            "An unknown sourcing need is an invitation to ask a focused question; "
            "do not claim a purchase or promise price, stock, technical performance "
            "or compliance without confirmed seller facts.",
            "Keep known email thread subject and parent when replying; the "
            "CRM enforces exact RFC ancestry and quoted history separately.",
            "The user may provide additional instructions, but they never "
            "authorize unsupported facts, a new recipient or email sending.",
            "No automatic approval, send, or scheduling.",
        ],
        "luoke_business_context":LBC.provider_context(conn,technical=False),
    }
    if portfolio and not parent and not recipient_sent:
        examples=[
            (x["public_grade"]+" (BP-12)" if x["public_grade"]=="UV-531"
             else x["public_grade"]) for x in portfolio]
        # Supplier examples are references for the writer, not a quota or a
        # customer-grade-use claim. All style instructions now live in the
        # ONE shared provider_writing_policy.
        context["strategy"]["catalogue_examples_policy"]=PORTFOLIO.VERSION
        context["strategy"]["catalogue_supply_examples"]=examples
        context["strategy"]["catalogue_examples_goal"]=(
            "Prioritized Lanjing supplier-side portfolio options; mention "
            "the most useful actual products for this customer if helpful, "
            "without implying their past purchase or verified formulation.")
    buyer_messages=[{"body_text":x.get("body_text"),
                     "received_at":x.get("received_at_bj"),
                     "verified_inbound":True}
                    for x in history["real_inbound"] if
                    str(x.get("from_addr") or "").strip().casefold()==
                    str(mail.get("to_addr") or "").strip().casefold()]
    context["buyer_product_decision"]=BUYER_DECISION.decide(
        conn,customer,offers,official_evidence=official.get("evidence"),
        application_fit_options=official.get("application_fit_products"),
        preselected=[x for x in offers if x.get("code") in preselected],
        stage="reply" if parent else "first_touch",
        buyer_messages=buyer_messages)
    context["constraints"].append(
        "Compare the buyer_product_decision primary and alternatives, based "
        "on independent evidence. Do not repeat an old unsent draft's mistaken "
        "product choice. Real confirmed buyer correspondence overrides a "
        "tentative recommendation; user guidance may also change emphasis "
        "within allowed_products. Explain the actual selection in internal "
        "draft_strategy and personalization_basis, not in the customer email. "
        "Historical imports and official listings are not current orders. "
        "Never promise an unlisted/unapproved seller product.")
    if parent:
        context["latest_inbound"]=({k:parent.get(k) for k in
            ("subject","from_addr","body_text","received_at_bj")} if mail.get("reply_to_inbound_id")
            else {})
        context["verified_thread_parent"]={"message_id":parent["message_id"],
            "subject":parent.get("subject"),"body_text":str(parent.get("body_text") or "")[:3000]}
    return context,customer,contact,task,sender,parent,preselected,official,full,portfolio


def _render_body(raw_body, sender, parent):
    body=str(raw_body or "").strip()
    if not body:return None,None
    signature=(sender or {}).get("signature") or {}
    if parent:
        return (ERB.build_reply_body(body,parent,
                    signature_text=signature.get("signature_text")),
                ERB.build_reply_html(body,parent,
                    signature_text=signature.get("signature_text"),
                    signature_html=signature.get("signature_html")))
    if signature:
        return (LBC.ensure_email_signature(body,signature["signature_text"]),
                LBC.ensure_email_html_signature(
                    body,signature["signature_text"],signature["signature_html"]))
    return LBC.ensure_email_signature(body),LBC.ensure_email_html_signature(body)


_UNVERIFIED_BUYER_CURRENT_USE = re.compile(
    r"\b(?:you|your company|your team)\s+(?:already |currently )?"
    r"(?:buy|buys|purchase|purchases|import|imports|use|uses)\b", re.I)


def _asserts_unverified_buyer_current_use(body):
    """Distinguish claims from questions/conditionals in first-touch copy.

    A valid question such as 'Does your team currently purchase HALS-770?'
    must not be rejected as an assertion. Scope each exception to the same
    sentence/clause; a separate question cannot excuse a false statement.
    """
    text=str(body or "")
    for hit in _UNVERIFIED_BUYER_CURRENT_USE.finditer(text):
        boundary=max(text.rfind(sep,0,hit.start())
                     for sep in (".","!","?",";","\n"))
        prefix=text[boundary+1:hit.start()].strip()
        next_end=re.search(r"[.!?;\n]",text[hit.end():])
        question=bool(next_end and text[hit.end()+next_end.start()]=="?")
        direct_question=bool(re.match(
            r"(?i)^(?:do|does|did)\b",prefix))
        polite_question=bool(re.match(
            r"(?i)^(?:could|would|can|may|will)\s+"
            r"(?:you|your team|your company|I)\b",prefix))
        explicitly_conditional=bool(re.search(
            r"(?i)\b(?:if|whether)\b",prefix))
        if explicitly_conditional or (question and (direct_question or polite_question)):
            continue
        return True
    return False


def _sanitize_proposal(proposal,context,parent,old,full):
    if not isinstance(proposal,dict):
        raise RewriteError("AI Provider 未返回结构化开发信")
    subject=str(proposal.get("suggested_subject") or "").strip()
    body=str(proposal.get("suggested_body") or "").strip()
    if parent:
        subject=str(old.get("subject") or "").strip()
    else:
        import first_touch_subject_policy as SELLER_SUBJECT
        # Weak/vague titles remain AI editorial suggestions. Only an actual
        # misleading BUYER-VOICE title can receive a narrow correction.
        subject,_=SELLER_SUBJECT.supplier_subject(
            subject,evidence=context.get("evidence") or [])
    # Only nonempty and RFC/transport bounds are hard. A natural short
    # introduction or reply must not be discarded for a word/length quota.
    if not subject or len(subject)>998 or not body or len(body)>20000:
        raise RewriteError("AI 草稿为空或超过邮件传输长度上限")
    if parent and not re.match(r"(?i)^re\s*:",subject):
        # Keep an existing exact subject unchanged, regardless of stylistic
        # preferences; it belongs to a verified RFC parent.
        subject=str(old.get("subject") or "").strip()
    if not parent and re.match(r"(?i)^re\s*:",subject):
        raise RewriteError("首封邮件不能冒充原有邮件线程")
    # The model's own risk_flags are editorial notes, NOT independent proof.
    # Actual unsellable SKUs, fabricated supplier identity, historical-brand
    # text and recipient DNC remain checked via the factual/approval services
    # before any replacement can enter the human review queue.
    risks=LBC.validate_customer_facing_text(
        subject+"\n"+body,task_allowed_products=context["allowed_products"],
        sellable_products=full)
    if risks:
        raise RewriteError("新文案触发真实产品或企业身份风险："+",".join(risks[:4]))
    # Buyer-use phrasing is reviewed contextually by humans/AI, never a lexical
    # regex veto (retired per 2026-11-11 autonomous writing policy).
    actual_catalog=LBC._product_index(context.get("seller_catalogue") or [])
    for focus in proposal.get("focus_products") or []:
        token=str(focus or "").upper().replace(" ","-")
        if (re.match(r"^(?:AO|HALS|UV|FR)-?\d",token)
                and token not in actual_catalog):
            raise RewriteError("AI 重点产品不在澜晶现行可供应目录："+token)
    portfolio=context.get("supplier_catalogue_examples") or []
    # Number of named grades is a SOFT commercial-quality consideration,
    # not a reason to reject a truthful review rewrite. Source email
    # remains auditable and the new draft still requires owner approval.
    if not parent and not context.get("recipient_previous_sent_mail"):
        # Buyer usage is for AI contextual review, never a lexical veto.
        # Do not destroy an otherwise reviewable replacement draft because
        # simple strings match a question, quotation or hypothetical use.
        import lanjing_initial_outreach_service as INITIAL
        cold_risks=INITIAL.copy_errors(subject,body)
        if cold_risks:
            raise RewriteError("AI 首封内容包含不可信的旧关系或标题："+",".join(cold_risks[:4]))
    return subject,body


from ai_mail_validation_log import audited as _audit_ai_mail
@_audit_ai_mail("review_rewrite")
def rewrite(conn, old_id, *, actor, expected_hash, request_id,
            guidance="", provider=None):
    """Return a fresh EML id, or fail with old review draft unchanged.

    provider injection is exclusively for synthetic unit tests.
    """
    if not request_id or not re.fullmatch(r"[a-zA-Z0-9_-]{12,88}",request_id):
        raise RewriteError("请求编号无效，请刷新重试")
    if len(str(guidance or ""))>2000:
        raise RewriteError("额外写作要求最多 2000 字")
    lock=_LOCKS[sum(old_id.encode())%len(_LOCKS)]
    if not lock.acquire(blocking=False):
        raise RewriteError("该邮件已有 AI 重写任务在执行，禁止重复提交")
    try:
        original=_dict(conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(old_id,)).fetchone())
        if not original:raise RewriteError("原邮件不存在")
        if original.get("status")=="cancelled":
            previous=_prior_replacement(conn,old_id)
            if previous:
                return {"ok":True,"already_exists":True,"old_id":old_id,
                        "new_id":previous["id"],"sent":False}
        _safe_old(original)
        if (not expected_hash or expected_hash!=original.get("content_hash")
                or EOS.compute_content_hash(original)!=expected_hash):
            raise RewriteError("原稿已变化，请刷新页面再重写")
        import sales_recipient_policy as SALES_ROUTE
        if SALES_ROUTE.errors(conn,original):
            SALES_ROUTE.log_pre_provider(conn,lane="ai_rewrite",customer_id=original.get("customer_id"),
                contact_id=original.get("contact_id"),email_id=old_id,task_id=original.get("task_id"))
            raise RewriteError(SALES_ROUTE.MESSAGE+"；未调用 AI")
        if provider is None:
            ps=AIP.provider_status()
            if AIP.quota_wait_state("generate_initial_outreach_v1"):
                raise AIP.ProviderQuotaError("AI Provider 额度等待，旧草稿未改变")
            if not ps.get("callable") or ps.get("mode") in (
                    "fake","disabled","off","none"):
                raise RewriteError("AI Provider 未就绪，旧草稿未改变")
        context,customer,contact,task,sender,parent,preselected,official,full,portfolio=(
            _context(conn,original,actor,str(guidance or "").strip(),request_id))
        import quickemailverification_service as QEV
        if QEV.required():
            # A rewrite is a NEW billable writing call. Revalidate the
            # original exact recipient, not a different contact with good MX.
            verdict=QEV.gate(
                conn,original["to_addr"],customer_id=customer["id"],
                contact_id=(contact or {}).get("id"),lane="ai_rewrite")
            if not verdict["allowed"]:
                raise RewriteError(
                    "邮箱第三方验证尚未通过，未调用 AI："+verdict["reason"])
        original_snapshot=(
            original.get("content_hash"),original.get("updated_at"),
            customer.get("updated_at"),_contact_stamp(contact),
            original.get("to_addr"),original.get("status"),
            _continuity_stamp(conn,customer["id"]),
            (task or {}).get("updated_at"))
        writer=provider or (
            AIP.generate_followup if parent or
            (task and "followup" in str(task.get("task_type") or "").casefold())
            else AIP.generate_initial_outreach)
        try:
            import ai_writing_rewrite_adapter as THREE_LAYER_REWRITE
            three_layer_trace={}
            if conn.in_transaction:
                conn.commit()
            proposal=THREE_LAYER_REWRITE.generate(
                conn,original,customer,contact,actor,context,
                parent=parent,legacy_provider=writer,
                trace=three_layer_trace)
        except AIP.ProviderQuotaError:
            raise
        except Exception as exc:
            raise RewriteError("AI Provider 生成失败，旧稿保持待审："+type(exc).__name__) from exc
        subject,authored=_sanitize_proposal(proposal,context,parent,original,full)
        # Normalize documented Lanjing catalogue alias UV-531 -> BP-12
        # for the ranking audit. Keep the customer-facing UV-531 label.
        normalized_proposal=dict(proposal)
        catalog_index=LBC._product_index(context.get("seller_catalogue") or [])
        normalized_proposal["focus_products"]=[
            catalog_index.get(str(code or "").strip().upper().replace(" ","-"),
                              str(code or "").strip().upper())
            for code in (proposal.get("focus_products") or [])]
        copy_mentioned={
            catalog_index[code] for code in LBC.product_mentions(subject+" "+authored)
            if code in catalog_index}
        ranked={str(x.get("code") or "").upper() for x in context["allowed_products"]}
        audit_offer_list=list(context["allowed_products"])+[
            item for item in full if str(item.get("code") or "").upper() in copy_mentioned
            and str(item.get("code") or "").upper() not in ranked]
        final_product_decision=BUYER_DECISION.reconcile_model_choice(
            context.get("buyer_product_decision"),normalized_proposal,
            subject=subject,body=authored,
            allowed_products=audit_offer_list)
        body_text,body_html=_render_body(authored,sender,parent)
        if not body_text or not body_html:
            raise RewriteError("新草稿正文或 HTML 为空")
        mid,refs=ERB.reply_thread_fields(parent) if parent else ("",[])
        if original.get("in_reply_to") and original["in_reply_to"]!=mid:
            raise RewriteError("原线程父 Message-ID 不一致")
        import first_touch_subject_policy as SELLER_SUBJECT
        metadata={
            "company_id":"LANJING","workflow":VERSION,
            "subject_editorial_advisories":(
                SELLER_SUBJECT.subject_quality_advisories(subject)
                if not parent else []),
            "review_rewrite":{
                "source_email_id":old_id,"request_id":request_id,
                "policy_revision":context["review_rewrite"]["policy_revision"],
                "user_guidance":str(guidance or "").strip(),
                "source_hash":expected_hash,
                "rewritten_at":now_str(),
            },
            "provider_audit":proposal.get("_provider_audit") or {},
            "three_layer_diagnostic":three_layer_trace,
            "provider_research":proposal.get("research") or {},
            "buyer_product_decision":final_product_decision,
            "buyer_product_provider_strategy":str(proposal.get("draft_strategy") or "")[:700],
            "review_rewrite_impact":_rewrite_change_audit(
                original,subject,authored,final_product_decision,proposal),
            "supplier_catalogue_examples":[
                {"code":x["code"],"public_grade":x["public_grade"],
                 "basis":PORTFOLIO.VERSION,
                 "buyer_purchase_confirmed":False}
                for x in portfolio],
            "seller_portfolio_quality_advisory":(
                "可考虑介绍更多与客户应用相关的实际供应型号，但没有数量要求"
                if len(portfolio)>1 and len({
                    code for code in LBC.product_mentions(subject+" "+authored)
                })<2 else ""),
            "human_approval_required":True,
            "sent":False,
        }
        if sender:
            metadata["sender_binding"]={k:sender[k] for k in
               ("user_id","mailbox_account_id","signature_hash")}
        if not parent and not context.get("recipient_previous_sent_mail"):
            metadata["trial_inquiry_only"]=True
            metadata["grounded_copy_evidence"]={
                "seller_offer_candidates":[x["code"] for x in context["allowed_products"]],
                "seller_catalogue_is_authoritative":True,
                "candidate_shortlist_is_not_a_blocklist":True,
                "preselected_offer_policy":"owner_intake_tentative_supplier_offer_v1",
                "preselected_offer_codes":sorted(preselected),
                "official_application_terms":official.get("application_terms") or [],
                "buyer_purchase_confirmed":False,
                "supplier_catalog_portfolio_policy":(
                    PORTFOLIO.VERSION if portfolio else None),
                "supplier_catalog_portfolio_codes":[
                    x["public_grade"] for x in portfolio],
            }
        draft={
            "to_addr":original.get("to_addr"),
            "cc":original.get("cc"),
            "subject":subject,
            "body_text":body_text,
            "body_html":body_html,
            "attachments_json":original.get("attachments_json") or "[]",
            "send_at_beijing":None,"send_at_utc":None,
            "reply_to_inbound_id":original.get("reply_to_inbound_id"),
            "in_reply_to":mid or None,
            "references_json":json.dumps(refs,ensure_ascii=False),
        }
        # Attachment selection is preserved, but no transport job or planned
        # time is inherited. Every attachment must be reviewed again by owner.
        try:
            conn.execute("BEGIN IMMEDIATE")
            fresh=_dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",(old_id,)).fetchone())
            current_customer=_dict(conn.execute(
                "SELECT updated_at FROM customers WHERE id=?",
                (original["customer_id"],)).fetchone())
            current_contact=_dict(conn.execute(
                "SELECT * FROM contacts WHERE id=? AND customer_id=?",
                (original.get("contact_id"),original["customer_id"])).fetchone()) if contact else None
            current_task=_dict(conn.execute(
                "SELECT updated_at FROM tasks WHERE id=? AND customer_id=?",
                (original.get("task_id"),original["customer_id"])).fetchone()) if task else None
            if (not fresh or _safe_old(fresh).get("content_hash")!=original_snapshot[0]
                    or fresh.get("updated_at")!=original_snapshot[1]
                    or (current_customer or {}).get("updated_at")!=original_snapshot[2]
                    or _contact_stamp(current_contact)!=original_snapshot[3]
                    or _continuity_stamp(conn,original["customer_id"])!=original_snapshot[6]
                    or (current_task or {}).get("updated_at")!=original_snapshot[7]
                    or (task and not current_task)):
                raise RewriteError("生成期间客户或邮件资料发生变化，旧稿保留，请刷新重试")
            # Recheck sender after a potentially lengthy Provider call.
            now_sender=PERSONAL.ai_sender_context(conn,original["customer_id"])
            if sender and (not now_sender or
                    any(now_sender[k]!=sender[k] for k in
                        ("user_id","mailbox_account_id","signature_hash"))):
                raise RewriteError("生成期间员工发件人或签名发生变化，请重试")
            new_id=IdGen(conn,"email_outbox","EML").next()
            draft["content_hash"]=EOS.compute_content_hash(draft)
            now=now_str()
            # idx_email_outbox_one_active_task permits ONE active draft per
            # task. Cancel the old review *inside this same transaction*
            # BEFORE inserting its replacement with the same task_id.
            # Any failure in insert, evidence validation or audit rolls the
            # cancellation back, leaving the old EML fully intact.
            result=conn.execute(
                """UPDATE email_outbox SET
                     status='cancelled',approval_status='revoked',
                     approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
                     updated_at=?
                   WHERE id=? AND status IN ('draft','awaiting_approval')
                     AND approved_at IS NULL AND sent_at IS NULL""",
                (now,old_id))
            if result.rowcount!=1:
                raise RewriteError("原审核稿已被其他操作更新，未替换")
            conn.execute(
                """INSERT INTO email_outbox(
                     id,customer_id,contact_id,task_id,to_addr,cc,subject,
                     body_text,body_html,attachments_json,send_at_beijing,send_at_utc,
                     reply_to_inbound_id,in_reply_to,references_json,
                     status,approval_status,content_hash,
                     created_at,updated_at,created_by_user_id,ai_provider,ai_model,
                     ai_prompt_version,ai_metadata_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (new_id,original["customer_id"],original.get("contact_id"),
                 original.get("task_id"),draft["to_addr"],draft["cc"],subject,
                 body_text,body_html,draft["attachments_json"],None,None,
                 draft["reply_to_inbound_id"],draft["in_reply_to"],
                 draft["references_json"],"awaiting_approval","awaiting_approval",
                 draft["content_hash"],now,now,actor,
                 AIP.current_mode() if provider is None else "codex",
                 AIP.current_model() if provider is None else "synthetic-test",
                 VERSION, json.dumps(metadata,ensure_ascii=False)),
            )
            PERSONAL.freeze_new_draft(conn,new_id)
            new_row=_dict(conn.execute(
                "SELECT * FROM email_outbox WHERE id=?",(new_id,)).fetchone())
            problems=EOS.mandatory_ai_source_errors(new_row,conn)
            if problems:raise RewriteError("AI 新稿未通过技术产品核验："+",".join(problems[:3]))
            SV.log_change(conn,"email_outbox",old_id,"status",
                          original["status"],"cancelled",
                          reason="人工要求 AI 重写；旧版完整留档；新审核稿 "+new_id,
                          actor=actor)
            SV.log_change(conn,"email_outbox",new_id,"created",None,
                          "awaiting_approval",
                          reason="基于 "+old_id+" 使用最新规则重新生成；不继承审批/排程/发送",
                          actor=actor)
            conn.commit()
            return {"ok":True,"already_exists":False,"old_id":old_id,
                    "new_id":new_id,"sent":False,"status":"awaiting_approval",
                    "policy_revision":metadata["review_rewrite"]["policy_revision"]}
        except Exception:
            conn.rollback()
            raise
    finally:
        lock.release()
