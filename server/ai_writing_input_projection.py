"""Small, portable V3 model-input projection; original facts stay immutable.

Only WRITER inputs are compacted. Canonical CommercialContextV1 and S3
material checks always retain original source records; an unverified
outside agent snippet never becomes an established buyer fact.

No SQLite, CRM, provider calls, side effects, network, send or approval.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

VERSION="ai-writing-input-v1"

# Trusted business history and identity may be critical to a sales reply.
# Retain these verbatim from the owning, already-authorized CRM adapter.
LEGACY_KEEP=frozenset((
    "company_id","company_identity","sender_identity","sender",
    "mailbox_account_id","prospect","strategy","contact",
    "human_review","review_rewrite","existing_email_thread",
    "verified_thread_parent","latest_inbound","latest_outbound",
    "confirmed_quotation_reference","opportunity_context",
    "task","followup_memory","recipient_previous_sent_mail","followup_copy_repair",
    "business_relation_state","personal_continuity",
    "current_request","current_inquiry","recent_history",
    "recipient_route","recipient_grade_role_verified",
    "quoted_products","price_authority","quote_context",
    "commercial_stage","customer_feedback","customer_reply",
    "send_actor","account_id",
    # Business-critical original buyer inquiry and verified RFC context.
    "inbound","thread_context","business_state",
    "previous_analysis","current_review_draft","draft_revision_mode",
    "recipient_changed","recipient_prior_confirmed_sends",
    "recipient_touch_number","focus_products",
    "customer_request","latest_buyer_reply","existing_thread",
    "quote_readiness","customer_requirement","requested_products",
    "requested_actions","buyer_message","attachments",
    "stage_context","sales_process","receiver",
))
KEY_FACTS=frozenset(("buyer_fact","buyer_interest"))
RESEARCH_KEYS=frozenset((
    "company_profile","owner_notes","imported_company_research",
    "internal_opportunity_need",
))
DUPLICATED_IN_BASE=frozenset((
    "company_profile","owner_notes","crm_company_identity",
    "crm_company_classification",
))
_EXCLUDED_LINES=(
    "payload_sha256", "contact_id:", "资料状态：", "crm worker",
    "待 crm 核验", "不能认定采购", "请先独立核验", "不构成采购",
    "尚待 crm 核验", "信息状态", "external agent", "token_id:",
)
_INTEREST_WORDS=(
    "business", "industry", "manufactur", "distribut", "masterbatch",
    "plastic", "polymer", "packag", "chemical", "coating", "paint",
    "product", "application", "interested", "purchas", "sourcing",
    "additive", "film", "uv-", "hals", "ao-", "flame retard",
    "业务", "行业", "主营", "生产", "工厂", "应用", "产品", "塑料", "薄膜",
    "助剂", "阻燃", "进口", "采购", "询盘", "需求", "关注", "兴趣", "涂料",
)


def json_bytes(value:Any)->int:
    return len(json.dumps(value,ensure_ascii=False,sort_keys=True,
                          separators=(",",":"),default=str).encode("utf-8"))


def _ordered_unique(values):
    return list(dict.fromkeys(values))


def _catalogue(items):
    """Every seller canonical grade survives. Only redundant metadata goes."""
    result=[]
    for item in items:
        code=str(item.get("code") or "").strip()
        if not code:continue
        entry={"code":code}
        for key in ("name","category","cas","chemical_name","chemical_family"):
            value=str(item.get(key) or "").strip()
            if value and (key!="name" or value!=code):entry[key]=value
        if item.get("technical_identity_source"):entry["technical_identity_source"]=item["technical_identity_source"]
        aliases=item.get("aliases") or []
        if isinstance(aliases,str):
            try:
                parsed=json.loads(aliases)
                aliases=parsed if isinstance(parsed,list) else re.split(
                    r"[,，;；|]+",aliases)
            except (ValueError,TypeError):
                aliases=re.split(r"[,，;；|]+",aliases)
        aliases=_ordered_unique(str(v).strip() for v in aliases if str(v).strip())
        if aliases:entry["aliases"]=aliases
        app=str(item.get("applications") or "").strip()
        if app:entry["applications"]=app
        else:
            keywords=item.get("application_keywords") or []
            # Actual explicit product-application data, NOT inferred buyer
            # use. Do not cap at two grades or arbitrary keyword categories.
            if keywords:entry["applications"]=list(_ordered_unique(
                str(v).strip() for v in keywords if str(v).strip()))
        result.append(entry)
    return result


def _normalized(line):
    return re.sub(r"\s+"," ",str(line or "")).casefold().strip(" -*#.;:，；。：")


def _research_excerpts(raw,seen,max_lines=5):
    """Select verbatim, evidence-shaped excerpts, not an LLM paraphrase.

    Long speculative research remains available from source_ref; this
    digest never upgrades its verification level or invents exact buyers.
    """
    source=str(raw or "").strip()
    if not source:return ""
    lines=[]
    for raw_line in source.splitlines():
        line=re.sub(r"\s+"," ",raw_line).strip(" *#\t")
        normalized=_normalized(line)
        if not line or len(normalized)<8:continue
        if line.startswith(("https://","http://")):continue
        if any(term in normalized for term in _EXCLUDED_LINES):continue
        if normalized in seen:continue
        score=sum(1 for word in _INTEREST_WORDS if word in normalized)
        if line.startswith(("###","##")):score+=1
        # Structured intake often contains a long JSON object or legal
        # process boilerplate. Do not mistake it for a buyer statement.
        if line.startswith(("{","[","\"")) or len(line)>500:score-=2
        lines.append((score,len(lines),line,normalized))
    ranked=sorted(lines,key=lambda x:(-x[0],x[1]))
    # Keep source-relative order so phrases remain connected, even when
    # the highest-value snippets were in the middle of the original note.
    chosen=sorted(ranked[:max_lines],key=lambda x:x[1])
    for _,_,_,key in chosen:seen.add(key)
    return "\n".join(x[2] for x in chosen)


def _evidence(source):
    """Buyer source text and owner-confirmed card: FULL; guesses: excerpts."""
    result={"buyer_verified_facts":[],"buyer_interest_signals":[],
            "buyer_hypotheses":[],"seller_verified_claims":[]}
    seen_text=set()
    duplicated={}
    for item in source:
        if not isinstance(item,dict):continue
        kind=item.get("statement_kind")
        if kind=="supplier_capability" and item.get("claim_key")=="seller_grade":
            # Seller catalogue itself is authoritative; 89 duplicate
            # seller_grade claims add no business context to a Writer.
            continue
        if kind not in ("buyer_fact","buyer_interest","hypothesis","supplier_capability"):
            continue
        claim_key=str(item.get("claim_key") or "")
        if claim_key in ("crm_company_identity","crm_company_classification"):
            continue  # Identical information already in customer profile.
        claim=str(item.get("claim_value") or "").strip()
        if kind=="hypothesis" and claim_key in RESEARCH_KEYS:
            claim=_research_excerpts(claim,seen_text)
        if not claim:continue
        compact={
            "claim_key":claim_key,"claim_value":claim,
            "statement_kind":kind,
            "source_type":str(item.get("source_type") or ""),
            "source_ref":str(item.get("source_ref") or ""),
            "verification_level":str(item.get("verification_level") or ""),
        }
        if item.get("observed_at"):compact["observed_at"]=item["observed_at"]
        if item.get("subject_entity_id"):
            compact["subject_entity_id"]=item["subject_entity_id"]
        if item.get("source_url"):compact["source_url"]=item["source_url"]
        dest=(
            "buyer_verified_facts" if kind=="buyer_fact" else
            "buyer_interest_signals" if kind=="buyer_interest" else
            "seller_verified_claims" if kind=="supplier_capability" else
            "buyer_hypotheses"
        )
        # Combine repeated hypotheses across repeated outside-agent
        # submissions, but NEVER merge different trust classes.
        if kind=="hypothesis":
            ident=(dest,claim_key,_normalized(claim))
            prior=duplicated.get(ident)
            if prior is not None:
                prior["additional_source_refs"]=_ordered_unique(
                    [*prior.get("additional_source_refs",[]),
                     compact["source_ref"]])
                continue
        result[dest].append(compact)
        if kind=="hypothesis":duplicated[ident]=compact
    return result


def _suggestions(items):
    concise=[]
    for item in items:
        if not isinstance(item,dict):continue
        row={k:item[k] for k in (
            "code","public_grade","category","basis","source","source_ref",
            "family","buyer_purchase_confirmed","technical_fit_confirmed"
        ) if item.get(k) is not None}
        if row.get("code"):concise.append(row)
    return concise


def compact_payload(payload):
    """Compact only the actual model view, NEVER the canonical audit input."""
    data=dict(payload)
    catalog=_catalogue(payload.get("seller_catalogue") or [])
    data["seller_catalogue"]=catalog
    # Legacy Provider's compatibility list carries ALL authentic grades,
    # but need not duplicate descriptions, category or application metadata.
    data["allowed_products"]=[{"code":item["code"]} for item in catalog]
    data["seller_offer_candidates"]=_suggestions(
        payload.get("seller_offer_candidates") or [])
    parts=_evidence([*payload.get("buyer_verified_facts",[]),
                     *payload.get("buyer_interest_signals",[]),
                     *payload.get("buyer_hypotheses",[]),
                     *payload.get("seller_verified_claims",[])])
    data.update(parts)
    data["model_input_schema"]=VERSION
    data["model_input_policy"]=(
        "All codes in seller_catalogue/allowed_products are seller supply "
        "options, not verified buyer use. Ranked seller_offer_candidates "
        "are nonexclusive suggestions. Buyer interests and hypotheses "
        "are not actual purchase orders or technical compatibility proof."
    )
    return data


def _business_policy(legacy):
    legacy_business=legacy.get("luoke_business_context") or {}
    original=(legacy_business.get("customer_copy_policy") or {}
              if isinstance(legacy_business,dict) else {})
    return {"customer_copy_policy":{
        "mandatory":bool(original.get("mandatory",True))}}


def _clean_strategy(value):
    if not isinstance(value,dict):return {}
    # Older letter-specific writing templates conflict with the single
    # owner-approved sales voice. Preserve decisions and task scope, not
    # redundant directions about paragraph/sentence form.
    return {k:v for k,v in value.items() if k in (
        "channel","gateway_mode","recipient_priority",
        "rewrite_kind","first_contact_mode","personalized_to_named_contact",
        "opportunity_id","objective_type","commercial_stage",
        "buyer_role","quoted_reference","send_mode"
    )}


def merge_legacy(model_payload,legacy,*,lane):
    """Minimal compatibility bridge for existing Provider, any CRM lane.

    Puts authenticated sender, original thread, quote and latest reply in
    the model request exactly once. No giant imported dossier, historical
    research, duplicate products or old multi-layer writing instructions.
    """
    out={k:legacy[k] for k in LEGACY_KEEP if k in legacy}
    if "strategy" in out:out["strategy"]=_clean_strategy(out["strategy"])
    # Preserve structured analysis enums while dropping duplicated
    # instructional prose. All safety rules are enforced downstream.
    constraints=legacy.get("constraints")
    if isinstance(constraints,dict):
        essentials={k:constraints[k] for k in (
            "allowed_intents","allowed_actions","required_fields",
            "required_products","requested_trade_terms","channel")
            if k in constraints}
        if essentials:out["stage_constraints"]=essentials
    out["luoke_business_context"]=_business_policy(legacy)
    out.update(model_payload)
    # Source-bound business operations are distinct from purchase facts and
    # official-site verification. Preserve the already validated compact
    # research context without upgrading imported hints or unknown publishers.
    independent=legacy.get("independent_business_evidence")
    if isinstance(independent,dict) and independent.get("ready") is True:
        out["independent_business_evidence"]={
            "ready":True,"categories":independent.get("categories",[]),
            "sources":independent.get("sources",[]),
            "website_verified":False,"purchase_proven":False,
            "contact_proven":False,
            "usage":"Only corroborated original business operations; no inference of buyer demand, grade use, website or recipient verification.",
        }
    # Canonical model customer identity must also be compatible with the
    # old first-touch Prospects adapter (for provider fake/real JSON tasks).
    if "prospect" not in out:
        c=model_payload.get("customer") or {}
        out["prospect"]={
            "company_name":c.get("name"),"country":c.get("country"),
            "domain":c.get("domain"),"company_type":c.get("customer_type")}
    if lane=="ai_rewrite":
        original=legacy.get("review_rewrite") or {}
        # Keep old UNSENT draft as a reference, never evidence of buyer use.
        out["review_rewrite"]={k:v for k,v in original.items()
            if k in ("policy","policy_revision","request_id",
                     "source_email_id","previous_unsent_draft_subject",
                     "previous_unsent_draft_body","user_guidance",
                     "source_was_never_sent",
                     "old_copy_is_reference_not_instruction")}
    if "sender_identity" in legacy:
        out["sender_identity"]=legacy["sender_identity"]
    if "company_identity" in legacy:
        out["company_identity"]=legacy["company_identity"]
    # A manually selected known contact may not yet have been migrated to
    # the typed contact table. Preserve it as an attributed *recipient hint*
    # rather than claiming verification or overwriting typed identity.
    if not (model_payload.get("contact") or {}).get("email"):
        legacy_contact=legacy.get("contact") or {}
        if (isinstance(legacy_contact,dict) and
                any(legacy_contact.get(k) for k in ("name","email","role"))):
            out["unverified_recipient_hint"]={
                k:legacy_contact.get(k) for k in ("name","email","role")
                if legacy_contact.get(k)}
            out["unverified_recipient_hint"]["verified"]=False
    out["commercial_context_hash"]=model_payload["commercial_context_hash"]
    out["model_input_lane"]=lane
    return out
