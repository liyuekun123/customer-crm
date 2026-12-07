"""Production category-business review, separate from legacy AQ-02C pilots.

All results are advisory until a human signs the locked, evidence-hashed
review. A product category is not proof of specific SKU purchasing.
"""
from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlparse

import prospect_category_fit_service as FIT
import prospect_category_promotion_service as LEGACY
import prospect_identity_risk as IDENTITY
import qg03_development_readiness as READY
from prospect_category_promotion_service import eligible_contact
from prospect_category_promotion_service import REQUIRED_CONFIRMATION
from prospect_promotion_repository import PromotionRepository

VERSION="category-human-production-v2-localized"
# First-party evidence may be published in the buyer's native language.
# Only narrowly identified chemical categories are added: a generic word
# such as "additivi" or "masterbatch" never proves antioxidant/UV demand.
SUPPORTED={
    **FIT.PATTERNS,
    "Antioxidant":FIT.PATTERNS["Antioxidant"]+
        r"|\bantiossidant[ei]\b|\bantioxydants?\b|\bantioksidan(?:lar)?\b",
    "UV Stabilization":FIT.PATTERNS["UV Stabilization"]+
        r"|\b(?:additivi|stabilizzanti|stabilizzatore)\s+UV\b"
        r"|\b(?:stabilisat(?:eurs?|rices?)|additifs?)\s+UV\b",
    "Flame Retardant":FIT.PATTERNS["Flame Retardant"]+
        r"|\britardant[ei]\s+(?:di\s+)?fiamma\b"
        r"|\bretardateurs?\s+de\s+flamme\b",
}
UNTRUSTED_SECTIONS={"contact","contacts","careers","career","jobs","news","login","newsletter"}
BUSINESS_CONTEXT=re.compile(
    r"(product|products|offer|supply|distribut|compound|masterbatch|"
    r"manufactur|application|formulation|solution|พลาสติก|nhựa|"
    r"stabilizer|flame retardant|antioxidant|absorb|"
    r"stabilizz|antiossid|formulazion|prodotto|prodotti|"
    r"additivi|antioxydant|retardateur|prodotti|nos produits)",
    re.I,
)
ASSERTED_OFFERING=re.compile(
    r"(?:we\s+(?:supply|offer|manufacture|produce|distribute|develop)|"
    r"our\s+(?:best[- ]selling\s+)?products|"
    r"(?:our|comprehensive|extensive)\s+(?:products?|product portfolio|"
    r"range of|solutions?)|(?:products?|applications?|services?)\s*[:\-]|"
    r"(?:company|manufacturer|distributor)\s+(?:that|which)\s+(?:offers?|supplies?)|"
    r"specializ(?:e|ed|es|ing)\s+in|"
    r"(?:il|la|i|le)\s+nostr[oi]\s+(?:stabilizzant[ei]|additiv[oi]|"
    r"prodott[oi]|formulazion[ei])|"
    r"(?:i\s+nostri\s+prodotti|produciamo|distribuiamo|"
    r"offriamo|forniamo|nos\s+produits|nous\s+proposons))",
    re.I,
)


# First-party downstream processing is a legitimate *category* introduction,
# even if a manufacturer does not publish additive SKU/formulation inputs.
# Such evidence never proves a specific additive or purchasing relationship.
DOWNSTREAM_APPLICATIONS=(
    ("Masterbatch Production", re.compile(
        r"\b(?:we|our company|the company)\s+(?:manufacture|manufactures|produce|produces|"
        r"make|makes|formulate|formulates|develop|develops)\s+"
        r"(?:[\w/+&-]+\s+){0,9}masterbatch(?:es)?\b|"
        r"\bour\s+(?:main\s+)?products?\s+(?:include|includes|are|comprise|consist of)\s+"
        r"(?:[\w/+&-]+\s+){0,9}masterbatch(?:es)?\b|"
        r"\b(?:[a-z][\w&.-]*\s+){1,3}(?:designs\s+and\s+)?manufactures\s+"
        r"(?:[\w/+&,-]+\s+){0,11}masterbatch(?:es)?\b|"
        # Official Spanish, Dutch, French and Italian product descriptions.
        r"\b(?:fabricante(?:s)?\s+de|fabricaci[oó]n\s+de|"
        r"especialistas?\s+en|producci[oó]n\s+de|"
        r"produzione\s+di|fabrication\s+de)\s+"
        r"(?:[\w/+&-]+\s+){0,8}masterbatch(?:es)?\b|"
        r"\b(?:ontwikkeling.{0,35}productie(?:.{0,25}verkoop)?\s+van)\s+"
        r"masterbatch(?:es)?\b",re.I)),
    ("Polymer Compounding", re.compile(
        r"\b(?:we|our company|the company)\s+(?:manufacture|manufactures|produce|produces|"
        r"formulate|formulates|develop|develops)\s+"
        r"(?:[\w/+&-]+\s+){0,9}?(?:polymer|plastic|polyolefin)\s+compounds?\b|"
        r"\bour\s+(?:main\s+)?products?\s+(?:include|includes|are|comprise|consist of)\s+"
        r"(?:[\w/+&-]+\s+){0,9}?(?:polymer|plastic|polyolefin)\s+compounds?\b|"
        r"\b(?:[a-z][\w&.-]*\s+){1,3}(?:designs\s+and\s+)?manufactures\s+"
        r"(?:[\w/+&,-]+\s+){0,11}(?:plastic|polymer)\s+compounds?\b",re.I)),
    ("Polymer Additives Distribution", re.compile(
        r"\b(?:we|our company|the company)\s+(?:distribute|distributes|import|imports|"
        r"supply|supplies)\s+(?:[\w/+&,-]+\s+){0,8}"
        r"(?:polymer additives|plastic additives|masterbatch(?:es)?)\b|"
        r"\b(?:importaci[oó]n\s+y\s+distribuci[oó]n|distribuci[oó]n\s+de|"
        r"distribuci[oó]n\s+y\s+venta\s+de)\s+"
        r"(?:[\w/+&,-]+\s+){0,8}"
        r"(?:aditivos\s+pl[aá]sticos|masterbatch(?:es)?)\b",re.I)),
)


SUPPORTED_COMPILED={cat:re.compile(pat,re.I) for cat,pat in SUPPORTED.items()}
_SUPPORTED_REQUIRED_SUBSTRINGS={
    "Antioxidant":("thmp-aox","antioxidant","process stabiliz","antiossidant","antioxydant","antioksidan"),
    "UV Stabilization":("uv",),
    "UV Absorber":("uv",),
    "HALS":("hals","hindered amine light stabiliz"),
    "Flame Retardant":("flame","thmp-fr","retardant","ritardant","retardateur"),
}
_DOWNSTREAM_REQUIRED_SUBSTRINGS={
    "Masterbatch Production":("masterbatch",),
    "Polymer Compounding":("compound",),
    "Polymer Additives Distribution":("additive","masterbatch","aditivos"),
}
_NAV_NOISE_RE=re.compile(r"(?:top of page|toggle nav|skip to content|home about|search search)",re.I)
_STRONG_OFFERING_RE=re.compile(
    r"(?:we (?:supply|offer|manufacture|produce|distribute)|"
    r"(?:our|specialized|range of) (?:products|solutions)|"
    r"(?:products?|applications?)\s*[:\-])",
    re.I,
)
_MENU_TOKENS_RE=tuple(
    re.compile(r"\b"+token+r"\b",re.I)
    for token in ("About","News","Newsletter","Careers","Contact","Menu","Search")
)
_SHORT_MENU_PREFIX_RE=re.compile(r"\s*(?:home|menu|products)\b",re.I)


def _host(value):
    try:
        val=str(value or "")
        return (urlparse(val if "://" in val else "https://"+val).hostname or "").lower().removeprefix("www.")
    except ValueError:return ""


def _evidence(conn,cid,domain,*,include_downstream=False,repository=None):
    """First-party cached evidence; downstream use is human review only."""
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    found=[]
    seen=set()
    page_fingerprints=[]
    for e in repo.rows("category_pages",cid):
        if e["provenance"]=="cross_domain_identity_quarantined":continue
        url=e["source_url"]
        if not url or not str(url).startswith("https://") or _host(url)!=domain:continue
        text=str(e["raw_text"] or "")
        if len(text)<80 or text.lstrip().startswith(("{","[")):continue
        # A short navigation/menu fragment cannot support a commercial
        # category decision even if it contains the phrase "our products".
        if len(text)<180 and _SHORT_MENU_PREFIX_RE.match(text):
            continue
        path=(urlparse(url).path or "/").lower()
        if set(path.split("/")) & UNTRUSTED_SECTIONS:continue
        page_fingerprints.append((e["id"],url,hashlib.sha256(text.encode()).hexdigest()))
        text_lower=text.lower()
        # Require relevant product/application context *near* the category,
        # not merely a menu with adjacent category titles.
        for category,pattern in SUPPORTED_COMPILED.items():
            if category in seen:continue
            needles=_SUPPORTED_REQUIRED_SUBSTRINGS.get(category)
            if needles and not any(n in text_lower for n in needles):
                continue
            for match in pattern.finditer(text):
                left=max(0,match.start()-110)
                right=min(len(text),match.end()+180)
                snippet=" ".join(text[left:right].split())
                if not BUSINESS_CONTEXT.search(snippet):continue
                assertion=ASSERTED_OFFERING.search(snippet)
                if not assertion:continue
                category_pos=match.start()-left
                # An unrelated marketing paragraph after a long list of
                # navigation categories is not category-specific evidence.
                if assertion.start()>category_pos+len(match.group(0))+118:
                    continue
                if assertion.end()<category_pos-125:
                    continue
                between=(snippet[category_pos+len(match.group(0)):assertion.start()]
                         if assertion.start()>category_pos else "")
                if between and sum(bool(tok.search(between)) for tok in _MENU_TOKENS_RE)>=2:
                    continue
                # Do not count a lone navigation category buried among menu
                # entries as first-party offering evidence.
                if _NAV_NOISE_RE.search(snippet):
                    if not _STRONG_OFFERING_RE.search(snippet):
                        continue
                found.append({"category":category,"source_url":url,
                              "excerpt":snippet[:240],
                              "purchase_proof":False,"sku_proof":False})
                seen.add(category)
                break
        # Reuse saved first-party *production* evidence for a human-only
        # category introduction. Never infer additive usage or an SKU.
        if include_downstream and not found:
            for category, assertion in DOWNSTREAM_APPLICATIONS:
                needles=_DOWNSTREAM_REQUIRED_SUBSTRINGS.get(category)
                if needles and not any(n in text_lower for n in needles):
                    continue
                match=assertion.search(text)
                if not match:continue
                context=" ".join(text[max(0,match.start()-80):min(len(text),match.end()+100)].split())
                if _NAV_NOISE_RE.search(context):
                    continue
                found.append({"category":category,"source_url":url,
                              "excerpt":context[:240],"purchase_proof":False,
                              "sku_proof":False,"additive_usage_proven":False,
                              "evidence_tier":"first_party_downstream_application"})
                break
    if include_downstream and not found:
        import prospect_product_readiness_v3 as PRODUCT
        candidate=repo.row("candidate",cid)
        if candidate:
            found.extend(PRODUCT.semantic_category_evidence(conn,dict(candidate),repository=repo))
    return found,page_fingerprints


def evaluate(conn,candidate,guard,*,now,repository=None,precomputed_evidence=None,precomputed_grade=None):
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    reasons=[]
    cid=candidate["id"]
    domain=_host(candidate.get("domain") or candidate.get("website"))
    status=candidate.get("discovery_status")
    import prospect_product_readiness_v3 as PRODUCT
    hold_cause_allowed=PRODUCT.is_category_only_hold(candidate)
    if status not in ("discovered","qualified") and not hold_cause_allowed:
        reasons.append("只允许活跃候选或明确因缺少型号证据暂停的候选走人工类别审核，其他暂停状态不得绕过")
    if candidate.get("buyer_fit") not in {"target_buyer","distributor_buyer"}:
        reasons.append("未证明为合格下游买家或添加剂分销商")
    if candidate.get("country_validation_status")!="confirmed":
        reasons.append("目标国家/企业主体仍未核验")
    if not domain or IDENTITY.needs_repair(candidate.get("company_name"),domain):
        reasons.append("企业名称疑似 SEO/目录标题或缺可靠的官网主体")
    if guard.get("duplicate_customer_id"):
        reasons.append("CRM 已存在该企业或相似主体")
    if guard.get("override_blocks"):
        reasons.extend(guard["override_blocks"])
    accepted=[dict(x) for x in repo.rows("accepted_id",cid)]
    contacts=[x for x in accepted if eligible_contact(x,domain)]
    if not contacts:reasons.append("缺经核验、官网同域业务邮箱/转介渠道")
    if precomputed_evidence is not None:
        evidence,page_hashes=precomputed_evidence
    else:
        evidence,page_hashes=_evidence(conn,cid,domain,include_downstream=True,repository=repo)
    if not evidence:reasons.append("官网产品正文没有可核验的添加剂类别与应用证据，导航词和招聘页不足以通过")
    # Distinguish unconfirmed matching candidates from SKU proof. The
    # official source must independently substantiate a model grade.
    if precomputed_grade is not None:
        grade=precomputed_grade
    else:
        grade=READY.evidence_profile(conn,cid,domain,repository=repo)
    if grade["explicit_grade_verified"]:
        reasons.append("已有官网明确牌号证据，应通过普通产品匹配晋升而非类别审批")
    # Stored strong scores alone are not original grade proof.
    # Prefer structured block reason codes so wording refinements never
    # deadlock human category review, while remaining compatible with legacy
    # message-only guard dicts.
    allowed_codes={PRODUCT.BLOCK_MISSING_PRODUCT_OR_CATEGORY_EVIDENCE}
    allowed_messages=set(PRODUCT.LEGACY_CATEGORY_GAP_MESSAGES)
    if hold_cause_allowed:
        allowed_codes.add(PRODUCT.BLOCK_CANDIDATE_ON_HOLD)
        allowed_messages.update(PRODUCT.LEGACY_HOLD_MESSAGES)
    entries = guard.get("hard_block_entries")
    if isinstance(entries, list) and entries:
        for entry in entries:
            code = str((entry or {}).get("code") or "").strip()
            msg = str((entry or {}).get("message") or "").strip()
            if code in allowed_codes or msg in allowed_messages:
                continue
            if msg:
                reasons.append(msg)
    else:
        for block in guard.get("hard_blocks") or []:
            if block not in allowed_messages:
                reasons.append(block)
    company_name=str(candidate.get("company_name") or "").strip()
    if not company_name:
        reasons.append("缺企业主体名称")
    snapshot={
        "version":VERSION,
        "candidate":{"id":cid,"company":company_name,"domain":domain,
                     "country":candidate.get("country"),
                     "country_validation":candidate.get("country_validation_status"),
                     "buyer_fit":candidate.get("buyer_fit"),
                     "discovery_status":status,
                     "reviewed_hold_cause":candidate.get("hold_reason") if hold_cause_allowed else None,
                     "review_priority":candidate.get("review_priority")},
        "page_hashes":page_hashes,
        "evidence":evidence,
        "eligible_contacts":[{
            "id":x["id"],"email":x.get("email"),"source_url":x.get("source_url"),
            "role_type":x.get("role_type"),"is_gateway":x.get("is_gateway"),
            "verification_status":x.get("verification_status"),
        } for x in contacts],
        "stored_match_summary":[{
            "product_code":x.get("product_code"),"match_type":x.get("match_type"),
            "match_score":x.get("match_score"),
        } for x in guard.get("product_matches") or []],
        "hard_blocks":guard.get("hard_blocks") or [],
        "override_blocks":guard.get("override_blocks") or [],
        "duplicate_customer_id":guard.get("duplicate_customer_id"),
        "grade_specific_official":grade["explicit_official_grade_codes"],
    }
    digest=hashlib.sha256(json.dumps(snapshot,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
    return {
        "candidate_id":cid,"version":VERSION,"review_mode":"production_category_human",
        "eligible":not reasons,"reasons":list(dict.fromkeys(reasons)),
        "review_hash":digest,"canonical_name":company_name,
        "categories":list(dict.fromkeys(x["category"] for x in evidence)),
        "evidence":evidence,"eligible_contact_ids":[x["id"] for x in contacts],
        "eligible_contacts":[{
            "email":x.get("email"),"role_type":x.get("role_type"),
            "is_gateway":bool(x.get("is_gateway")),"source_url":x.get("source_url"),
        } for x in contacts],
        "excluded_accepted_contact_ids":[x["id"] for x in accepted if x["id"] not in {c["id"] for c in contacts}],
        "requires_explicit_human_confirmation":True,
        "acknowledgement":REQUIRED_CONFIRMATION,
        "sku_purchase_proven":False,"automatic_promotion":False,
        "requires_human_hold_override":bool(hold_cause_allowed),
        "outbound_authorized":False,
        "category_official_page_hashes":page_hashes,
    }
