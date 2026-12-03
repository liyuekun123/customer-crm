"""Cross-category catalogue-backed seller-side offer suggestions.

Scores Lanjing's active discovery/catalogue metadata against the buyer's
existing category and application clues. This is a RECOMMENDATION, not a
buyer-grade purchase claim, technical suitability certificate or send gate.

No customer-origin whitelist, PE-only special case, hard-coded grade list,
website parsing dependency or fixed requested SKU count.
"""
from __future__ import annotations

import json
import re
from collections import Counter
import luoke_business_context as LBC

VERSION="seller-portfolio-general-app-fit-v2"

FAMILY_TERMS={
    "uv":("uv absorber","uv absorbers","ultraviolet absorber","紫外线吸收剂"),
    "hals":("hals","light stabilizer","light stabilization","光稳定剂","抗紫外线"),
    "antioxidant":("antioxidant","antioxidants","thermal stabilizer","抗氧剂","抗氧化"),
    "flame_retardant":("flame retardant","flame retardants","fire retardant","阻燃","无卤阻燃"),
    "rubber":("rubber antidegradant","rubber antioxidant","antiozonant","橡胶防老","轮胎翻新"),
    "brightener":("optical brightener","optical brightening","荧光增白"),
}
APPLICATION_ALIASES={
    "polyethylene":("polyolefin","polyethylene","pe film"),
    "polypropylene":("polyolefin","polypropylene","pp"),
    "polymer film":("film","film manufacturer","polyethylene film"),
    "plastic bags":("film","film manufacturer","packaging"),
    "masterbatch":("masterbatch","masterbatch manufacturer"),
    "compound":("polymer compounding","compound manufacturer","plastic compounder"),
    "engineering plastics":("engineering plastics","engineering plastics compounder"),
    "rubber":("rubber","rubber compound manufacturer"),
    "tire":("tire rubber","tire retreading compound manufacturer"),
    "wire and cable":("wire and cable","cable compound manufacturer"),
    "coatings":("coatings","coating manufacturer"),
}
# Category mappings only. Individual grade ranking comes from discovery metadata.
def _family(category):
    c=str(category or "").casefold()
    if "紫外线" in c or "uv absorb" in c:return "uv"
    if "受阻胺" in c or "hals" in c or "light stabiliz" in c:return "hals"
    if "抗氧" in c or "antioxidant" in c:return "antioxidant"
    if "阻燃" in c or "flame retard" in c:return "flame_retardant"
    if "橡胶" in c or "rubber" in c:return "rubber"
    if "荧光增白" in c or "optical bright" in c:return "brightener"
    return ""

def _json_array(raw):
    try:
        values=json.loads(raw or "[]") if isinstance(raw,str) else raw
    except (TypeError,ValueError):
        return []
    return [str(x).casefold().strip() for x in values if isinstance(x,str) and x.strip()] if isinstance(values,list) else []

def _has_phrase(blob,phrase):
    key=str(phrase or "").casefold().strip()
    if not key:return False
    if re.fullmatch(r"[a-z0-9]{2,3}",key):
        return bool(re.search(r"(?<![a-z0-9])"+re.escape(key)+r"(?![a-z0-9])",blob))
    return key in blob

def _context(conn,customer_id,*,repository=None):
    read=repository.cursor if repository else conn.execute
    try:
        cursor=read(
            "SELECT name,customer_type,notes,profile_md FROM customers WHERE id=?",
            (customer_id,))
        customer=cursor.fetchone() if cursor is not None else None
    except Exception:
        if repository is not None:raise
        return None
    if not customer:return None
    narrative=" ".join(str(customer[x] or "") for x in (
        "name","customer_type","notes","profile_md")).casefold()[:26000]
    nomination=[]
    try:
        rows=read(
            "SELECT products_json FROM crm_customer_intake WHERE customer_id=? "
            "ORDER BY created_at DESC LIMIT 8",(customer_id,)).fetchall()
        for row in rows:
            nomination.extend(_json_array(row["products_json"]))
    except Exception:
        if repository is not None:raise
        pass  # Imported/researched customers may have no intake row.
    first_party=[]
    try:
        rows=read(
            "SELECT result_json FROM crm_intake_research_jobs WHERE customer_id=? "
            "AND status='done' ORDER BY updated_at DESC LIMIT 2",
            (customer_id,)).fetchall()
        for row in rows:
            data=json.loads(row["result_json"] or "{}")
            for finding in data.get("official_findings") or []:
                if isinstance(finding,dict):
                    for phrase in finding.get("application_page_excerpts") or []:
                        if isinstance(phrase,dict):
                            first_party.append(str(phrase.get("excerpt") or "")[:650])
    except Exception:
        if repository is not None:raise
        pass  # Research parse/timeout is never a catalog offer blocker.
    return narrative, " ".join(nomination), " ".join(first_party).casefold()[:5500]

def _ranked(conn,customer_id,limit=3,*,repository=None):
    read=repository.cursor if repository else conn.execute
    import prospect_business_identity as BUSINESS
    # Advisory ranking only; the genuine supplier catalogue remains complete.
    if BUSINESS.customer_role(conn,customer_id,repository=repository)["equipment_only"]:
        return []
    context=_context(conn,customer_id,repository=repository)
    if context is None:return []
    narrative,nominations,official=context
    blob=" ".join((narrative,nominations,official))
    family_scores=Counter()
    for family,terms in FAMILY_TERMS.items():
        for term in terms:
            if _has_phrase(nominations,term):
                family_scores[family]+=8
            elif _has_phrase(narrative+" "+official,term):
                family_scores[family]+=4
    # UV protection is a family lead, not evidence for a particular
    # UV absorber grade. When unspecified "UV" appears in strong nearby
    # additives context, let UV and HALS compete on the seller side.
    if re.search(r"(?<![a-z])uv(?![a-z])",blob) and re.search(
        r"(?:additive|stabiliz|absorber|抗紫外|助剂)",blob):
        family_scores["uv"]+=3
        family_scores["hals"]+=2
    # Exact owner/card/catalogue grade names are legitimate category
    # suggestions even if nobody wrote the English family word "antioxidant".
    # They do not prove actual buyer purchases or verified technical fit.
    try:
        for item in LBC.allowed_products(conn,repository=repository):
            code=str(item.get("code") or "").upper()
            family=_family(item.get("category"))
            if family and code and (_has_phrase(nominations,code)
                                     or _has_phrase(narrative,code)):
                family_scores[family]+=10
    except Exception:
        if repository is not None:raise
        pass
    # Context absent or solely a generic resin: do not invent a reason to
    # promote one chemical family over another.
    if not family_scores:return []
    normalized=blob
    for cue,other in APPLICATION_ALIASES.items():
        if _has_phrase(blob,cue):
            normalized+=" "+" ".join(other)
    available=LBC.allowed_products(conn,repository=repository)
    valid=LBC._product_index(available)
    if not valid:return []
    snapshot={str(x["code"]).upper():dict(x) for x in available}
    candidates={}
    try:
        discovery=read(
            "SELECT product_code,category,application_keywords_json,"
            "buyer_type_keywords_json,negative_keywords_json "
            "FROM discovery_products WHERE is_active=1").fetchall()
    except Exception:
        if repository is not None:raise
        discovery=[]
    for row in discovery:
        public=str(row["product_code"] or "").upper()
        canonical=valid.get(public)
        if not canonical or canonical not in snapshot:continue
        family=_family(row["category"] or snapshot[canonical].get("category"))
        category_strength=family_scores.get(family,0)
        if category_strength<=0:continue
        positive=_json_array(row["application_keywords_json"])
        buyer=_json_array(row["buyer_type_keywords_json"])
        negatives=_json_array(row["negative_keywords_json"])
        if any(_has_phrase(blob,word) for word in negatives):continue
        matches=[v for v in positive if _has_phrase(normalized,v)]
        role_matches=[v for v in buyer if _has_phrase(normalized,v)]
        named=_has_phrase(nominations,public) or _has_phrase(narrative,public)
        # At least one real business/app match, or explicit owner-grade
        # nomination. Category-alone is insufficient for model-grade claims
        # about technical suitability but may establish a tentative offer.
        score=category_strength+min(len(matches),4)*3+min(len(role_matches),2)*2
        if named:score+=8
        if score<4:continue
        key=canonical
        candidate={
            "code":canonical,"public_grade":public,
            "category":snapshot[canonical].get("category"),
            "basis":VERSION,
            "buyer_purchase_confirmed":False,
            "buyer_grade_usage_confirmed":False,
            "technical_fit_confirmed":False,
            "source":"current_lanjing_catalogue_and_existing_customer_category",
            "matched_applications":matches[:4],
            "matched_business_types":role_matches[:2],
            "score":score,"family":family,
        }
        if key not in candidates or score>candidates[key]["score"]:
            candidates[key]=candidate
    ordered=sorted(candidates.values(),
                   key=lambda r:(-r["score"],r["family"],r["public_grade"]))
    selected=[];by_family=Counter()
    for option in ordered:
        if by_family[option["family"]]>=2:continue
        selected.append(option)
        by_family[option["family"]]+=1
        if len(selected)>=max(1,min(int(limit),5)):break
    return selected

def offer_codes(conn,customer_id):
    return [x["public_grade"] for x in _ranked(conn,customer_id)]

def provider_options(conn,customer_id,seller_catalog,*,repository=None):
    return [{k:v for k,v in x.items() if k!="score"} for x in
            _ranked(conn,customer_id,repository=repository) if x["code"] in seller_catalog]
