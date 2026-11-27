"""Layer 2: one provider-independent sales writing interface.

Decoupled by Contract V1: external systems can supply a server-authorized
CommercialContextV1 JSON through a scoped adapter and receive a draft. The
pure core never reads the CRM, touches an email queue, approves or dispatches.
"""
from __future__ import annotations
import re
from typing import Any, Callable
import ai_commercial_contracts as C

class WriterError(ValueError):pass

# The objective is guidance, never a mandatory subject/template/CTA.
OBJECTIVES={
 "first_touch":"earn a genuine reply about a buyer-relevant sourcing opportunity",
 "followup":"advance a real conversation with a new useful business angle",
 "reply":"answer the latest verified buyer request accurately and help next decision",
 "inquiry":"clarify an expressed buying requirement and progress toward an RFQ",
 "quote":"respond accurately with authorized terms and resolve next purchasing step",
 "sample":"progress a real sample or formulation evaluation without fabricated results",
 "negotiation":"resolve the real outstanding commercial decision without pressure",
}

def require_contract(context):
    try:
        return (context if isinstance(context,C.CommercialContextV1)
                else C.CommercialContextV1.from_dict(context))
    except (TypeError,KeyError,ValueError) as exc:
        raise WriterError("invalid commercial context: "+str(exc)) from exc

def provider_payload(context,*,guidance=""):
    c=require_contract(context)
    if len(guidance)>2000:raise WriterError("owner guidance too long")
    if c.channel!="email":raise WriterError("email writer requires email channel")
    evidence=[x.__dict__.copy() for x in c.evidence]
    # The model may select any authentic current SELLER grade; a shortlist is
    # advice not a grade-use assertion or hard whitelist.
    import ai_writing_input_projection as MODEL_INPUT
    raw={
        "commercial_context_schema":c.schema_version,
        "commercial_context_hash":c.context_hash,
        "policy_version":c.policy_version,
        "stage":c.stage,
        "commercial_objective":OBJECTIVES[c.stage],
        "customer":dict(c.company),
        "contact":dict(c.recipient),
        "buyer_verified_facts":[x for x in evidence if x["statement_kind"]=="buyer_fact"],
        "buyer_interest_signals":[x for x in evidence if x["statement_kind"]=="buyer_interest"],
        "buyer_hypotheses":[x for x in evidence if x["statement_kind"]=="hypothesis"],
        "seller_verified_claims":[x for x in evidence if x["statement_kind"]=="supplier_capability"
                    and x["claim_key"]!="seller_grade"],
        # Ranked matches are a sales suggestion, not a product license.
        # Legacy Provider still reads allowed_products: supply the FULL
        # actual seller catalogue rather than the narrower recommendation.
        "seller_catalogue":c.seller_catalogue,
        "seller_offer_candidates":c.seller_offer_candidates,
        "allowed_products":c.seller_catalogue,
        "product_selection_policy":{
            "authorization_source":"seller_catalogue",
            "recommendations_are_ranked_nonexclusive":True,
            "buyer_grade_usage_not_established_by_seller_catalogue":True,
            "minimum_product_count":None,
        },
        "historical_communication":c.correspondence,
        "current_purchase_process":c.stage_requirements,
        "owner_guidance":guidance.strip(),
        "constraints":[
            "Write as experienced Lanjing export salesperson; highlight real commercial value.",
            "Only claim genuine Lanjing supplier products; do not claim buyer already purchases these grades.",
            "seller_offer_candidates are optional ranked ideas, NOT a product allowlist. The allowed_products compatibility field contains the full real catalogue, not the narrow shortlist. Select any genuinely relevant seller grade autonomously.",
            "Do not fabricate manufacturer/factory ownership, stock, price, certification or performance.",
            "Keep sending/approval and internal facts/risk review out of customer email text.",
            "This provider has no email/send/approve authority.",
        ],
        "human_approval_required":True,
        # Never override an authenticated human sender_name/email object
        # in an existing CRM lane. Company brand is NOT a mailbox identity.
        "supplier_brand":"Qingdao Lanjing Chemical",
        "provider_context_origin":"commercial-context-v1-authorized-adapter",
    }
    return MODEL_INPUT.compact_payload(raw)

def default_provider(stage,request):
    """Legacy Provider adapter. Keep one real model call per request."""
    import email_ai_provider as AIP
    if stage=="first_touch":
        return AIP.generate_initial_outreach(request)
    if stage in {"followup","inquiry","quote","sample","negotiation"}:
        return AIP.generate_followup(request)
    if stage=="reply":
        return AIP.analyze(request)
    raise WriterError("unsupported stage")

def _select_body(raw):
    for k in ("suggested_body","suggested_reply","reply_body","draft_body"):
        if str(raw.get(k) or "").strip():return str(raw[k]).strip()
    return ""

def write(context,*,provider:Callable|None=None,guidance="")->C.DraftProposalV1:
    c=require_contract(context)
    if c.stage=="first_touch":
        import sales_recipient_policy as SALES_ROUTE
        if SALES_ROUTE.sales_address(None,c.customer_id,c.recipient.get("email"),c.recipient):
            SALES_ROUTE.log_pre_provider(None,lane=c.stage,customer_id=c.customer_id,contact_id=c.contact_id)
            raise WriterError(SALES_ROUTE.REASON)
    request=provider_payload(c,guidance=guidance)
    # An injectable callable can implement a CRM runtime adapter, external
    # trusted Provider or deterministic mock; never authorizes outbound.
    call=provider or (lambda data:default_provider(c.stage,data))
    result=call(request)
    if not isinstance(result,dict):raise WriterError("Provider result must be an object")
    body=_select_body(result)
    subject=str(result.get("suggested_subject") or result.get("subject") or "").strip()
    if not body:raise WriterError("Provider did not return draft body")
    if c.channel=="email" and not subject:
        raise WriterError("Provider did not return subject")
    # Followups and replies always belong to the existing mail thread when
    # one is supplied by a trusted adapter; model must never retitle it.
    original=str(c.stage_requirements.get("thread_subject") or "").strip()
    if c.stage!="first_touch" and original:
        subject=original
    if c.stage=="first_touch" and re.match(r"(?i)^re\s*:",subject):
        raise WriterError("first-touch email may not invent a reply thread")
    decision=(result.get("research") or {}).get("writing_decision") or (
        result.get("writing_decision") or {})
    if not isinstance(decision,dict):decision={}
    actual=[str(x).strip().upper() for x in (
        result.get("focus_products") or decision.get("selected_products") or [])
        if isinstance(x,str) and x.strip()]
    selected=[];seen=set()
    for code in actual:
        if code not in seen:
            selected.append(code);seen.add(code)
    return C.DraftProposalV1(
        customer_id=c.customer_id,context_hash=c.context_hash,
        channel=c.channel,stage=c.stage,subject=subject,body=body,
        selected_products=selected,
        writing_decision={
            "objective":str(decision.get("objective") or OBJECTIVES[c.stage]),
            "selected_products":selected,
            "evidence_basis":list(decision.get("evidence_basis") or [])[:3],
            "actual_risks":list(decision.get("actual_risks") or [])[:10],
        },
        provider_receipt=(
            ((result.get("_provider_audit") or
              result.get("provider_audit") or {}).get("result_receipt_id")
              or (result.get("_provider_audit") or
                  result.get("provider_audit") or {}).get("receipt_id"))
            if isinstance(result.get("_provider_audit") or
                          result.get("provider_audit"),dict) else None),
    )
