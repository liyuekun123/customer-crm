"""AQ-03A/B: conservative evidence classification and bounded candidate recovery.

Read-only / pure helpers. Never create contacts, customers, messages, tasks, or
promotions. Keep weak application/SEO/search signals separate from purchase proof.
"""
from __future__ import annotations
import datetime as dt
import json
from urllib.parse import urlparse

VERSION = "aq03ab-trust-recovery-v1"
TRADE_TYPES = {"importyeti_trade","manual_trade_public"}
WEAK_TYPES = {"web_search_result","candidate_signal","category_opportunity","association_directory"}
WA_OUTCOMES = {"wa_lookup_retry","wa_lookup_pending"}
LOW_FREQUENCY = {"relevant_gateway_guard_blocked","relevant_no_verified_contact",
                 "identity_unresolved_low_frequency","uncertain_low_frequency",
                 "official_evidence_missing"}
MAX_PROVIDER_RETRIES = 3


def _date(value):
    try:return dt.datetime.fromisoformat(str(value)[:19])
    except (ValueError,TypeError):return None


def _host(s):
    t=str(s or "")
    if "://" not in t:t="https://"+t
    try:return (urlparse(t).hostname or "").lower().removeprefix("www.").strip(".")
    except ValueError:return ""


def classify_evidence(row, company_domain=None, now=None):
    typ=str(row.get("evidence_type") or "")
    prov=str(row.get("provenance") or "")
    url=row.get("source_url")
    current=now or dt.datetime.now()
    stamp=_date(row.get("observed_at") or row.get("created_at"))
    stale=not stamp or stamp>current+dt.timedelta(days=1) or stamp<current-dt.timedelta(days=365)
    same_company=bool(_host(company_domain) and _host(url)==_host(company_domain))
    try:meta=json.loads(row.get("metadata_json") or "{}")
    except (ValueError,TypeError):meta={}
    if not isinstance(meta,dict):meta={}
    tier="weak_lead"
    purchase=False
    reason="Search, SEO, index or directory data cannot substantiate direct purchases"
    if typ in TRADE_TYPES:
        relation=str(meta.get("relation") or "").lower()
        buyer=relation in {"buyer","importer","consignee","buyer_importer"}
        has_product=bool(str(meta.get("product_description") or "").strip())
        shipment=_date(meta.get("shipment_date"))
        shipment_recent=bool(shipment and current-dt.timedelta(days=1095)<=shipment<=current+dt.timedelta(days=1))
        source_valid=str(url or "").startswith("https://") and not stale and shipment_recent
        if buyer and has_product and source_valid and bool(str(meta.get("shipment_date") or "").strip()):
            tier="trade_buyer_evidence";purchase=True;reason="Dated trade buyer/importer relation and product description"
        else:
            tier="unverified_trade";reason="Trade source missing buyer relation, product, date or recent URL"
    elif typ=="purchase_signal" and prov=="hq03:purchase:v1":
        tier="derived_purchase_claim"
        reason="HQ-03 derived purchase summary is not independent shipment evidence"
    elif typ=="application_signal" and prov=="hq03:application:v1":
        tier="application_inference"
        reason="Application/resin compatibility does not establish additive purchase"
    elif typ in {"aq02d_identity_audit","aq02d_development_preparation"}:
        tier="official_identity_context"
        reason="Identity/site claim does not establish imports or additive orders"
    elif typ in {"website_page","website_product_match"}:
        tier="official_product_or_site" if same_company else "unverified_website"
        reason="Official site/product offering may support ICP, not buyer-side additive orders"
    return {"evidence_type":typ,"tier":tier,"purchase_verified":purchase,
            "stale":stale,"same_company_site":same_company,
            "reason":reason,"source_url":url}


def candidate_audit(conn,cid,now=None):
    row=conn.execute("SELECT domain,website,discovery_status,crm_customer_id FROM prospect_candidates WHERE id=?",(cid,)).fetchone()
    if not row:raise ValueError("missing candidate")
    c=dict(row);domain=c.get("domain") or c.get("website")
    evidence=[classify_evidence(dict(r),domain,now=now) for r in conn.execute(
        "SELECT evidence_type,provenance,source_url,metadata_json,observed_at,created_at FROM prospect_evidence WHERE candidate_id=?",(cid,))]
    tiers={}
    for e in evidence:tiers[e["tier"]]=tiers.get(e["tier"],0)+1
    return {"version":VERSION,"candidate_id":cid,"evidence_count":len(evidence),
            "tiers":tiers,"independent_trade_purchase_verified":any(e["purchase_verified"] for e in evidence),
            "application_not_purchase":True,"shadow_only":True}


def recovery_decision(candidate, *,accepted_official_email=False,new_evidence=False,wa_ready=False,provider_retries=None,now=None):
    now=now or dt.datetime.now()
    status=str(candidate.get("discovery_status") or "")
    outcome=str(candidate.get("contact_research_outcome") or "")
    due=_date(candidate.get("next_contact_review_at"))
    attempts=int(candidate.get("contact_research_attempts") or 0)
    if status in {"rejected","promoted_to_crm"} or candidate.get("crm_customer_id"):
        return {"state":"terminal","automatic":False,"reason":"Rejected or already promoted"}
    if status!="on_hold":
        return {"state":"normal","automatic":True,"reason":"Ordinary discovery guard remains in force"}
    if not due or due>now:
        return {"state":"not_due","automatic":False,"reason":"Review date not yet due"}
    if outcome in WA_OUTCOMES and not wa_ready:
        return {"state":"await_wa_commissioning","automatic":False,"reason":"WA bridge unavailable; independent email may be reviewed separately"}
    if outcome=="provider_retry" and int(provider_retries if provider_retries is not None else attempts)>=MAX_PROVIDER_RETRIES:
        return {"state":"manual_provider_exhausted","automatic":False,"reason":"Provider retries exhausted"}
    if outcome in LOW_FREQUENCY and not new_evidence:
        return {"state":"await_new_evidence","automatic":False,"reason":"No evidence change; do not repeat identical website research"}
    if outcome in {"relevant_no_verified_contact"} and not accepted_official_email and not new_evidence:
        return {"state":"await_verified_contact","automatic":False,"reason":"No new official verified contact"}
    if outcome=="wa_lookup_retry" and accepted_official_email:
        return {"state":"manual_channel_review","automatic":False,"reason":"Independent email exists but obsolete WA hold requires controlled review"}
    if attempts>=3 and outcome not in {"provider_retry"}:
        return {"state":"manual_research_limit","automatic":False,"reason":"Bounded research attempts reached"}
    return {"state":"eligible_for_reassessment","automatic":True,"reason":"Due with changed evidence and safety gate"}
