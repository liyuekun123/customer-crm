"""Compact, sourced, non-authorizing context for CRM buyer-contact research.

This is a research input, not a verified contact, company-rename, or send gate.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import lanjing_contact_priority as CONTACTS

GRADE_NAME = re.compile(
    r"(?i)^(?:AO|UV|HALS|FR|DBDPE|BHT|B215|B225|6PPD|RD)[\s._-]*"
    r"(?:\d{1,5}[A-Z]?|[A-Z]{1,5})?$"
)
LEGAL_ENTITY = re.compile(
    r"\b(?:[A-Z][A-Za-z&.-]+\s+){1,6}"
    r"(?:Industries|Chemicals|Polymer|Polymers|Masterbatch|"
    r"Private\s+Limited|Pvt\.?\s+Ltd\.?|Ltd\.?|"
    r"Sdn\.?\s+Bhd\.?)\b", re.I
)
RISK_WORDS = ("current unverified", "current affiliation unverified",
              "现任职未知", "现任职未核实", "采购职责未核实")


def suspicious_name(name: str) -> bool:
    value = str(name or "").strip()
    return not value or value.casefold()=="main home" or bool(GRADE_NAME.fullmatch(value))


def domain_match(url: str, domain: str) -> bool:
    host = str(urlparse(str(url or "")).hostname or "").lower().removeprefix("www.")
    domain = str(domain or "").lower().removeprefix("www.")
    return bool(domain and (host == domain or host.endswith("." + domain)))


def official_alias(company: dict, fetched_pages: list[dict]) -> dict:
    """Resolve a suspect *research label*, never overwrite the customer row.

    Requires a first-party HTTPS original and a legal/industry name containing
    the company's domain brand. A misleading page title is insufficient.
    """
    domain = str(company.get("domain") or "").lower().removeprefix("www.")
    brand = re.sub(r"[^a-z0-9]", "", domain.split(".")[0])
    if len(brand) < 5:
        return {"status": "identity_unresolved", "reason": "short_domain_brand"}
    for page in fetched_pages:
        url = page.get("url") or ""
        if not url.startswith("https://") or not domain_match(url, domain):
            continue
        for match in LEGAL_ENTITY.finditer(str(page.get("text") or "")[:10000]):
            name = " ".join(match.group().split()).strip(" .,-")
            normalized = re.sub(r"[^a-z0-9]", "", name.lower())
            if brand in normalized and len(normalized) > len(brand) + 4:
                # Page headings often read 'Welcome to [Company]'. Avoid
                # treating the heading preamble as part of a legal entity.
                words=name.split()
                for start in range(min(4,max(1,len(words)-1))):
                    candidate=" ".join(words[start:])
                    candidate_key=re.sub(r"[^a-z0-9]","",candidate.lower())
                    if candidate_key.startswith(brand) and len(candidate_key)>len(brand)+4:
                        name=candidate
                        break
                return {"status": "official_alias_for_research", "name": name,
                        "url": url, "source": "first_party_original",
                        "customer_record_changed": False}
    return {"status": "identity_unresolved",
            "reason": "no_first_party_attributable_company_name"}


def compact_context(conn, customer: dict, *, max_contacts: int = 12) -> dict:
    """No raw private correspondence, prices, repeated CRM dump or imagined jobs."""
    rows = [dict(x) for x in conn.execute(
        """SELECT id,name,role,role_class,email,source,verify_result,
                  email_mx,verified_at,verify_note,notes,is_do_not_send,email_type
           FROM contacts WHERE customer_id=? ORDER BY id""",
        (customer["id"],))]
    def useful(row):
        return bool(row.get("name") or row.get("email"))
    usable = [r for r in rows if useful(r)]
    # Even the compact AI research view must not hide a procurement route
    # behind a generic verified/sales gateway merely because the latter
    # has a display name. Verification/MX never sort business relevance.
    usable.sort(key=lambda r: (
        0 if CONTACTS.original_material_route(conn,customer["id"],r) and CONTACTS.cold_referral_eligible(r) else 1,
        CONTACTS.priority(r)[0],
        0 if r.get("name") and r.get("email") else
        1 if r.get("name") else 2,
        r["id"]))
    contacts = []
    sources = []
    seen=set()
    for row in usable:
        key=(str(row.get("name") or "").casefold().strip(),str(row.get("email") or "").casefold().strip(),str(row.get("role") or "").casefold().strip())
        if key in seen:continue
        seen.add(key)
        if len(contacts)>=max_contacts:break
        source = str(row.get("source") or "")[:550]
        note = " ".join(str(row.get(k) or "")
                        for k in ("verify_note","notes")).lower()
        contacts.append({
            "contact_id": row["id"], "name": row.get("name") or "",
            "role": row.get("role") or row.get("role_class") or "",
            "email": row.get("email") or "",
            "source": source, "mailbox_mx_checked": row.get("email_mx")==1,
            "mailbox_mx_status":row.get("email_mx"),
            "contact_purpose":CONTACTS.classification(row),
            "original_card_route":CONTACTS.original_card_route(conn,customer["id"],row),
            "contact_purpose_is_not_current_role_proof":True,
            "source_verification": row.get("verify_result") or "unverified",
            "current_affiliation_verified": False,
            "uncertainty": (
                "current affiliation / remit not established"
                if (not row.get("verified_at") or any(w in note for w in RISK_WORDS))
                else "MX or source verification does not prove current job"
            ), "do_not_contact": bool(row.get("is_do_not_send")),
        })
        if "https://" in source:
            u = source[source.index("https://"):].strip().split()[0]
            if u not in sources and u.startswith("https://") and len(u) < 550:
                sources.append(u)
    names = sum(bool(x.get("name")) for x in contacts)
    prior_unopened_leads = []
    # Previously, a blocked professional source such as a 403 URL vanished
    # entirely between AI attempts. Reuse only the non-authorizing audit
    # breadcrumb, NEVER as verified current employment or a sendable email.
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='crm_procurement_research'").fetchone():
        row=conn.execute(
            "SELECT queries_json FROM crm_procurement_research "
            "WHERE customer_id=?",(customer["id"],)).fetchone()
        try:
            audits=json.loads(row["queries_json"] or "[]") if row else []
            for item in audits if isinstance(audits,list) else []:
                if not isinstance(item,dict) or item.get("category") not in (
                        "ai_live_public_source","carryforward_ai_lead_audit"):
                    continue
                for lead in item.get("unopened_research_hints") or []:
                    if (isinstance(lead,dict) and lead.get("name") and
                            lead.get("source_url") and
                            lead.get("evidence_grade")=="model_citation_unopened"
                            and len(prior_unopened_leads)<12
                            and not any(
                                str(old["name"]).casefold()==
                                str(lead["name"]).casefold() and
                                old["source_url"]==lead["source_url"]
                                for old in prior_unopened_leads)):
                        prior_unopened_leads.append({
                            "name":str(lead["name"])[:100],
                            "reported_role":str(lead.get("reported_role") or "")[:100],
                            "source_url":str(lead["source_url"])[:550],
                            "evidence_excerpt":str(lead.get(
                                "model_excerpt_for_followup") or "")[:300],
                            "evidence_grade":"unopened_unverified",
                            "may_create_outreach":False,
                        })
        except (TypeError,ValueError,KeyError):
            pass
    import prospect_procurement_first_v3 as STAGE
    prospect=STAGE.linked(conn,customer["id"]) if STAGE.enabled() else None
    prospect_hints=[]
    if prospect:
        for raw in conn.execute("""SELECT source_url,source_title FROM prospect_evidence
            WHERE candidate_id=? AND evidence_type='website_page' ORDER BY id LIMIT 20""",(prospect["id"],)):
            url=str(raw["source_url"] or "")
            if domain_match(url,customer.get("domain") or "") and url.startswith("https://") and url not in sources:
                sources.append(url)
        for raw in conn.execute("""SELECT name,job_title,department,email,source_url,source_text,verification_status
            FROM prospect_contacts WHERE candidate_id=? AND verification_status<>'rejected'
            ORDER BY confidence DESC,id LIMIT 12""",(prospect["id"],)):
            r=dict(raw)
            if not domain_match(r.get("source_url"),customer.get("domain") or ""):continue
            if not r.get("name") and not r.get("email"):continue
            if any(str(x.get("email") or "").casefold()==str(r.get("email") or "").casefold()
                   and str(x.get("name") or "").casefold()==str(r.get("name") or "").casefold() for x in contacts):continue
            prospect_hints.append({"name":r.get("name"),"role":r.get("job_title") or r.get("department"),
                "email":r.get("email"),"source_url":r.get("source_url"),
                "source_excerpt":str(r.get("source_text") or "")[:350],
                "verification_status":r.get("verification_status"),"current_affiliation_verified":False})
    import shared_business_evidence as SHARED
    return {
        "independent_business_evidence":SHARED.context(conn,customer) if SHARED.enabled() else None,
        "prior_prospect_contact_hints":prospect_hints,
        "customer_id": customer["id"],
        "public_company": {
            "name": customer.get("name") or "",
            "domain": customer.get("domain") or "",
            "country": customer.get("country") or "",
        },
        "known_contacts": contacts,
        "prior_unopened_leads": prior_unopened_leads,
        "existing_source_urls": sources[:6],
        "unresolved_questions": [
            "Confirm the exact legal or trading company identity with its official domain",
            "Check whether each existing named lead still works there and its actual role",
            "Prioritize original business-card contact; otherwise find buying decision makers, purchasing department, related technical/R&D/production/management, then suitable general referral",
            "Never use sales or product-sales enquiry mailboxes as purchasing referrals; MX is only technical evidence",
            "Locate literal source-published addresses; a name-only source is still a lead",
        ], "existing_named_lead_count": names,
        "research_only": True, "email_approval_authorized": False,
    }
