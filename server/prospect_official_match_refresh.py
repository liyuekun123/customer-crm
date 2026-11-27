"""Evidence-checked, idempotent product-match refresh from researched OFFICIAL pages.

Never infer a grade from industry/application context, snippet, or an AI guess.
Only promote the existing deterministic matcher when its actual exact terms
occur on a fetched page of the candidate's own domain.
"""
from __future__ import annotations
import json
from urllib.parse import urlparse

from db import IdGen
import prospect_discovery_run_service as RUN
import prospect_exact_grade_evidence as EXACT


def _hostname(url):
    try:return (urlparse(str(url or "")).hostname or "").lower().removeprefix("www.")
    except ValueError:return ""


def _official(url, domain):
    try: parsed=urlparse(str(url or ""))
    except ValueError: return False
    host=_hostname(url)
    root=str(domain or "").lower().removeprefix("www.")
    return bool(
        parsed.scheme in {"http","https"} and host and root
        and (host==root or host.endswith("."+root))
    )


def refresh(conn, candidate_id, research, *, allowed_product_codes):
    row=conn.execute(
        "SELECT domain,website,discovery_status,crm_customer_id FROM prospect_candidates WHERE id=?",
        (candidate_id,),
    ).fetchone()
    if not row or row["discovery_status"] in {"rejected","promoted_to_crm"} or row["crm_customer_id"]:
        return {"created_matches":0,"saved_evidence":0,"skipped":"candidate_terminal"}
    domain=row["domain"] or _hostname(row["website"])
    pages={p.get("url"):str(p.get("text") or "") for p in research.get("pages") or []
           if _official(p.get("url"),domain)}
    allowed={str(code) for code in allowed_product_codes}
    matches=IdGen(conn,"prospect_product_matches","PMT")
    evidence=IdGen(conn,"prospect_evidence","PEV")
    changed=0
    saved=0
    for m in research.get("matches") or []:
        code=str(m.get("product_code") or "")
        if code not in allowed or not RUN._is_specific_product_match(m):
            continue
        hits=[]
        for hit in m.get("evidence") or []:
            uri=hit.get("source_url")
            text=pages.get(uri,"")
            terms=[str(t).strip() for t in hit.get("matched_terms") or [] if str(t).strip()]
            if not text or not terms or not any(t.lower() in text.lower() for t in terms):
                continue
            if not EXACT.explicit_grade_in_text(text,code):
                # Category/application keywords do not establish a grade.
                continue
            if hit.get("match_type") != m.get("match_type"):
                # Do not label a website's medium evidence as "strong" just
                # because a stronger match appeared on an untrusted page.
                continue
            hits.append(hit)
        if not hits:
            continue
        supported=dict(m,evidence_count=len(hits),evidence=hits)
        if RUN._upsert_existing_match(conn,matches,candidate_id,supported):
            changed+=1
        for hit in hits:
            if RUN._insert_evidence_once(
                conn,evidence,candidate_id=candidate_id,product_code=code,
                evidence_type="website_product_match",
                source_url=hit["source_url"],source_title=hit.get("page_type"),
                raw_text=json.dumps({
                    "reason":hit.get("reason") or m.get("reason") or "",
                    "matched_terms":hit.get("matched_terms") or [],
                    "match_type":m.get("match_type"),
                    "origin":"official_refresh_no_purchase_claim",
                },ensure_ascii=False),
                confidence=0.90 if m.get("match_type")=="strong" else 0.75,
                metadata={"refreshed_from_official_page":True},
                provenance="contact_research_official_match_v1",
            ):
                saved+=1
    return {"created_or_upgraded_matches":changed,"saved_evidence":saved,
            "official_pages_examined":len(pages),"no_purchase_inference":True}
