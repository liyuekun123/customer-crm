"""EvidenceSnapshot v1: read-only grounded communication facts.

Stable hash excludes wall clock, no provider calls, no mutations, no fake
SMTP/WhatsApp evidence. Every actual claim has a first-party or CRM source ref.
"""
from __future__ import annotations
import datetime as dt
import hashlib
import json
from zoneinfo import ZoneInfo

import communication_evidence_adapters as A
import first_touch_evidence_brief as BRIEF

VERSION="evidence_snapshot_v1"
BJ=ZoneInfo("Asia/Shanghai")


def _date(value) -> str:
    if value is None:
        return dt.datetime.now(BJ).isoformat(timespec="seconds")
    if isinstance(value,dt.datetime):
        if value.tzinfo is None:
            raise ValueError("as_of_requires_explicit_timezone")
        return value.astimezone(BJ).isoformat(timespec="seconds")
    try:
        val=dt.datetime.fromisoformat(str(value))
    except (ValueError,TypeError) as exc:
        raise ValueError("invalid_as_of_time") from exc
    if val.tzinfo is None:
        raise ValueError("as_of_requires_explicit_timezone")
    return val.astimezone(BJ).isoformat(timespec="seconds")


def _ref(url: str) -> str:
    return "EV-"+hashlib.sha256(str(url).encode()).hexdigest()[:16]


def _normalize_contact(record):
    if not record:return None
    role=str(record.get("role_class") or record.get("role") or "").lower()
    address=str(record.get("email") or "").lower()
    gateway=any(address.startswith(x) for x in ("info@","sales@","contact@","office@","enquiry@"))
    if gateway: normalized="sales_gateway"
    elif any(x in role for x in ("采购","purchas","procurement","sourcing")):
        normalized="procurement"
    elif any(x in role for x in ("technical","技术","rd","研发")):
        normalized="technical"
    else: normalized="unconfirmed"
    return {
        "id":record["id"],"name":record.get("name"),
        "role":record.get("role"),"role_class":record.get("role_class"),
        "normalized_role":normalized,"email":record.get("email"),
        "whatsapp":record.get("whatsapp"),
        "email_verified":bool(record.get("email") and record.get("email_mx")
                    and record.get("verify_result")=="通过"),
        "contact_source":record.get("source"),
        "is_do_not_send":bool(record.get("is_do_not_send")),
        "employment_current_verified":False,
    }


def build(conn, customer_id: str, contact_id: str | None=None,
          as_of=None) -> dict:
    timestamp=_date(as_of)
    cutoff=timestamp[:19].replace("T"," ")
    customer=A.customer(conn,customer_id)
    if not customer:raise ValueError("customer_not_found")
    person=A.contact(conn,customer_id,contact_id)
    brief=A.official_brief(conn,customer_id,customer.get("domain"))
    official_observed_at=A.official_research_observed_at(conn,customer_id)
    available=A.sellable_catalog_codes(conn)
    refs=[]
    for e in brief.get("evidence") or []:
        url=e.get("url")
        if url and all(x["uri"]!=url for x in refs):
            refs.append({"id":_ref(url),"origin":"official_site",
                        "uri":url,"observed_at":official_observed_at,
                        "claim_scope":"business_application_only"})
    terms=[]
    for term in brief.get("application_terms") or []:
        related=next((r for r in refs if any(
            x.get("url")==r["uri"] and term.lower() in
            str(x.get("summary") or "").lower()
            for x in brief.get("evidence") or [])),None)
        if related:
            terms.append({"value":term,"tier":"OBSERVED_FIRST_PARTY",
                "source_ref_id":related["id"],
                "claim_scope":"website_application_clue_not_confirmed_procurement"})
    choices=BRIEF.select_intro_offer_options(
        [x for x in brief.get("application_fit_products") or []
         if str(x.get("code") or "").upper() in available],
        [x["value"] for x in terms],limit=12)
    offers=[]
    for choice in choices:
        id_=_ref(choice.get("source_url"))
        if id_ not in {r["id"] for r in refs}:continue
        offers.append({"code":str(choice["code"]).upper(),
            "basis":"SUPPLIER_OFFER_OPTION",
            "source_evidence_ids":[id_],
            "buyer_purchase_confirmed":False,
            "regulatory_suitability_confirmed":False,
            "application_terms":choice.get("application_terms") or []})
    history=A.reliable_timeline(conn,customer_id,cutoff,seller_codes=available)
    commercial=A.commercial_context(conn,customer_id)
    conflicts=[]
    if person:
        label=str(person.get("role_class") or person.get("role") or "").lower()
        mail=str(person.get("email") or "").lower()
        if any(s in label for s in ("purchas","procurement","采购")) and any(
          mail.startswith(s) for s in ("sales@","info@","contact@")):
            conflicts.append({"code":"role_vs_gateway_address_mismatch",
              "requires_review":True,"source":"contact_role_and_actual_address",
              "claim":"verified_procurement_owner_not_proven"})
    summary={
        "schema_version":VERSION,
        "customer_id":customer_id,"contact_id":contact_id,
        "owner_user_id":customer.get("owner_user_id"),
        "customer":{
            "verified_name":customer["name"],"country":customer.get("country"),
            "domain":customer.get("domain"),
            "customer_type":customer.get("customer_type"),
            "status":customer.get("status"),
            "tz":customer.get("tz")},
        "applications":terms,
        "supplier_options":offers,
        # Seller catalog authorization is NOT evidence of buyer use or
        # application fit. Only supplier_options carry official application
        # references. This is an internal read-only evidence registry.
        "seller_catalog_codes":sorted(available),
        "contact":_normalize_contact(person),
        "timeline":history,
        "commercial":commercial,
        "cadence_tasks":A.cadence_tasks(conn,customer_id),
        "restrictions":A.restrictions(customer,person),
        "evidence_conflicts":conflicts,
        "source_refs":refs,
        "evidence_quality":brief.get("source_quality"),
        "send_permission":"none",
        "human_approval_required":True,
    }
    # Stable over identical business evidence: not the transient creation time.
    serialized=json.dumps(summary,ensure_ascii=False,sort_keys=True,
                          separators=(",",":"),default=str).encode()
    summary["snapshot_hash"]="sha256:"+hashlib.sha256(serialized).hexdigest()
    summary["built_at_bj"]=timestamp
    return summary
