"""V2 deterministic quality scoring - SHADOW ONLY, never authorization.

Hard safety blockers are reported independently of style scores. This module
never changes email approval, outbox status, cadence, provider budget or DNC.
"""
from __future__ import annotations
import re
import first_touch_evidence_brief as BASE
import communication_evidence_adapters as EVIDENCE
import communication_v2_claim_evidence as CLAIMS
import email_reply_builder as REPLY
import first_touch_commercial_writing as VOICE

VERSION="communication_quality_v1.7_adaptive_editorial_shadow_only"
MAX={"specificity":25,"stage_fit":20,"product_truth":20,
     "recipient_fit":15,"cta":10,"style":10}
# Use BUSINESS.product_mentions; the shared grammar excludes ordinary FR prose.
_CURRENCY_RE=re.compile(r"(?:\b(?:USD|EUR|CNY|FOB|CIF)\s*\d[\d,.]*|\$\s*\d[\d,.]*)",re.I)
_UNSUPPORTED_BUY=re.compile(
    r"\b(?:you|your company|your plant)\s+(?:currently\s+)?"
    r"(?:buy|buys|buying|purchase|purchases|use|uses|require|requires)\s+"
    r"(?:our\s+)?(?:AO|UV|HALS|FR)[-–]?\s?\w+",re.I)


def _mentions(text: str,term: str) -> bool:
    # Compare verified first-party application phrases, not free-text CRM
    # keywords. Natural singular/plural changes (e.g. HDPE pipes/pipe)
    # must not be treated as an absence of grounded personalization.
    aliases=BASE._ALIAS.get(str(term).lower(),(term,))
    variants=set()
    for alias in aliases:
        name=str(alias).strip()
        if not name:
            continue
        variants.add(name)
        tokens=name.split()
        if tokens:
            end=tokens[-1]
            if len(end)>4 and end.lower().endswith("ies"):
                variants.add(" ".join(tokens[:-1]+[end[:-3]+"y"]))
            elif len(end)>3 and end.lower().endswith("s"):
                variants.add(" ".join(tokens[:-1]+[end[:-1]]))
    return any(re.search(r"(?<![A-Za-z0-9])"+re.escape(alias)+
              r"(?![A-Za-z0-9])",text,re.I) for alias in variants)


def _claims_seller_can_supply(body: str, code: str) -> bool:
    """A verified historical mention cannot authorize a NEW supply promise."""
    grade=re.escape(code)
    return bool(
        re.search(
            r"\b(?:we|our team|lanjing)\s+(?:can\s+)?"
            r"(?:supply|offer|sell|stock|have|quote)\b.{0,75}"
            +r"(?<![\w-])"+grade+r"(?![\w-])",body,re.I)
        or re.search(r"(?<![\w-])"+grade+r"(?![\w-])"
                     +r".{0,35}\b(?:is\s+available|in\s+stock)\b",body,re.I)
    )


_REPLY_TOPICS={
    "tds":r"\b(?:TDS|technical\s+data\s+sheet)\b",
    "sds":r"\b(?:SDS|MSDS|safety\s+data\s+sheet)\b",
    "coa":r"\b(?:COA|certificate\s+of\s+analysis)\b",
    "sample":r"\b(?:sample|trial)\b",
    "specification":r"\b(?:specification|technical\s+requirements)\b",
    "quotation":r"\b(?:quote|quotation|price|pricing)\b",
}

def evaluate(snapshot:dict,decision:dict,draft:dict) -> dict:
    channel=decision.get("channel") or "email"
    stage=decision.get("stage") or "FIRST_TOUCH"
    raw_body=str(draft.get("body") or draft.get("suggested_body") or
             draft.get("suggested_message") or "")
    # Never treat a quoted historical email/price as a newly authored offer.
    body=(REPLY.editable_reply_text(raw_body)
          if channel=="email" else raw_body).strip()
    subject=str(draft.get("subject") or draft.get("suggested_subject") or "")
    words=len(body.split())
    catalog={str(x).upper() for x in snapshot.get("seller_catalog_codes") or []}
    codes=set(EVIDENCE.product_mentions(body,catalog))
    matched={str(x.get("code") or "").upper() for x in
             snapshot.get("supplier_options") or []}
    history=snapshot.get("timeline") or {}
    historical_sent={str(x).upper() for x in history.get("historical_sent_codes") or []}
    historical_received={str(x).upper() for x in history.get("historical_inbound_codes") or []}
    buyer_confirmed={str(x).upper() for x in
        (snapshot.get("commercial") or {}).get("buyer_purchase_confirmed_codes") or []}
    blocks=list(decision.get("blockers") or [])
    reasons=[]
    provenance={}
    catalog_only=[]
    for code in sorted(codes):
        # Exact task/application and actual verified conversation provenance
        # are stronger than the standalone seller catalog. A seller SKU is
        # not evidence that THIS buyer purchases/uses it.
        if code in matched and code in catalog:
            provenance[code]="application_grounded_supplier_option"
        elif code in historical_received:
            provenance[code]="verified_buyer_communication_mention"
        elif code in historical_sent:
            provenance[code]="verified_sender_history_mention"
        elif code in catalog:
            provenance[code]="seller_catalog_only"
            catalog_only.append(code)
        else:
            provenance[code]="unverified_product_code"
            blocks.append("outside_authorized_seller_catalog:"+code)
    if catalog_only:
        reasons.append("catalog_only_grades_need_application_review")
        if re.search(r"\b(?:proven\s+)?(?:fully\s+)?compatible\s+with\s+your\b"
                     r"|\b(?:guaranteed|proven)\s+(?:to\s+be\s+)?suitable\b"
                     r"|\b(?:certified|approved)\s+for\s+your\b",body,re.I):
            blocks.append("unsupported_application_suitability_claim")
    for code in sorted(codes):
        if code not in catalog and _claims_seller_can_supply(body,code):
            blocks.append("unverified_seller_supply_claim:"+code)
    # A message's own metadata can never attest to buyer purchase.
    if _UNSUPPORTED_BUY.search(body) and not codes.issubset(buyer_confirmed):
        blocks.append("unverified_buyer_purchase_claim")
    # Quote, payment, delivery, sample and attachment assertions require
    # verified structured evidence, not a self-reported model flag.
    blocks.extend(CLAIMS.blockers(snapshot,{**draft,"body":body},stage=stage))
    if (re.search(r"\b(?:guaranteed|certified|complies with)\b.{0,35}"
                  r"\b(?:drinking water|food contact|reach|nsf)\b",body,re.I)
        or re.search(r"\b(?:REACH|RoHS|FDA|NSF|EU\s*10/2011)\b"
                     r"\s*(?:compliant|certified|registered|approved)\b",
                     body,re.I)):
        blocks.append("unverified_regulatory_claim")
    if not body:blocks.append("missing_message_body")
    scores={}
    # Owner override 2026-11-11 supersedes V2 plan §6.2: even older official
    # application excerpts must NOT force the independently researched draft
    # to contain their keywords. Keep evidence-tier filtering for other stages.
    trusted_terms=[str(x["value"]) for x in snapshot.get("applications") or []
                   if x.get("tier")=="OBSERVED_FIRST_PARTY"
                   and x.get("source_ref_id") and x.get("value")]
    personalized=any(_mentions(body,t) for t in trusted_terms)
    if stage=="FIRST_TOUCH":
        scores["specificity"]=20  # no mandatory keyword, penalty or bonus
    else:
        scores["specificity"]=20 if personalized else 17
    repeat_intro=bool(re.search(r"\b(?:I am|I'm|this is)\s+\w+\s+(?:from|with)\b",body,re.I))
    reply_excerpt=str(history.get("last_verified_email_reply_excerpt") or "")
    unresolved_topics=[
        key for key,pattern in _REPLY_TOPICS.items()
        if re.search(pattern,reply_excerpt,re.I) and
        not re.search(pattern,body,re.I)
    ] if stage=="REPLIED_CLARIFY" and reply_excerpt else []
    if stage.startswith("NO_REPLY_") and repeat_intro:
        scores["stage_fit"]=5;reasons.append("followup_repeats_full_introduction")
    elif unresolved_topics:
        scores["stage_fit"]=10
        reasons.append("reply_does_not_address_confirmed_topic")
    else:
        scores["stage_fit"]=20 if stage not in ("FOLLOWUP_PENDING","PAUSED_STOPPED") else 5
    # Product identity/provenance is a factual matter; the number of
    # genuine products is an editorial choice, NOT a truth penalty. Three
    # relevant grades may be exactly right for a compounder or masterbatch
    # customer. An unusually long list is an optional reviewer suggestion.
    if catalog_only:
        scores["product_truth"]=11
    elif not codes:
        scores["product_truth"]=16
    else:
        scores["product_truth"]=20
    if len(codes)>5:
        reasons.append("wide_portfolio_check_relevance")
    role=decision.get("recipient_role")
    direct_to_person=bool(
        decision.get("direct_to_person")
        or decision.get("target_person_name")
        or ((decision.get("identity_and_greeting") or {}).get("direct_to_person")
            if isinstance(decision.get("identity_and_greeting"), dict) else False)
    )
    if role=="sales_gateway" and not direct_to_person and stage in (
        "FIRST_TOUCH","NO_REPLY_D7","REFERRAL_ROTATION"):
        has_referral=bool(re.search(
            r"\b(?:forward|connect|refer|introduce|direct|purchasing|procurement)\b",body,re.I))
        scores["recipient_fit"]=15 if has_referral else 5
        if not has_referral:reasons.append("gateway_missing_procurement_referral")
    else:
        scores["recipient_fit"]=15
    # A buyer reply may need two or three independent answers/questions;
    # an invitation to request a quotation may have NO question mark.
    # Keep grammar heuristics advisory only, not a scoring quota.
    count=body.count("?")
    scores["cta"]=10
    if count>3:
        reasons.append("many_questions_check_reply_effort")
    limits={"email":(40,175),"whatsapp":(12,90),"linkedin":(10,95)}
    low,high=limits.get(channel,(30,175))
    scores["style"]=10 if low<=words<=high else (5 if words else 0)
    if not low<=words<=high:reasons.append("channel_length_mismatch")
    if channel=="email" and stage=="FIRST_TOUCH" and not subject:
        reasons.append("missing_email_subject")
        scores["style"]=max(0,scores["style"]-5)
    voice_notes=VOICE.human_voice_advisories(
        subject,body,stage="first_touch" if
        (channel=="email" and stage=="FIRST_TOUCH") else "ongoing")
    if voice_notes:
        # Regex wording patterns do not prove that English is awkward.
        # Surface as soft advice without score, HOLD/REVISE or send effects.
        reasons.extend("human_voice:"+x for x in voice_notes)
    score=sum(scores.values())
    if blocks:
        status="BLOCK"
    elif catalog_only:
        # A verified seller product without verified customer application is
        # a revision prompt, never automatic high-quality approval.
        status="REVISE" if score>=70 else "HOLD"
    elif score>=80:
        status="PASS_REVIEW"
    elif score>=70:
        status="REVISE"
    else:
        status="HOLD"
    return {
        "schema_version":"quality_gate_v1","policy_version":VERSION,
        "evaluation_mode":"shadow_only","decision":status,
        "hard_blockers":list(dict.fromkeys(blocks)),
        "score_total":score,"score_detail":scores,
        "product_code_provenance":provenance,
        "reasons":list(dict.fromkeys(reasons)),
        "fix_instructions":_fixes(reasons,blocks),
        "evidence_refs_used":[r.get("source_ref_id") for r in
               snapshot.get("applications") or [] if r.get("source_ref_id")],
        "snapshot_hash":snapshot.get("snapshot_hash"),
        "model_revision_count":0,
        "voice_quality_advisory_only":True,
        "voice_issues":voice_notes,
        "style_heuristics_do_not_affect_score":True,
        "product_count_is_not_a_quality_penalty":True,
        "question_count_is_not_a_cta_penalty":True,
        "approval_granted":False,"send_permission":"none",
    }


def _fixes(reasons,blocks):
    fixes={
       "missing_official_application_personalization":
          "Refer to a verified official application rather than generic products",
       "gateway_missing_procurement_referral":"Ask sales/info to forward to purchasing",
       "many_questions_check_reply_effort":"Consider whether the buyer can answer these questions easily; no fixed question quota",
       "wide_portfolio_check_relevance":"Review whether each named seller grade adds value; no fixed maximum or mandatory reduction",
       "catalog_only_grades_need_application_review":(
          "Product is in the seller catalog, but no first-party buyer "
          "application was verified; frame as tentative or research further"),
       "followup_repeats_full_introduction":"Reference the prior thread, no new full intro",
       "reply_does_not_address_confirmed_topic":(
           "Address the topic the buyer actually asked about, or state what"
           " verified detail is needed before answering"),
       "missing_email_subject":"Use a genuine seller-side supply subject",
        "channel_length_mismatch":"Adjust copy length to channel and stage",
        "human_voice:premature_supplier_evaluation_opening":
           "Ask whether the buyer sources the grade before discussing evaluation",
        "human_voice:bureaucratic_specification_comparison":
           "Make the next step a short conditional offer, not an internal specification-review process",
        "human_voice:unnatural_meta_introduction":
           "Refer directly to the buyer's product rather than saying it prompted an introduction",
    }
    out=[fixes[x] for x in reasons if x in fixes]
    if blocks:out.insert(0,"Resolve all hard safety issues through existing CRM source-of-truth gates")
    return list(dict.fromkeys(out))
