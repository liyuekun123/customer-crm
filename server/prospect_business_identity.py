"""Separate a prospect's own business from industries served by its equipment.

This is evidence classification for research and advisory seller-side ranking,
not an email-approval, SMTP, catalogue or literal-keyword gate.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

VERSION = "prospect-business-identity-v1"
EQUIPMENT_TYPE = "industrial_equipment_supplier"
_EQUIPMENT_CUES = (
    "vacuum conveyor", "vacuum conveying", "vacuum transfer",
    "vacuum lifter", "material handling equipment", "handling system",
    "industrial manipulator", "pneumatic balancer", "weighing equipment",
    "check weigher", "checkweigher", "x-ray inspection", "metal detector",
    "loss-in-weight feeder", "loss-in-weight fedder", "industrial equipment",
    "industrial supplier", "lift systems", "inspection products",
    "filling machine", "vacuum pump",
)
_CHEMICAL_CHANNEL = (
    r"\b(?:distribut|trading|supply|supplies|supplier|sale|sales)\w*\s+"
    r"(?:of\s+)?(?:polymer|plastic|chemical|specialty)?\s*"
    r"(?:additives?|antioxidants?|stabilizers?|chemical raw materials)\b",
    r"\b(?:chemical|polymer|plastic)\s+(?:raw materials?\s+)?"
    r"(?:distributor|trader|supplier)\b",
)
_OWN_DOWNSTREAM = (
    r"\b(?:we\s+)?(?:manufacture|manufactures|manufacturing|produce|produces|"
    r"production of|maker of|manufacturer of)\s+(?:[\w-]+\s+){0,5}"
    r"(?:master\s*batch(?:es)?|plastic compounds?|polymer compounds?)\b",
    r"\b(?:master\s*batch(?:es)?|plastic compounds?|polymer compounds?)\s+"
    r"(?:manufacturer|producer|production|maker)\b",
)
_INDUSTRY_PATH = re.compile(
    r"/(?:industr(?:y|ies)|applications?|end-uses?|sectors?|markets?|served-industries)(?:/|$)",
    re.I,
)


def _clean(value):
    return " ".join(str(value or "").casefold().split())


def has_own_downstream(text):
    value = _clean(text)
    return any(re.search(pattern, value) for pattern in _OWN_DOWNSTREAM)


def has_chemical_channel(text):
    value = _clean(text)
    return any(re.search(pattern, value) for pattern in _CHEMICAL_CHANNEL)


def equipment_cues(text):
    value = _clean(text)
    return [cue for cue in _EQUIPMENT_CUES if cue in value]


def is_equipment_only(text):
    cues = equipment_cues(text)
    return (len(cues) >= 2 and not has_own_downstream(text)
            and not has_chemical_channel(text))


def _industry_page(page):
    url = str(page.get("url") or page.get("source_url") or "")
    kind = str(page.get("page_type") or "").casefold()
    return bool(kind in {"applications", "industries", "sector", "market"}
                or _INDUSTRY_PATH.search(urlparse(url).path))


def classify_pages(pages):
    """Only own product/company pages can establish a producer identity."""
    primary = [p for p in pages if isinstance(p, dict) and not _industry_page(p)]
    sector = [p for p in pages if isinstance(p, dict) and _industry_page(p)]
    owned_text = " ".join(str(p.get("text") or "") for p in primary)
    sector_text = " ".join(str(p.get("text") or "") for p in sector)
    owned_cues = equipment_cues(owned_text)
    equipment = (len(owned_cues) >= 2 and not has_own_downstream(owned_text)
                 and not has_chemical_channel(owned_text))
    served = []
    for term in ("masterbatch", "plastics", "rubber", "coatings", "packaging"):
        if term in _clean(sector_text) or any(
                term in _clean(urlparse(str(p.get("url") or "")).path)
                for p in sector):
            served.append(term)
    source = next((
        {"source_url": str(p.get("url") or ""), "page_type": p.get("page_type")}
        for p in primary if len(equipment_cues(p.get("text"))) >= 2
    ), None)
    product_downstream = any(
        (str(p.get("page_type") or "").casefold() == "products"
         and any(term in _clean(p.get("text")) for term in
                 ("masterbatch products", "masterbatches range",
                  "compounding products", "polymer compounds")))
        for p in primary
    )
    return {
        "version": VERSION,
        "primary_business": EQUIPMENT_TYPE if equipment else None,
        "served_industries": served,
        "chemical_distribution_confirmed": has_chemical_channel(owned_text),
        "own_downstream_confirmed": has_own_downstream(owned_text),
        "own_downstream_product_page": product_downstream,
        "equipment_cues": owned_cues[:8],
        "primary_evidence": source,
    }


def customer_role(conn, customer_id, customer=None,*,repository=None):
    """Conservatively interpret previously saved same-company evidence."""
    read=repository.cursor if repository else conn.execute
    if customer is None:
        cursor = read(
            "SELECT * FROM customers WHERE id=?", (customer_id,)
        )
        row = cursor.fetchone() if cursor is not None else None
        customer = dict(row) if row else {}
    else:
        customer = dict(customer)
    if not customer:
        return {"primary_business": None, "equipment_only": False}
    # The old report contains incorrect machine-type labels and grade
    # suggestions. Require descriptions of actual machines instead.
    own_text = " ".join(str(customer.get(k) or "") for k in (
        "name", "notes", "profile_md", "customer_type"
    ))
    cursor = read(
        """SELECT result_json FROM crm_intake_research_jobs
           WHERE customer_id=? AND status='done'
           ORDER BY updated_at DESC,id DESC LIMIT 1""",
        (customer_id,),
    )
    row = cursor.fetchone() if cursor is not None else None
    findings = []
    if row:
        try:
            findings = (json.loads(row["result_json"] or "{}")
                        .get("official_findings") or [])
        except (ValueError, TypeError, AttributeError):
            findings = []
    for finding in findings[:5]:
        if not isinstance(finding, dict):
            continue
        for excerpt in (finding.get("application_page_excerpts") or [])[:5]:
            if isinstance(excerpt, dict):
                own_text += " " + str(excerpt.get("excerpt") or "")
    explicit_equipment = any(
        isinstance(f, dict) and f.get("company_type") == EQUIPMENT_TYPE
        for f in findings
    )
    equipped = explicit_equipment or is_equipment_only(own_text)
    chemical = has_chemical_channel(own_text)
    downstream = has_own_downstream(own_text)
    return {
        "version": VERSION,
        "primary_business": EQUIPMENT_TYPE if equipped and not (chemical or downstream) else None,
        "equipment_only": bool(equipped and not (chemical or downstream)),
        "chemical_distribution_confirmed": chemical,
        "own_downstream_confirmed": downstream,
        "equipment_cues": equipment_cues(own_text)[:8],
    }
