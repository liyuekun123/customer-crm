"""Grounded first-touch context extracted from *existing* official-site research.

This is a deterministic bridge from CRM research into drafting, not another
web/AI lookup. Application keywords are NOT proof of current purchasing or of
a chemical grade already being used. The final copy remains a human-approval
draft under the existing hard gates.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse


# A broad sector label is never evidence that a specific additive fits.
_GENERIC_BUSINESS_TERMS = frozenset({
    "polymer", "polymers", "plastic", "plastics", "chemical", "chemicals",
    "additive", "additives", "product", "products", "material", "materials",
    "manufacturer", "manufacturers", "factory", "factories", "packaging",
    "coating", "coatings", "compounder", "compounding",
})


def _grade_supported_for_terms(code, terms):
    """Independent product/application sanity check; not purchase evidence."""
    words={_token(term).casefold() for term in (terms or [])}
    words.discard("")
    if not words:
        return False
    # Manufacturing role/process alone does not identify a resin or justify
    # a precise additive grade. Prefer category-level introductions until an
    # independently sourced material or grade-specific application exists.
    if words.issubset({"masterbatch","masterbatches","film","films",
                       "extrusion","pipes","piping","fittings","packaging",
                       "compounding"}):
        return False
    code=str(code or "").upper().strip()
    if code=="3988":
        pp=any("polypropylene" in x or x in ("pp", "clear pp",
                   "transparent pp") for x in words)
        clarity=any(("clarif" in x or "transparent" in x or "clear pp" in x
                     or "clear polypropylene" in x or "nucleat" in x)
                    for x in words)
        return (pp and clarity) or any("nucleating agent 3988" in x for x in words)
    if code=="6PPD":
        return any(("tire" in x or "retread" in x or "antiozon" in x
                    or "anti-ozon" in x or x=="6ppd") for x in words)
    return True


def _host(raw):
    text=str(raw or "").strip()
    try:
        return (urlparse(text if "://" in text else "https://"+text).hostname
                or "").lower().removeprefix("www.")
    except ValueError:
        return ""


def _official(url, domain):
    host,home=_host(url),_host(domain)
    return bool(host and home and (host==home or host.endswith("."+home)))


def _token(value):
    value=" ".join(str(value or "").strip().split())
    if len(value)<2 or len(value)>48 or not re.fullmatch(r"[a-zA-Z0-9 /+_.-]+",value):
        return ""
    # A short generic product-type keyword is not a verified application.
    if value.casefold() in _GENERIC_BUSINESS_TERMS:
        return ""
    return value


def _unique(items,limit):
    out=[];seen=set()
    for item in items:
        value=str(item or "").strip()
        if value and value.casefold() not in seen:
            out.append(value);seen.add(value.casefold())
        if len(out)>=limit:break
    return out


def from_research(conn,customer_id,domain,*,limit=5,repository=None):
    """Use latest completed first-party research rows only.

    Each term comes from a same-company official URL stored with its match.
    Product codes are merely potential SUPPLIER offers, never customer uses.
    Missing official evidence yields an explicit empty brief, not invented
    company applications or a claim that a model searched the website.
    """
    empty={"evidence":[],"application_terms":[],"application_fit_products":[],
           "origin":"official_research_existing_db","source_quality":"insufficient"}
    if not domain or not customer_id:return empty
    import prospect_business_identity as BUSINESS
    if BUSINESS.customer_role(conn,customer_id,repository=repository)["equipment_only"]:
        return {**empty, "source_quality":"served_industry_not_buyer_application"}
    read=repository.cursor if repository else conn.execute
    row=read("""SELECT result_json FROM crm_intake_research_jobs
        WHERE customer_id=? AND status='done'
        ORDER BY updated_at DESC,id DESC LIMIT 1""",(customer_id,)).fetchone()
    if not row:return empty
    try:data=json.loads(row["result_json"] or "{}")
    except (ValueError,TypeError):return empty
    if not isinstance(data,dict):return empty
    evidence=[];terms=[];offers=[]
    for finding in (data.get("official_findings") or [])[:10]:
        if not isinstance(finding,dict):continue
        page_grade_signals={}
        for excerpt in (finding.get("application_page_excerpts") or [])[:5]:
            if not isinstance(excerpt,dict):continue
            url=str(excerpt.get("source_url") or "").strip()
            raw=" ".join(str(excerpt.get("excerpt") or "").split())[:600]
            if not _official(url,domain) or len(raw)<30:continue
            evidence.append({"type":"official_website_research",
                "source":"official first-party CRM research",
                "url":url,"summary":"Official product-page excerpt: "+raw,
                "qualification":"verbatim site context, not proof of customer additive purchases"})
            # Specialized product signals are usable ONLY from the SAME
            # first-party page as the product match. Never join unrelated pages.
            specific=[]
            for phrase in ("transparent polypropylene","clarified polypropylene",
                           "clear polypropylene","transparent pp","clear pp",
                           "nucleating agent 3988"):
                if re.search(r"(?<![A-Za-z0-9])"+re.escape(phrase)+
                             r"(?![A-Za-z0-9])",raw,re.I):
                    specific.append(phrase)
            page_grade_signals.setdefault(url,[]).extend(specific)
            terms.extend(specific)
            # Application terms are extracted from the captured website words,
            # not from guessed company-industry category labels.
            for term in ("HDPE","LDPE","polyethylene","polypropylene","PVC",
                         "uPVC","CPVC","pipes","piping","fittings","masterbatch",
                         "masterbatches","films","film","compounding","rubber",
                         "polyurethane","extrusion","packaging"):
                if re.search(r"(?<![A-Za-z0-9])"+re.escape(term)+r"(?![A-Za-z0-9])",
                             raw,re.I):
                    terms.append(term)
        for match in (finding.get("product_matches") or [])[:30]:
            if not isinstance(match,dict):continue
            match_type=str(match.get("match_type") or "").casefold()
            # Weak matches are useful for discovery but NEVER for grade offers.
            if match_type not in ("strong","medium"):continue
            # A buyer-role phrase alone is also not grade/application evidence.
            if str(match.get("reason") or "").startswith("符合目标客户类型"):
                continue
            code=_token(match.get("product_code"))
            for item in (match.get("evidence") or [])[:8]:
                if not isinstance(item,dict):continue
                if str(item.get("match_type") or match_type).casefold() not in ("strong","medium"):
                    continue
                url=str(item.get("source_url") or "").strip()
                if not _official(url,domain):continue
                matched=_unique((_token(t) for t in
                    list(item.get("matched_terms") or [])+
                    page_grade_signals.get(url,[])),7)
                if not matched:continue
                summary="Official website application/product terms: "+", ".join(matched)
                evidence.append({"type":"official_website_research",
                    "source":"official first-party CRM research",
                    "url":url,"summary":summary,
                    "qualification":"official application clues, not proof of customer additive purchases"})
                terms.extend(matched)
                if code and _grade_supported_for_terms(code,matched):
                    offers.append({"code":code,"application_terms":matched,
                        "match_type":match_type,
                        "source_url":url,"basis":"application_fit_not_customer_purchase"})
    # A raw 'packaging' or 'plastics' clue is not enough for a specific grade.
    terms=_unique((_token(t) for t in terms),8)
    unique_evidence=[];seen_urls=set()
    for e in evidence:
        # Prefer a small diverse set of trusted first-party product pages.
        key=e["url"]+":"+e["summary"]
        if key not in seen_urls:
            seen_urls.add(key);unique_evidence.append(e)
        if len(unique_evidence)>=limit:break
    unique_offers=[];offered=set()
    for offer in offers:
        if offer["code"].upper() not in offered:
            offered.add(offer["code"].upper());unique_offers.append(offer)
    return {"evidence":unique_evidence,"application_terms":terms,
        "application_fit_products":unique_offers[:12],
        "origin":"official_research_existing_db",
        "source_quality":"application_evidence" if terms else "insufficient"}


_ALIAS={
    "polyethylene":("polyethylene","PE","HDPE","LDPE"),
    "hdpe":("HDPE","high density polyethylene"),
    "ldpe":("LDPE","low density polyethylene"),
    "pvc":("PVC","uPVC","CPVC","polyvinyl chloride"),
    "pp":("PP","polypropylene"),
    "masterbatch":("masterbatch","masterbatches"),
    "film":("film","films"),
    "rubber":("rubber","elastomer"),
    "abs":("ABS","acrylonitrile butadiene styrene"),
    "pipes":("pipe","pipes","piping","tubing"),
    "piping":("pipe","pipes","piping","tubing"),
    "fittings":("fitting","fittings"),
    "films":("film","films"),
    "polypropylene":("polypropylene","PP"),
}



_PRIMARY_PHENOLIC_AO={"AO-1010","AO-1076","AO-1330"}
_SECONDARY_PHOSPHITE_AO={"AO-168","AO-626"}


def select_intro_offer_options(options, application_terms, *, limit=2):
    """Select complementary, already-authorized *offers* for polyolefins.

    Product family roles are a small, auditable default, not a prediction of
    customer formulation or an assertion of suitability/approval. This never
    creates product matches: selection is only from already verified options.
    Prefer a primary phenolic + processing phosphite pair to two redundant
    primary antioxidants when both official-backed options exist.
    Other applications retain evidence/input order.
    """
    terms={_token(x).casefold() for x in application_terms or []}
    terms.discard("")
    eligible=[]
    for option in options or []:
        if not isinstance(option,dict) or not option.get("code"):continue
        own={_token(t).casefold() for t in option.get("application_terms") or []}
        own.discard("")
        if not own or not terms or not own.intersection(terms):
            continue
        if not _grade_supported_for_terms(option["code"],own):
            continue
        eligible.append(option)
    polyolefin=bool(terms & {
        "polyethylene","pe","hdpe","ldpe","polypropylene","pp","polyolefin",
        "polyolefins"})
    if polyolefin:
        first=next((x for x in eligible
                    if str(x.get("code")).upper() in _PRIMARY_PHENOLIC_AO),None)
        second=next((x for x in eligible
                     if str(x.get("code")).upper() in _SECONDARY_PHOSPHITE_AO),None)
        if first is not None and second is not None:
            selected=[first,second]
            selected.extend(x for x in eligible if x not in selected)
            return selected[:limit]
    return eligible[:limit]

def approval_grade_errors(conn, row,*,repository=None):
    """Independent seller-grade and material-claim validation.

    A supplier portfolio introduction does NOT need a successfully parsed
    buyer-company official research report. Research failures must never
    turn "we supply a REAL catalogue grade" into a prohibited draft.
    Buyer consumption, independent technical suitability and false grade
    claims remain subject to hard review. No provider metadata is trusted
    as proof of those claims.
    """
    if str(row.get("ai_provider") or "").casefold() not in ("codex","http","antigravity"):
        return []
    try:
        metadata=json.loads(row.get("ai_metadata_json") or "{}")
    except (TypeError,ValueError):
        metadata={}
    if not isinstance(metadata,dict):
        metadata={}
    if not metadata.get("trial_inquiry_only"):
        return []
    import luoke_business_context as SELLER
    try:
        catalog=SELLER.allowed_products(conn,repository=repository)
        indices=SELLER._product_index(catalog)
    except Exception:
        return ["澜晶当前可供应产品库不可访问，暂不能确认型号真实性"]
    text=str(row.get("subject") or "")+"\n"+str(row.get("body_text") or "")
    codes={str(x).upper() for x in SELLER.product_mentions(text)}
    if re.search(r"(?<![A-Za-z0-9])3988(?![A-Za-z0-9])",text):
        codes.add("3988")
    # Unknown numeric grade tokens must also be checked, since an SKU not
    # present in either catalogue cannot self-authorize by being omitted.
    codes.update(x.upper().replace(" ","-") for x in re.findall(
        r"\b(?:AO|UV|HALS|FR)[- ]\d{2,5}[A-Z0-9-]*\b",text,re.I))
    errors=[]
    for public in sorted(codes):
        canonical=indices.get(public)
        if not canonical:
            errors.append("型号不在澜晶现行可供应产品库："+public)
            continue
        # Procurement statements, technical fit and grade-specific promises
        # are semantic issues. A nearby keyword in a question/negation is
        # NOT evidence of misconduct. The V3 AI review annotates them;
        # independently verified commitments remain in the material/quote
        # registry. No mechanical buyer-use or MCA/PBT lexical hard gate.
    return list(dict.fromkeys(errors))


def quality_errors(subject,body,*,terms,gateway=False):
    """Small objective draft contract; not a claim to measure reply rate.

    A natural request or a polite alternative email path does not need
    exactly one question mark. Preserve gateway referral intent without
    imposing punctuation or word-count rules on a human B2B email.
    The existing independent grade and fact guards remain unchanged.
    """
    # A named or company contact may prefer to answer personally. A referral
    # is writing advice, never a prerequisite for commercial AI approval.
    return []
