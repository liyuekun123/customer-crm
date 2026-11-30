"""Deterministic first-touch chemical-grade *evidence* confidence v2.

Scores are conservative, auditable strength-of-application evidence; they are
NOT model confidence, probability of purchases, a recipe, or product approval.
Never combines separate first-party pages to prove an exact chemical grade.
Missing first-party product text yields category-level outreach, not a hard
stop. No network, model calls, schema changes, or database writes.
"""
from __future__ import annotations
import json
import re
from urllib.parse import urlparse

VERSION="first_touch_grade_evidence_confidence_v2"
MIN_GRADE_CONFIDENCE=0.82

# These are materially different technical questions, not interchangeable
# keyword lists. More specialized unclassified chemicals fail closed.
_POLYOLEFINS=("polyethylene","polypropylene","polyolefin","hdpe","ldpe",
              "lldpe","pp","pe","ppr","pe100","pe80")
_PVC=("pvc","upvc","cpvc","polyvinyl chloride")
_RUBBER=("rubber","elastomer","sbr","nbr","epdm")
_PRODUCTS=("pipes?","piping","tubing","conduits?","fittings?","films?",
           "sheets?","bottles?","containers?","jerrycans?","buckets?",
           "crates?","chairs?","sacks?","woven bags?","cables?",
           "wire insulation","injection mold(?:ed|ing)?",
           "extrud(?:ed|er|ing|sion)","blow mold(?:ed|ing)?",
           "tire(?:s)?","tyre(?:s)?","retread(?:ing)?",
           "outdoor products?","masterbatch(?:es)?")
_UV_NEED=("outdoor","weather(?:ing|able|proof| resistant)?",
          "sunlight","sun exposure","uv resistant","uv protection",
          "uv stabilized","ultraviolet resistance","solar exposure",
          "lightfastness","long.term sunlight")
_FIRE_NEED=("flame retard(?:ant|ancy)","fire resist(?:ant|ance)?",
            "ul.?94","v.?0","fire safety standard","fire protection",
            "flammability requirement")
_CLARITY=("transparent","clarif(?:ied|ying|ier)?","nucleat(?:ed|ion|ing)",
          "optical clarity","clear polypropylene","clear pp")
_OZONE=("antiozon(?:ant|e)?","ozone resist(?:ance|ant)?",
        "tire(?:s)?","tyre(?:s)?","retread(?:ing)?")

def _one(patterns, text):
    return bool(re.search(r"(?<![a-z0-9])(?:"+ "|".join(patterns)+r")(?![a-z0-9])",
                          str(text or "").lower(),re.I))

def _near(patterns_a,patterns_b,text,*,max_gap=130):
    """Signals must refer to one application, not disparate page sections."""
    raw=str(text or "").lower()
    a=list(re.finditer(r"(?<![a-z0-9])(?:"+"|".join(patterns_a)+r")(?![a-z0-9])",
                       raw,re.I))
    b=list(re.finditer(r"(?<![a-z0-9])(?:"+"|".join(patterns_b)+r")(?![a-z0-9])",
                       raw,re.I))
    return any(max(0,first.start()-second.end(),
                     second.start()-first.end())<=max_gap
               for first in a for second in b)


def _host(url):
    try:return (urlparse(url).hostname or "").lower().removeprefix("www.")
    except (ValueError,TypeError):return ""

def _canonical(url):
    try:
        p=urlparse(str(url or ""))
        return (_host(url),re.sub(r"/+$","",p.path.casefold()) or "/")
    except (ValueError,TypeError):
        return ("","")

def _first_party(url,domain):
    host=_host(url)
    root=str(domain or "").lower().removeprefix("www.")
    return bool(host and root and (host==root or host.endswith("."+root)))

def _source_pages(conn,customer_id,domain,*,repository=None):
    """Only already stored first-party excerpts, never initial user-provided notes."""
    data={}
    read=repository.cursor if repository else conn.execute
    row=read("""SELECT result_json FROM crm_intake_research_jobs
        WHERE customer_id=? AND status='done'
        ORDER BY updated_at DESC,id DESC LIMIT 1""",(customer_id,)).fetchone()
    if row:
        try: result=json.loads(row["result_json"] or "{}")
        except (ValueError,TypeError):result={}
        for finding in (result.get("official_findings") or []):
            for ex in (finding.get("application_page_excerpts") or []):
                url=str(ex.get("source_url") or "")
                raw=str(ex.get("excerpt") or "")[:1200]
                if _first_party(url,domain) and len(raw)>=25:
                    data.setdefault(_canonical(url),[]).append(raw)
    # The legacy website research persisted real page excerpts in the profile,
    # marked separately from the *unverified customer intake* section. Never
    # read general notes, initial claims, or a page from another domain.
    customer=read("SELECT profile_md FROM customers WHERE id=?",
                          (customer_id,)).fetchone()
    profile=str(customer["profile_md"] or "") if customer else ""
    start=profile.find("官网来源摘要（原文截取")
    if start>=0 and "【新客户接入官网研究" in profile[:start]:
        segment=profile[start+len("官网来源摘要（原文截取"):]
        segment=segment.split("\n联系人：",1)[0].split("\n【",1)[0]
        for line in segment.splitlines():
            m=re.match(r"^\s*-\s*(https?://\S+?)\s*[：:]\s*(.+)$",
                       line.strip())
            if not m:continue
            url,raw=m.groups()
            if _first_party(url,domain) and len(raw)>=25:
                data.setdefault(_canonical(url),[]).append(raw[:1200])
    return {key:" ".join(parts) for key,parts in data.items()}

def _family(code,category):
    code=str(code or "").upper().strip()
    cat=str(category or "").lower()
    if code=="3988":return "clarifier"
    if code=="6PPD":return "antiozonant"
    if code.startswith("AO-") or "antioxid" in cat or "抗氧" in cat:
        return "antioxidant"
    if code.startswith("HALS-") or "hals" in cat or "受阻胺" in cat:
        return "hals"
    if code.startswith("UV-") or "uv absorb" in cat or "紫外" in cat:
        return "uv_absorber"
    if code.startswith("FR-") or "flame retard" in cat or "阻燃" in cat:
        return "flame_retardant"
    return "specialized"

_PE=("polyethylene","high density polyethylene","low density polyethylene",
     "linear low density polyethylene","hdpe","ldpe","lldpe","pe100","pe80","pe")
_PP=("polypropylene","pp","ppr")
def _matched_material_patterns(terms,family):
    """Bind signals to a resin plausible for this particular grade family."""
    src=" ".join(str(t or "") for t in terms or []).casefold()
    if family in ("antioxidant","hals","clarifier"):
        if _one(_PE,src):return _PE
        if _one(_PP,src):return _PP
        if _one(("polyolefin","polyolefins"),src):return _PE+_PP
    if family=="antiozonant" and _one(_RUBBER,src):return _RUBBER
    if _one(_PVC,src):return _PVC
    if _one(_PE,src):return _PE
    if _one(_PP,src):return _PP
    if _one(_RUBBER,src):return _RUBBER
    if _one(("polyolefin","polyolefins"),src):return _PE+_PP
    return ()


def judge(code,category,source_url,matched_terms,page_text):
    """Return separate technical gate and evidence strength for ONE page."""
    family=_family(code,category)
    # Product matches are relevant for discovery; the grade gate needs *more*.
    words=" ".join(str(t or "") for t in matched_terms or [])
    evidence=str(page_text or "")
    relevant=evidence or words
    material_patterns=_matched_material_patterns(matched_terms,family)
    resin=bool(material_patterns and _one(material_patterns,relevant))
    product=_one(_PRODUCTS,evidence)
    resin_near_product=bool(material_patterns and
        _near(material_patterns,_PRODUCTS,evidence,max_gap=115))
    exact=bool(re.search(r"(?<![A-Za-z0-9])"+re.escape(str(code or ""))+
                         r"(?![A-Za-z0-9])",evidence,re.I))
    uv_need=bool(material_patterns and
        _near(_UV_NEED,material_patterns,evidence,max_gap=135) and
        _near(_UV_NEED,_PRODUCTS,evidence,max_gap=130))
    fire_need=bool(material_patterns and
        _near(_FIRE_NEED,material_patterns,evidence,max_gap=155) and
        _near(_FIRE_NEED,_PRODUCTS,evidence,max_gap=150))
    clarity_need=bool(material_patterns and
        _near(_CLARITY,material_patterns,evidence,max_gap=130) and
        _near(_CLARITY,_PRODUCTS,evidence,max_gap=130))
    ozone_need=bool(material_patterns and
        _near(_OZONE,material_patterns,evidence,max_gap=150) and
        _near(_OZONE,_PRODUCTS,evidence,max_gap=150))
    is_polyolefin=bool(material_patterns and material_patterns not in
                       (_PVC,_RUBBER))
    is_pp=material_patterns==_PP
    is_rubber=material_patterns==_RUBBER
    # Structural conditions are mandatory. An AI's 0.95 cannot make up
    # for indoor PVC conduit with no outdoor/UV requirement.
    if family=="antioxidant":
        technical=bool(is_polyolefin and resin_near_product)
        why="polyolefin_resin_plus_product" if technical else "needs_polyolefin_and_product"
    elif family in ("uv_absorber","hals"):
        technical=bool(resin and resin_near_product and uv_need)
        why="resin_product_and_uv_exposure" if technical else "missing_product_or_uv_exposure"
        if family=="hals" and not is_polyolefin:
            technical=False;why="hals_polyolefin_application_unproven"
    elif family=="flame_retardant":
        technical=bool(resin and resin_near_product and fire_need)
        why="material_product_fire_requirement" if technical else "missing_explicit_fire_requirement"
    elif family=="clarifier":
        technical=bool(is_pp and resin_near_product and clarity_need)
        why="pp_product_and_clarity" if technical else "needs_pp_product_and_clarity"
    elif family=="antiozonant":
        technical=bool(is_rubber and resin_near_product and ozone_need)
        why="rubber_tire_ozone_application" if technical else "needs_rubber_tire_application"
    else:
        technical=False;why="grade_requires_specific_technical_mapping"
    # Confidence is only evidence completeness; never probability of buying.
    score=round(min(0.99,0.30+
        (0.20 if resin else 0)+
        (0.16 if product else 0)+
        (0.21 if technical else 0)+
        (0.10 if exact else 0)),2)
    if not evidence:
        score=min(score,0.53)
    qualified=technical and score>=MIN_GRADE_CONFIDENCE and bool(evidence)
    return {"code":str(code or "").upper(),"family":family,
        "confidence":score,"allowed":qualified,
        "level":"specific_grade" if qualified else "category_only",
        "reason":why if evidence else "no_official_product_page_excerpt",
        "signals":{"resin":resin,"product":product,
                   "resin_product_same_context":resin_near_product,
                   "uv_environment":uv_need,"fire_requirement":fire_need,
                   "clarity_requirement":clarity_need,
                   "rubber_ozone_context":ozone_need,
                   "exact_grade_on_page":exact},
        "source_url":source_url,"version":VERSION,
        "buyer_purchase_confirmed":False}

def evaluate(conn,customer_id,domain,offers,*,repository=None):
    """Never treat a match grade or catalog entry as proof of chemistry fit."""
    pages=_source_pages(conn,customer_id,domain,repository=repository)
    read=repository.cursor if repository else conn.execute
    catalog={str(r["product_code"]).upper():r["category"] for r in
             read("SELECT product_code,category FROM discovery_products WHERE is_active=1")}
    decisions=[]
    for offer in offers or []:
        code=str(offer.get("code") or "").upper().strip()
        url=str(offer.get("source_url") or "")
        if not code or code not in catalog or not _first_party(url,domain):
            continue
        doc=pages.get(_canonical(url),"")
        decision=judge(code,catalog[code],url,offer.get("application_terms"),doc)
        decisions.append(decision)
    return decisions

_DIRECT_ROLES=frozenset({
    "采购","采购部","采购经理","研发","技术","技术开发","R&D",
    "procurement","purchasing","sourcing","technical","engineering",
    "老板","owner","managing director",
})

def verified_recipient_for_grades(role_class,role=""):
    """A sales/export or public mailbox is a referral channel, not buyer proof."""
    primary=" ".join(str(role_class or "").casefold().split())
    secondary=" ".join(str(role or "").casefold().split())
    if primary in {v.casefold() for v in _DIRECT_ROLES}:
        # Conflicting verified job titles fail closed for exact-grade pitches.
        # A person identified as export/sales is still a referral gateway.
        return not bool(re.search(r"\b(?:sales|export|marketing)\b",
                                  secondary,re.I))
    # Role_class is authoritative; do not upgrade a known sales role via a
    # free-text "sales and purchasing" title.
    if primary and primary not in ("none","other","其他","unknown"):
        return False
    return bool(re.search(
        r"\b(procurement|purchasing|sourcing|r.?d|technical buyer)\b",
        secondary,re.I))

def allowed_codes(decisions):
    return {x["code"] for x in decisions if x.get("allowed")}

