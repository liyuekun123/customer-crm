"""V3-07 read-only source-bound product evidence and seller offer ranking."""
from __future__ import annotations
import json
from urllib.parse import urlparse
import prospect_discovery_service as DISCOVERY
import prospect_exact_grade_evidence as EXACT
from prospect_score_repository import ProspectScoreRepository

VERSION="prospect-product-readiness-v3"
EXCLUDED_SECTIONS={"career","careers","jobs","login","newsletter","news"}

# Stable structured block reason codes shared by promotion_guard and category
# review gates so wording adjustments never re-create a silent deadlock.
BLOCK_CANDIDATE_REJECTED = "candidate_rejected"
BLOCK_CANDIDATE_ON_HOLD = "candidate_on_hold"
BLOCK_COUNTRY_MISMATCH = "country_mismatch"
BLOCK_COUNTRY_TARGET_CONFLICT = "country_target_conflict"
BLOCK_DUPLICATE_CRM_CUSTOMER = "duplicate_crm_customer"
BLOCK_MISSING_SOURCE_EVIDENCE = "missing_source_evidence"
BLOCK_AI_NONBUYER_VERDICT = "ai_nonbuyer_verdict"
BLOCK_MISSING_PRODUCT_OR_CATEGORY_EVIDENCE = "missing_product_or_category_evidence"
BLOCK_INVALID_AMBIGUOUS_GRADE = "invalid_ambiguous_grade"
BLOCK_PLATFORM_DIRECTORY_IDENTITY = "platform_directory_identity"
BLOCK_SUSPICIOUS_COMPANY_IDENTITY = "suspicious_company_identity"

LEGACY_CATEGORY_GAP_MESSAGES = frozenset({
    "缺少产品匹配证据",
    "缺少具体产品匹配或已核实的官网业务类别证据",
})
LEGACY_HOLD_MESSAGES = frozenset({
    "候选处于暂缓状态，请先恢复审核状态",
})

def host(raw):
    try:
        v=str(raw or "").strip()
        return (urlparse(v if "://" in v else "https://"+v).hostname or "").lower().removeprefix("www.")
    except ValueError:return ""

def obj(raw):
    try:
        x=json.loads(raw or "{}")
        return x if isinstance(x,dict) else {}
    except (TypeError,ValueError):return {}

def original_pages(conn,candidate,*,repository=None):
    domain=host(candidate.get("domain") or candidate.get("website"))
    if not domain:return []
    rows=[];seen=set()
    repo=repository or ProspectScoreRepository(conn,dialect="sqlite")
    for raw in repo.rows("original_pages",candidate["id"]):
        row=dict(raw);url=str(row["source_url"] or "");text=" ".join(str(row["raw_text"] or "").split())
        if not url.startswith(("https://","http://")) or host(url)!=domain:continue
        if set(urlparse(url).path.lower().split("/")) & EXCLUDED_SECTIONS:continue
        if not text or text.startswith(("{","[")):continue
        if row.get("provenance")=="cross_domain_identity_quarantined":continue
        if url in seen:continue
        seen.add(url);row["text"]=text;rows.append(row)
    return rows

def grade_profile(conn,candidate,*,pages=None,repository=None):
    repo=repository or ProspectScoreRepository(conn,dialect="sqlite")
    pages=original_pages(conn,candidate,repository=repo) if pages is None else pages
    matches=repo.matches(candidate["id"])
    listings=[]
    for m in matches:
        if m["match_type"] not in {"strong","medium"}:continue
        code=str(m["product_code"] or "").upper()
        product=repo.row("active_code",code)
        if not product:continue
        product=dict(product)
        for page in pages:
            hit=DISCOVERY.match_product(product,page["text"])
            if hit and hit.match_type=="negative":continue
            literal=EXACT.explicit_grade_in_text(page["text"],code)
            if code in DISCOVERY.AMBIGUOUS_EXACT_CONTEXT:literal=False
            if not (literal or (hit and hit.match_type=="strong")):continue
            listings.append({"product_code":m["product_code"],"source_url":page["source_url"],"evidence_id":page["id"],
                             "scope":"official_listing_not_purchase","purchase_proof":False})
            break
    return {"version":VERSION,"official_site_page_count":len(pages),"stored_product_match_count":len(matches),
            "explicit_official_grade_codes":sorted({x["product_code"] for x in listings}),
            "explicit_grade_verified":bool(listings),"category_only_match_count":len(matches)-len(listings),
            "official_grade_evidence":listings,"current_purchase_proven":False}

def semantic_verdict(conn,candidate,pages=None,*,repository=None):
    """Latest independently source-bound existing AI verdict, no provider calls."""
    repo=repository or ProspectScoreRepository(conn,dialect="sqlite")
    pages=original_pages(conn,candidate,repository=repo) if pages is None else pages
    row=repo.row("semantic_verdict",candidate["id"])
    if not row:return None
    verdict=obj(row["raw_text"])
    decision=verdict.get("decision")
    if not ((decision=="relevant_buyer" and verdict.get("auto_relevant") is True) or (decision=="nonbuyer" and verdict.get("auto_nonbuyer") is True)):return None
    out=[]
    for ref in verdict.get("evidence_refs") or []:
        if not isinstance(ref,dict):continue
        excerpt=" ".join(str(ref.get("excerpt") or "").split())
        if len(excerpt)<8:continue
        for page in pages:
            if page["source_url"]==ref.get("source_url") and excerpt.casefold() in page["text"].casefold():
                out.append({"category":"AI-reviewed polymer buyer application","source_url":page["source_url"],
                    "excerpt":excerpt[:280],"evidence_id":page["id"],"provider_verdict_id":row["id"],
                    "provider_audit_id":obj(row["metadata_json"]).get("provider_audit_id"),
                    "evidence_tier":"source_bound_semantic_review","sku_proof":False,"purchase_proof":False,
                    "additive_usage_proven":False,"human_review_only":False})
                break
    return {"decision":decision,"refs":out[:4],"verdict_id":row["id"]} if out else None

def semantic_category_evidence(conn,candidate,pages=None,*,repository=None):
    if candidate.get("buyer_fit") not in {"target_buyer","distributor_buyer"}:return []
    verdict=semantic_verdict(conn,candidate,pages,repository=repository)
    return verdict["refs"] if verdict and verdict["decision"]=="relevant_buyer" else []

def is_category_only_hold(candidate):
    # Do not release a mixed-cause hold, explicit refusal, identity conflict,
    # unrelated or unknown reason. Both old and current product-gap wording
    # have been emitted by the same existing Provider triage service.
    if candidate.get("discovery_status")!="on_hold" or candidate.get("contact_research_outcome")!="relevant_gateway_guard_blocked":
        return False
    text=str(candidate.get("hold_reason") or "")
    marker="Promotion Guard 尚未满足："
    if marker not in text:return False
    reason,_,tail=text.split(marker,1)[1].partition("。")
    if tail.strip() not in {"","转 30 天低频复核。"}:return False
    reason=reason.strip()
    return reason in LEGACY_CATEGORY_GAP_MESSAGES

NON_HUMAN_RELEASE_ACTORS = frozenset({"agent", "daily_acquisition", "worker", "system", "auto", ""})


def research_only_admission(conn,customer_id,*,repository=None):
    row=repository.product_research_snapshot(customer_id) if repository else conn.execute("SELECT snapshot_json FROM crm_prospect_research_snapshots WHERE customer_id=?",(customer_id,)).fetchone()
    if row:
        admission = obj(row["snapshot_json"]).get("product_admission_v3") or {}
        if admission.get("research_only") is True:
            release = admission.get("commercial_review_release") or {}
            released_by = str(release.get("released_by") or "").strip().lower()
            if release.get("released") is True and released_by and released_by not in NON_HUMAN_RELEASE_ACTORS:
                return False
            return True
    customer=repository.first_touch_customer(customer_id) if repository else conn.execute("SELECT notes FROM customers WHERE id=?",(customer_id,)).fetchone()
    return bool(customer and str(customer["notes"] or "").startswith("Prospect Discovery 官网类别证据入库（继续背调）；"))

def offer_context(conn,candidate,*,repository=None,catalogue_repository=None):
    """Full actual supply range; ranking advice is never a hard shortlist."""
    import luoke_business_context as LBC
    import prospect_purchase_application_evidence as HPE
    pages=original_pages(conn,candidate,repository=repository)
    grades=grade_profile(conn,candidate,pages=pages,repository=repository)
    catalogue=LBC.allowed_products(conn,repository=catalogue_repository)
    active={str(x["product_code"]).upper():dict(x) for x in (repository.active_products() if repository else conn.execute("SELECT * FROM discovery_products WHERE is_active=1"))}
    app=HPE._app_profile(conn,candidate,[{"url":p["source_url"],"text":p["text"]} for p in pages],repository=repository)
    ranked=[]
    grade_codes={x.upper() for x in grades["explicit_official_grade_codes"]}
    for product in catalogue:
        code=str(product.get("code") or "")
        config=active.get(code.upper()) or next((active[str(a).upper()] for a in product.get("aliases") or [] if str(a).upper() in active),None);best=None
        if config:
            for page in pages:
                hit=DISCOVERY.match_product(config,page["text"])
                if hit and hit.match_type in {"strong","medium"}:
                    item=(int(hit.match_score),page["id"],page["source_url"],hit.reason)
                    if best is None or item[0]>best[0]:best=item
        ranked.append({"code":code,"score":best[0] if best else 0,"evidence_id":best[1] if best else None,
                       "source_url":best[2] if best else None,"reason":best[3] if best else "catalogue option; fit not established",
                       "scope":"official_listing_not_purchase" if code.upper() in grade_codes else "possible_offer_not_purchase",
                       "purchase_proof":False})
    ranked.sort(key=lambda r:(-r["score"],r["code"]))
    trade=HPE._purchase_profile(conn,candidate,{},[],repository=repository)
    historical=[x for x in trade["items"] if x.get("level") in {"P2","P3"}
                and x.get("relation") in {"buyer","importer","consignee","buyer_importer"} and x.get("source_url") and x.get("shipment_date")]
    historical=[{**x,"claim_scope":"historical_recorded_buyer_relation_not_current_purchase"} for x in historical]
    return {"version":VERSION,"sellable_catalogue":[{"code":p["code"],"name":p.get("name"),"category":p.get("category"),
                "aliases":list(p.get("aliases") or [])[:8],"applications":str(p.get("applications") or "")[:260]} for p in catalogue],
            "ranking":ranked,"application":{"resins":app["resins"],"applications":app["applications"],
                "category_hypotheses":app["category_hypotheses"],"official_excerpts":app["official_excerpts"]},
            "official_grade_evidence":grades["official_grade_evidence"],"historical_trade_records":historical,
            "current_purchase_proven":False,"advisory_only":True,"send_permission":"none"}
