"""Evidence-aware first-touch business-scope copy gate.

Separate the CRM target account from a parent group's whole website.
Intake/profile notes are *hints*, never claims that a source was verified.
No network, customer writes or model calls in this module.
"""
from __future__ import annotations
import json
import re

VERSION = "lanjing-first-touch-business-scope-v2"

def brief(conn, customer,*,repository=None):
    import prospect_business_identity as BUSINESS
    identity=BUSINESS.customer_role(conn,customer.get("id"),customer,repository=repository)
    name=str(customer.get("name") or "").strip()
    parent,sep,unit=name.partition(" - ")
    scoped=bool(sep and unit.strip())
    note=str(customer.get("notes") or "")
    profile=str(customer.get("profile_md") or "")
    # Consumer/industrial product hints from intake data do not prove use or
    # purchase. A model may describe these only as conditional APPLICATIONS.
    all_hints=" ".join((name,note,profile)).casefold()
    sacks=scoped and bool(re.search(r"poly[ -]?sacks?|woven sacks?|编织袋",all_hints))
    consumer=bool(re.search(r"jerrycans?|jerry cans?|buckets?|plastic chairs?|"
                            r"household plastic|周转箱|塑料椅|塑料桶",all_hints))
    uv_focus=bool(re.search(
        r"uv[- ]?stabili[sz].{0,45}masterbatch|masterbatch.{0,45}uv[- ]?stabili[sz]|"
        r"\bHALS[- ]?(?:770|944|622|5050)\b",
        all_hints,re.I))
    if sacks:
        examples=["polypropylene woven packaging","woven sacks"]
        supplier_families=["antioxidants","HALS light stabilizers"]
        focus="polypropylene woven packaging (conditional application)"
    elif consumer:
        examples=["moulded containers","outdoor household plastic products"]
        supplier_families=["antioxidants","HALS light stabilizers"]
        focus="moulded containers and outdoor household products (conditional applications)"
    elif uv_focus:
        examples=[]
        supplier_families=["HALS light stabilizers","UV absorbers","antioxidants"]
        focus="potential light-stabilizer masterbatch applications (current purchasing unverified)"
    else:
        examples=[]
        supplier_families=["antioxidants","light stabilizers"]
        focus="relevant polymer processing (application unverified)"
    # Detect group-wide keywords: never attribute to an unverified unit.
    evidence_urls=[]
    read=repository.cursor if repository else conn.execute
    research=read("""SELECT result_json FROM crm_intake_research_jobs
        WHERE customer_id=? AND status='done'
        ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (customer.get("id"),)).fetchone()
    if research:
        try:
            data=json.loads(research["result_json"] or "{}")
            for finding in (data.get("official_findings") or [])[:8]:
                for item in (finding.get("product_matches") or [])[:12]:
                    for evidence in (item.get("evidence") or [])[:2]:
                        u=str(evidence.get("source_url") or "")
                        if u and u not in evidence_urls:evidence_urls.append(u)
        except (TypeError, ValueError, KeyError):
            pass
    group_vertical=("plastics and packaging" if
                    re.search(r"plastics\s*(?:&|and)\s*packaging",profile,re.I)
                    else "")
    if identity["equipment_only"]:
        examples=[]
        supplier_families=[]
        focus="Industrial equipment supply; plastics/masterbatch are served industries, not verified additive use"
    return {
        "version":VERSION,"target_account":name,
        "primary_business":identity["primary_business"],
        "commercial_role":("industry_service_provider_research_first"
                           if identity["equipment_only"] else "ordinary_buyer_assessment"),
        "parent_group":parent.strip() if scoped else "",
        "target_unit":unit.strip() if scoped else "",
        "unit_specific_verified":False if scoped else None,
        "group_vertical":group_vertical,
        "conditional_application_examples":examples,
        "supplier_product_families":supplier_families,
        "focus":focus,
        "official_business_url_hints":evidence_urls[:5],
        "proof_note":("Company's existing intake notes contain unverified product "
          "hints. They are NOT independent proof of the customer's formulation, "
          "exact production materials or purchases. The group website may "
          "describe OTHER subsidiaries. Mention only the target account "
          "and make unverified end-use applications explicitly conditional.")
    }

def quality_errors(subject,body,scope):
    """Advisory only: spelling/keywords cannot establish truth or safety.

    Hard false-attribution checks belong to source-aware business integrity,
    not a regex demanding 'if relevant' or an exact application keyword.
    """
    if not scope or scope.get("version")!=VERSION:return []
    body=str(body or "")
    notes=[]
    unit=str(scope.get("target_unit") or "").strip()
    if unit and re.search(r"\bmasterbatch(?:es)?\b",str(subject or "")+" "+body,re.I) and (
            "masterbatch" not in str(scope.get("focus") or "").lower()):
        notes.append("business_scope_other_group_unit_masterbatch_claim_review")
    examples=scope.get("conditional_application_examples") or []
    if examples and not any(t.casefold() in body.casefold() for t in examples):
        notes.append("business_scope_application_specificity_suggestion")
    # Never insist on exact 'could/may/if applicable' wording. AI/manual
    # semantic review will judge whether a speculative claim is misleading.
    return notes


def draft_errors(conn,row):
    """The business-scope style checker never blocks approval or SMTP.

    Genuine buyer/technical/seller identity false claims continue through
    independent grade, correspondence and compliance safety services.
    """
    return []


def draft_advisories(conn,row):
    try:
        metadata=json.loads(row.get("ai_metadata_json") or "{}")
    except (TypeError,ValueError):
        metadata={}
    if not isinstance(metadata,dict) or not metadata.get("trial_inquiry_only"):
        return []
    record=conn.execute("SELECT * FROM customers WHERE id=?",
                        (row.get("customer_id"),)).fetchone()
    return quality_errors(row.get("subject"),row.get("body_text"),
                          brief(conn,dict(record))) if record else []
