"""AI-personalized first-contact outreach for Prospect -> CRM Agent workflow.

The deterministic Agent decides *whether* outreach is allowed and which channel/contact
is eligible. This module only drafts customer-facing copy from verified structured
context and fails closed on unsupported claims or risky output.
"""
from __future__ import annotations

import hashlib
import json
import re
import os
from typing import Any

import email_ai_provider as AIP
import luoke_business_context as LBC
import lanjing_first_touch_policy as LFTP
import db as DATABASE


MIN_CONFIDENCE = 0.60


def _loads(value: Any, default):
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value or "")
    except Exception:
        return default


def _hash(context: dict[str, Any]) -> str:
    payload = json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _prospect_contact_context(conn, candidate_id: str, formal_contact: dict) -> dict:
    email = str(formal_contact.get("email") or "").strip().lower()
    wa = re.sub(r"\D+", "", str(formal_contact.get("whatsapp") or ""))
    phone = re.sub(r"\D+", "", str(formal_contact.get("phone") or ""))
    name = str(formal_contact.get("name") or "").strip().lower()
    rows = [
        dict(r) for r in conn.execute(
            """SELECT * FROM prospect_contacts
               WHERE candidate_id=? AND verification_status='accepted'
               ORDER BY is_primary DESC,is_gateway DESC,confidence DESC,id""",
            (candidate_id,),
        )
    ]
    picked = None
    for row in rows:
        r_email = str(row.get("email") or "").strip().lower()
        r_wa = re.sub(r"\D+", "", str(row.get("whatsapp") or ""))
        r_phone = re.sub(r"\D+", "", str(row.get("phone") or ""))
        r_name = str(row.get("name") or "").strip().lower()
        if (
            (email and r_email == email)
            or (wa and r_wa == wa)
            or (phone and r_phone == phone)
            or (name and r_name == name)
        ):
            picked = row
            break
    picked = picked or {}
    return {
        "name": formal_contact.get("name"),
        "title": formal_contact.get("title") or picked.get("job_title"),
        "department": formal_contact.get("department") or picked.get("department"),
        "email": formal_contact.get("email"),
        "phone": formal_contact.get("phone"),
        "whatsapp": formal_contact.get("whatsapp"),
        "role_type": picked.get("role_type") or "unknown",
        "is_gateway": bool(picked.get("is_gateway")),
        "gateway_reason": picked.get("gateway_reason"),
        "source_type": picked.get("source_type"),
        "source_url": picked.get("source_url"),
        "confidence": float(picked.get("confidence") or 0),
        "wa_lookup_status": picked.get("wa_lookup_status"),
    }


def _match_context(conn, candidate_id: str) -> tuple[list[dict], list[dict], set[str]]:
    matches = [
        dict(r) for r in conn.execute(
            """SELECT m.product_code,m.match_type,m.match_score,m.reason,m.evidence_count,
                      dp.category discovery_category,dp.is_active,
                      p.name catalog_name,p.category catalog_category,p.applications,p.source catalog_source
               FROM prospect_product_matches m
               JOIN discovery_products dp
                 ON lower(dp.product_code)=lower(m.product_code) AND dp.is_active=1
               LEFT JOIN products p ON lower(p.code)=lower(m.product_code)
               WHERE m.candidate_id=? AND m.match_type<>'negative'
               ORDER BY m.match_score DESC,m.evidence_count DESC,m.product_code
               LIMIT 6""",
            (candidate_id,),
        )
    ]
    allowed: list[dict] = []
    codes: set[str] = set()
    for m in matches:
        code = str(m.get("product_code") or "").strip()
        if not code:
            continue
        codes.add(code.upper())
        allowed.append({
            "code": code,
            "name": m.get("catalog_name") or code,
            "category": m.get("catalog_category") or m.get("discovery_category"),
            "applications": m.get("applications"),
            "source": m.get("catalog_source") or "active Prospect Discovery product scope",
        })

    evid_rows = [
        dict(r) for r in conn.execute(
            """SELECT id,product_code,evidence_type,source_url,source_title,raw_text,
                      confidence,provenance
               FROM prospect_evidence
               WHERE candidate_id=?
               ORDER BY confidence DESC,
                        CASE evidence_type WHEN 'manual_public_source' THEN 0
                                           WHEN 'website_page' THEN 1
                                           WHEN 'website_product_match' THEN 2
                                           ELSE 3 END,
                        id DESC""",
            (candidate_id,),
        )
    ]

    by_code: dict[str, list[dict]] = {}
    for e in evid_rows:
        code = str(e.get("product_code") or "").upper()
        if code:
            by_code.setdefault(code, []).append(e)

    match_context: list[dict] = []
    for m in matches:
        code = str(m.get("product_code") or "").strip()
        evidence = by_code.get(code.upper(), [])
        match_context.append({
            "code": code,
            "category": m.get("catalog_category") or m.get("discovery_category"),
            "match_type": m.get("match_type"),
            "match_score": int(m.get("match_score") or 0),
            "reason": m.get("reason"),
            "evidence_count": int(m.get("evidence_count") or 0),
            "customer_exact_grade_evidence": False,
            "claim_scope":"stored_product_match_not_purchase",
        })

    evidence_context = [{
        "id": e.get("id"),
        "product_code": e.get("product_code"),
        "evidence_type": e.get("evidence_type"),
        "source_title": e.get("source_title"),
        "source_url": e.get("source_url"),
        "text": str(e.get("raw_text") or ""),
        "confidence": float(e.get("confidence") or 0),
        "provenance": e.get("provenance"),
    } for e in evid_rows]
    return match_context, evidence_context, codes


def build_context(
    conn,
    candidate_id: str,
    customer: dict,
    contact: dict,
    channel: str,
    gateway_mode: bool,
) -> tuple[dict[str, Any], str]:
    p_row = conn.execute(
        """SELECT p.*,s.trade_score,s.product_score,s.industry_score,s.contact_score,
                  s.china_source_score,s.freshness_score,s.total_score v2_total_score,s.grade
           FROM prospect_candidates p
           LEFT JOIN prospect_scores s ON s.candidate_id=p.id
           WHERE p.id=?""",
        (candidate_id,),
    ).fetchone()
    if not p_row:
        raise ValueError(f"prospect {candidate_id} not found")
    p = dict(p_row)
    matches, evidence, _ = _match_context(conn, candidate_id)
    import prospect_product_readiness_v3 as PRODUCT
    decision=PRODUCT.offer_context(conn,p)
    for m in matches:
        m["official_grade_listing"]=any(str(x["product_code"]).upper()==str(m["code"]).upper() for x in decision["official_grade_evidence"])
    rank={x["code"]:i for i,x in enumerate(decision["ranking"])}
    allowed_products=sorted(decision["sellable_catalogue"],key=lambda x:rank[x["code"]])
    contact_ctx = _prospect_contact_context(conn, candidate_id, contact)
    from contact_identity_policy import load_customer_contacts, recipient_context
    crm_contacts = load_customer_contacts(conn, customer.get("id"))
    identity_ctx = recipient_context(
        {
            **contact_ctx,
            "id": contact.get("id"),
            "role": contact.get("role") or contact_ctx.get("title"),
            "role_class": contact.get("role_class"),
        },
        customer_contacts=crm_contacts,
        company_name=p.get("company_name") or customer.get("name"),
    )
    contact_ctx["identity_and_greeting"] = identity_ctx
    effective_gateway = bool(gateway_mode) and not bool(identity_ctx.get("direct_to_person"))
    target_name = str(identity_ctx.get("target_person_name") or "").strip()
    company_name = LBC.COMPANY["short_name"]
    legacy_knowledge = None
    if LBC.PUBLIC_BRAND == "lanjing":
        legacy_knowledge = LFTP.personalize_from_legacy(
            company_name=str(p.get("company_name") or ""),
            domain=str(p.get("domain") or ""),
            contact_email=str(contact.get("email") or ""),
        )
    context = {
        "company_id": "LANJING" if LBC.PUBLIC_BRAND == "lanjing" else "LUOKE",
        "company_identity": dict(LBC.COMPANY),
        "business_relation_state": (
            "not_contacted" if LBC.PUBLIC_BRAND == "lanjing" else "legacy_existing"
        ),
        "legacy_knowledge": legacy_knowledge,
        "crm_customer_reference": {
            "id": customer.get("id"),
            "profile_md": str(customer.get("profile_md") or ""),
            "notes": str(customer.get("notes") or ""),
            "usage": "Background reference; independently verify and choose the writing angle.",
        },
        "prospect": {
            "candidate_id": candidate_id,
            "company_name": p.get("company_name"),
            "country": p.get("country"),
            "website": p.get("website"),
            "domain": p.get("domain"),
            "company_type": p.get("company_type"),
            "description": str(p.get("description") or ""),
            "buyer_fit": p.get("buyer_fit"),
            "buyer_fit_reason": p.get("buyer_fit_reason"),
            "buyer_fit_signals": _loads(p.get("buyer_fit_signals_json"), []),
            "country_validation_status": p.get("country_validation_status"),
            "country_validation_reason": p.get("country_validation_reason"),
            "review_priority": int(p.get("review_priority") or 0),
            "v2_score": int(p.get("v2_total_score") or p.get("total_score") or 0),
            "grade": p.get("grade"),
        },
        "contact": contact_ctx,
        "strategy": {
            "authority": "advisory; choose the objective from verified context and research",
            "channel": channel,
            "gateway_mode": effective_gateway,
            "objective": (
                "Ask this official gateway to connect Alex with purchasing/sourcing/technical evaluation."
                if effective_gateway
                else (
                    f"Address {target_name} directly by name to start a relevant B2B sourcing conversation "
                    "(do not use '<Company> Team' or generic forwarding-request phrasing)."
                    if target_name
                    else "Start a relevant B2B sourcing conversation with the verified target contact."
                )
            ),
        },
        "product_matches": matches,
        "product_offer_decision_v3":{k:v for k,v in decision.items() if k!="sellable_catalogue"},
        "allowed_products": allowed_products,
        "evidence": evidence,
        "luoke_business_context": LBC.provider_context(conn, technical=bool(matches)),
        "constraints": [
            company_name + " sources and supplies polymer additives from China; do not claim it owns a factory or present it as a trading middleman.",
            "Never imply " + company_name + " owns a factory or directly manufactures the products.",
            "Public listings and application fit do not prove customer purchases or current use. Historical dated buyer/importer records are historical only; never turn a proposed offer into buyer purchase fact. AI may choose any relevant grade from the complete actual supply catalogue; ranking is advice, not a whitelist.",
            "Relevant grades may be offered as " + company_name + " supply options when supported by product/application fit.",
            *([
                "This is LANJING FIRST TOUCH, never a reply/followup based on Luoke.",
                "Consult legacy_knowledge for historical customer preferences and restrictions only.",
                "Always introduce Lanjing as a new supplier; never claim Lanjing previously emailed, quoted or supplied.",
                "Do not reuse the old Luoke company email, brand, or Message-ID.",
                "Legacy explicit do-not-contact, bounce and opt-out restrictions still apply.",
            ] if LBC.PUBLIC_BRAND == "lanjing" else []),
            "Do not invent price, MOQ, stock, lead time, certifications, test results, equivalence, or customer requirements.",
            "Choose a useful next step for this recipient; do not claim attachments or samples without authorization.",
            "A gateway label is a role hint; request referral when appropriate, never invent buying authority.",
            "Email signature is appended by CRM and must not appear in suggested_body.",
        ],
    }
    return context, _hash(context)


def _strip_signature(text: str) -> str:
    value = str(text or "").strip()
    for marker in ("\nBest regards", "\nKind regards", "\nRegards,", "\nSincerely,"):
        idx = value.lower().find(marker.lower())
        if idx >= 0:
            value = value[:idx].rstrip()
    return value


def _all_known_codes(conn,*,repository=None) -> list[str]:
    return sorted(
        {str(p.get("code") or "").strip() for p in LBC.allowed_products(conn,**({"repository":repository} if repository is not None else {})) if str(p.get("code") or "").strip()},
        key=len,
        reverse=True,
    )


def _mentioned_known_codes(text: str, known_codes: list[str]) -> set[str]:
    out = set()
    upper = str(text or "").upper()
    for code in known_codes:
        c = code.upper()
        # Product codes are token-like. Avoid matching short fragments inside words.
        pattern = rf"(?<![A-Z0-9]){re.escape(c)}(?![A-Z0-9])"
        if re.search(pattern, upper):
            out.add(c)
    return out


def _manufacturer_claim(text: str) -> bool:
    low = " ".join(str(text or "").lower().split())
    bad = (
        "we manufacture", "we are a manufacturer", "our factory", "our production plant",
        "we produce these", "luoke manufactures", "luoke produces",
        "lanjing manufactures", "lanjing produces", "manufactured by us",
    )
    return any(x in low for x in bad)


from ai_mail_validation_log import audited as _audit_ai_mail
@_audit_ai_mail("initial_outreach")
def generate(
    conn,
    candidate_id: str,
    customer: dict,
    contact: dict,
    channel: str,
    gateway_mode: bool,
    prospect_triage: dict | None = None,
    *,
    prepared_context: dict | None = None,
) -> dict[str, Any]:
    if (LBC.PUBLIC_BRAND == "lanjing"
            and os.path.realpath(DATABASE.DB_PATH) == DATABASE.PRODUCTION_DB_PATH):
        return {
            "ok": False, "failure_kind": "workspace_not_ready",
            "blocked": "澜晶尚未启用独立运营数据库；禁止从洛可生产库生成业务草稿",
        }
    if channel=="email":
        import email_generation_preflight as PRE
        admission=PRE.new_first_touch(conn,customer,contact)
        if not admission["allowed"]:
            return {"ok":False,"failure_kind":"pre_provider_admission",
                    "retryable":True,"provider_attempts":0,**admission}
    status = AIP.provider_status()
    if not status.get("configured"):
        return {
            "ok": False,
            "failure_kind": "provider_unavailable",
            "blocked": "AI Provider 未配置，不能安全生成个性化首轮开发文案",
            "provider": status,
        }
    if AIP.quota_wait_state("generate_initial_outreach_v1"):
        return {"ok":False,"failure_kind":"provider_quota_wait","blocked":"provider_quota_wait","provider_attempts":0,"retryable":True}
    if status.get("paused") or status.get("enabled") is False:
        return {"ok": False, "failure_kind": "provider_paused", "retryable": False,
                "blocked": "AI Provider 已由操作员暂停；请在原 AI 设置中恢复后再生成草稿", "provider": status}

    if prepared_context is None:
        context, context_hash = build_context(
            conn, candidate_id, customer, contact, channel, gateway_mode
        )
    else:
        # Selected historical customers have no promoted Prospect row. Their
        # evidence-grounded context is assembled by the Lanjing workflow, while
        # using this same Provider and deterministic output validation.
        context = prepared_context
        context_hash = _hash(context)
    employee = None
    if channel == "email" and LBC.PUBLIC_BRAND == "lanjing":
        import multi_sales_email_policy as SALES_POLICY
        import multi_sales_mailbox as SALES_MAIL
        try:
            employee = SALES_POLICY.ai_sender_context(conn, customer["id"])
        except SALES_MAIL.MailboxIdentityError as exc:
            return {"ok":False,"failure_kind":"personal_mailbox_not_ready",
                    "blocked":str(exc),"retryable":False,
                    "provider_attempts":0,"provider":status}
        if employee:
            # Do not mutate a caller-provided prepared_context in place.
            context = dict(context)
            identity = dict(context.get("company_identity") or LBC.COMPANY)
            identity.update(sender_name=employee["sender_display_name"],
                            sender_email=employee["sender_email"],
                            sender_tel="",sender_whatsapp="")
            context["company_identity"] = identity
            business = dict(context.get("luoke_business_context") or {})
            business["company"] = dict(identity)
            context["luoke_business_context"] = business
            strategy = dict(context.get("strategy") or {})
            identity_in_ctx = (context.get("contact") or {}).get("identity_and_greeting") or {}
            if strategy.get("gateway_mode") and not identity_in_ctx.get("direct_to_person"):
                strategy["objective"] = (
                    "Ask the official gateway to connect the sender with "
                    "the purchasing or technical evaluation team.")
            context["strategy"] = strategy
            sender_constraints = [
                "The actual sender is "+employee["sender_display_name"]+
                " ("+employee["sender_email"]+")." + (
                    " Never claim to be Alex Li." if employee.get("user_id") != "usr_alex" else ""
                ),
                "Do not append a signature: CRM adds this employee's own signature.",
            ]
            if employee.get("user_id") != "usr_alex":
                sender_constraints.insert(
                    1,
                    "Company customer history is shared, but Alex's personal "
                    "relationships, phone number, signature and sent-mail "
                    "threads do not belong to this sender.",
                )
            context["constraints"] = list(context.get("constraints") or []) + sender_constraints
            context_hash = _hash(context)
    if LBC.PUBLIC_BRAND == "lanjing":
        history = context.get("legacy_knowledge") or {}
        blockers = history.get("draft_blockers") or []
        if blockers:
            return {
                "ok": False,
                "failure_kind": "legacy_safety_block",
                "blocked": "澜晶首次开发已被洛可历史证据门禁阻断：" + ", ".join(blockers),
                "legacy_match": history.get("legacy_match"),
                "provider": status,
                "context_hash": context_hash,
            }
    if prospect_triage:
        context["prospect_triage"] = {
            "decision": prospect_triage.get("decision"),
            "confidence": prospect_triage.get("confidence"),
            "business_role": prospect_triage.get("business_role"),
            "reason": prospect_triage.get("reason"),
            "evidence_refs": prospect_triage.get("evidence_refs") or [],
            "constraint": "This triage may establish business-role relevance only; it is not evidence that the prospect buys or needs any exact product grade.",
        }
        context_hash = _hash(context)
    try:
        if conn is not None and conn.in_transaction:
            conn.commit()
        if channel=="email":
            import ai_writing_first_touch_adapter as THREE_LAYER
            result=THREE_LAYER.generate(
                conn,customer,contact,context,
                legacy_provider=AIP.generate_initial_outreach,
                trace=None)
        else:
            result=AIP.generate_initial_outreach(context)
    except AIP.ProviderQuotaError:
        return {"ok":False,"failure_kind":"provider_quota_wait","blocked":"provider_quota_wait","provider_attempts":0,"retryable":True}
    except Exception as exc:
        return {
            "ok": False,
            "failure_kind": "provider_error",
            "blocked": f"AI 个性化首轮开发生成失败：{exc}",
            "provider": status,
            "context_hash": context_hash,
            "provider_attempts": int(getattr(AIP, "INITIAL_OUTREACH_ATTEMPTS", 1)),
            "provider_errors": [str(exc)],
            "retryable": True,
        }

    return validate_generated(result,context,context_hash,status,employee,channel,gateway_mode,
        known_codes=lambda:_all_known_codes(conn))


def validate_generated(result,context,context_hash,status,employee,channel,gateway_mode,*,known_codes):
    """Original IOAI output policy, also used by an isolated prepared writer."""
    provider_advisories = [str(x).strip() for x in result.get("risk_flags") or [] if str(x).strip()]
    risk_flags: list[str] = []
    focus = [str(x).strip() for x in result.get("focus_products") or [] if str(x).strip()]
    sellable_snapshot=(
        ((context.get("luoke_business_context") or {}).get("product_policy") or {})
        .get("sellable_product_catalog") or [])
    allowed_codes=set(LBC._product_index(sellable_snapshot))
    allowed_norm={c.upper().replace(" ","-") for c in allowed_codes} | {c.upper().replace("-","").replace(" ","") for c in allowed_codes}
    sku_code_re=re.compile(r"^(?:AO|UV|HALS|FR)[- ]?\d+[A-Z0-9-]*$",re.I)
    invalid_focus = [
        x for x in focus
        if sku_code_re.match(x) and x.upper() not in allowed_codes
        and x.upper().replace(" ","-") not in allowed_norm
        and x.upper().replace("-","").replace(" ","") not in allowed_norm
    ]

    subject = str(result.get("suggested_subject") or "").strip()
    original_subject=subject
    if channel == "email" and LBC.PUBLIC_BRAND == "lanjing":
        import first_touch_subject_policy as SUBJECT
        subject,subject_rewritten=SUBJECT.supplier_subject(
            subject,evidence=context.get("evidence"))
    else:
        subject_rewritten=False
    body = _strip_signature(str(result.get("suggested_body") or ""))
    if channel == "email" and LBC.PUBLIC_BRAND == "lanjing":
        import first_touch_subject_policy as SUBJECT
        risk_flags.extend(SUBJECT.cold_supplier_body_errors(body))
    message = _strip_signature(str(result.get("suggested_message") or ""))
    customer_text = "\n".join([subject, body, message])
    policy_catalog = (
        ((context.get("luoke_business_context") or {}).get("product_policy") or {})
        .get("sellable_product_catalog") or []
    )
    risk_flags.extend(
        LBC.validate_customer_facing_text(
            customer_text,
            task_allowed_products=context.get("allowed_products") or [],
            sellable_products=policy_catalog,
            allow_verified_personal_transition=bool(
                (not employee or employee.get("user_id") == "usr_alex")
                and (context.get("personal_continuity") or {}).get("has_personal_relationship")
                and (context.get("legacy_knowledge") or {}).get("legacy_customer_id")
            ),
        )
    )
    if employee and employee.get("user_id") != "usr_alex" and "Alex Li" in customer_text:
        risk_flags.append("AI 文案使用了其他员工 Alex 的个人发信身份")

    known = known_codes()
    mentioned = _mentioned_known_codes(customer_text, known)
    unauthorized_mentions = sorted(x for x in mentioned if x not in allowed_codes)
    if invalid_focus:
        risk_flags.append("AI focus_products 含澜晶现行产品库中不存在的型号：" + ", ".join(invalid_focus))
    if unauthorized_mentions:
        risk_flags.append("AI 文案提到澜晶现行可供应目录中不存在的型号：" + ", ".join(unauthorized_mentions))
    if _manufacturer_claim(customer_text):
        risk_flags.append("AI 文案错误暗示销售公司是生产厂家")
    confidence = float(result.get("confidence") or 0)
    if confidence < MIN_CONFIDENCE:
        provider_advisories.append(f"AI 首轮开发自评置信度较低：{confidence:.2f}（供人工审阅参考）")
    if channel == "email" and (not subject or not body):
        risk_flags.append("AI 未生成完整 Email subject/body")
    if channel == "whatsapp" and not message:
        risk_flags.append("AI 未生成 WhatsApp message")

    metadata = {
        "subject_origin":("ai_provider_normalized_by_supplier_policy"
                          if subject_rewritten else "ai_provider_original"),
        "provider_subject_original":(original_subject if subject_rewritten else None),
        "summary": result.get("summary"),
        "draft_strategy": result.get("draft_strategy"),
        "personalization_basis": result.get("personalization_basis") or [],
        "focus_products": focus,
        "confidence": confidence,
        "risk_flags": risk_flags,
        "provider_risk_advisories": provider_advisories,
        "provider_payload": result,
        "strategy": context.get("strategy"),
        "product_matches": context.get("product_matches"),
        "provider_attempts": 1,
    }
    if risk_flags:
        return {
            "ok": False,
            "failure_kind": "safety_block",
            "blocked": "AI 首轮开发文案需要人工复核：" + "；".join(risk_flags),
            "provider": status,
            "context_hash": context_hash,
            "metadata": metadata,
        }

    return {
        "ok": True,
        "subject": subject,
        "body": body,
        "message": message,
        "sender_binding": (
            {"user_id":employee["user_id"],
             "mailbox_account_id":employee["mailbox_account_id"],
             "signature_hash":employee["signature_hash"]}
            if employee else None),
        "provider": status,
        "context_hash": context_hash,
        "metadata": metadata,
    }
