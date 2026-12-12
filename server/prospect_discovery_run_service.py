"""Synchronous bounded execution service for Prospect Discovery MVP runs."""
from __future__ import annotations

import json
import re
import os
import fcntl
import hashlib
import tempfile
from urllib.parse import urlparse

from db import IdGen, now_str
import prospect_discovery_service as PDS
import prospect_identity_risk as IDENTITY_RISK
import prospect_web_search as PWS
import prospect_website_research as PWR
import prospect_contact_service as PCS
import prospect_exhibition_provider as PEX
import prospect_association_provider as PAS
import prospect_discovery_settings as PSET
import prospect_score_service as PSS
import prospect_source_pilot as PSPILOT
import prospect_source_lifecycle_v3 as LIFE
import qg06_novelty_conversion as QG06
import qg11_buyer_supply as QG11
import prospect_buyer_icp_v3 as ICP


MAX_CANDIDATES_PER_RUN = 20
SEARCH_RESULTS_PER_QUERY = 12
MAX_RETRY_QUERIES_PER_RUN = 4
RETRY_QUERY_TYPES = {"generic_distributor", "generic_supplier", "buyer_type", "application"}
EXCLUDED_RESULT_HOSTS = {
    "bing.com", "microsoft.com", "google.com", "youtube.com", "facebook.com",
    "instagram.com", "linkedin.com", "wikipedia.org", "reddit.com",
    # Third-party marketplaces/directories are useful evidence sources, but
    # are not authoritative company websites and must never become candidates.
    "tradeindia.com", "indiamart.com", "chemicalbook.com", "exportersindia.com",
    "justdial.com", "alibaba.com", "made-in-china.com", "lookchem.com",
    "company-listing.org", "listcompany.org", "listofcompaniesin.com", "tradekey.com",
    "ec21.com", "ensun.io", "volza.com", "trademo.com",
    "tradekorea.com", "chemknock.com", "buykorea.org", "kompass.com",
    *PDS.NON_COMPANY_PLATFORM_DOMAINS,
}
INFORMATIONAL_RESULT_HOSTS = {
    "healthline.com", "clevelandclinic.org", "harvard.edu", "nih.gov", "ncbi.nlm.nih.gov",
    "mdpi.com", "sciencedirect.com", "britannica.com", "thoughtco.com",
    "geeksforgeeks.org", "libretexts.org", "dictionary.com", "merriam-webster.com",
    "cambridge.org", "canada.ca",
    "blog.naver.com", "m.blog.naver.com", "brunch.co.kr",
}
COMMERCIAL_ROLE_SIGNALS = (
    "supplier", "distributor", "manufacturer", "manufacturing", "producer",
    "trader", "trading", "pvt", "private limited", "ltd", "llc", "fzc", "fze",
    "유통", "공급", "제조", "생산", "무역", "대리점", "총판", "주식회사", "회사",
    # QG-11 localized downstream industry searches. Still require an
    # industrial signal AND ordinary buyer/country/evidence checks later.
    "producent", "fabrikant", "produttore", "produzione", "distributore",
    "fabricant", "distributeur", "fabricante", "hersteller",
    "nhà sản xuất", "sản xuất", "phân phối", "ผู้ผลิต", "โรงงาน",
)
INDUSTRIAL_RESULT_SIGNALS = (
    "chemical", "chemicals", "additive", "additives", "polymer", "polymers",
    "plastic", "plastics", "masterbatch", "master batch", "compounder", "compounding",
    "flame retardant", "antioxidant", "stabilizer",
    "화학", "첨가제", "고분자", "마스터배치", "컴파운드", "수지", "엔지니어링 플라스틱",
    "kunststof", "kunststoffen", "polymeer", "plastica", "plastici",
    "polimeri", "plastique", "polymères", "plástico", "compuestos",
    "nhựa", "phụ gia", "พลาสติก", "มาสเตอร์แบทช์",
)
NONINDUSTRIAL_RESULT_SIGNALS = (
    "nutrition", "food antioxidant", "dietary supplement", "healthy aging", "medical",
    "clinical", "journal", "wikipedia", "dictionary", "what are antioxidants",
    "what is ", "calculator", "definition", "examples", "explained",
)
APPLICATION_INFORMATIONAL_TITLE_SIGNALS = (
    "차이", "차이점", "무엇", "비교", "자주묻는", "자주 묻는", "faq", "블로그",
    "가이드", "이란", "what is", "difference", "guide", "explained", "how to",
)


DIRECTORY_PORTAL_SIGNALS = (
    "directory all companies", "companies by countries", "companies by cities",
    "companies by business", "add / update your company", "add your company",
    "post buyer requirements", "view company data", "business directory",
    "company directory", "browse companies", "list your company", "yellow pages",
    "global b2b network", "verified suppliers", "service providers", "supplier directory",
)
EVENT_PORTAL_SIGNALS = (
    "exhibitor list", "exhibitor directory", "exhibitors", "visitor registration",
    "register as visitor", "book a stand", "reserve a booth", "floor plan",
    "trade fair", "trade show", "exhibition", "exhibition hall", "venue",
)
ASSOCIATION_PORTAL_SIGNALS = (
    "member directory", "our members", "membership", "join the association",
    "industry association", "chamber of commerce", "member companies",
)


NONBUYER_SERVICE_SIGNALS = (
    "strategy consulting", "market research", "market entry", "business setup",
    "partners finding", "finding suppliers", "finding and validating suppliers",
    "technology scouting", "trade missions", "meetings support",
    "importer of record", "representation and liaison", "local representation",
)


def _host(url: str) -> str | None:
    domain = PDS.normalize_candidate_identity("", url).get("domain")
    return domain


def _excluded_host(domain: str | None) -> bool:
    if not domain or any(ch.isspace() for ch in domain):
        return True
    if any(domain == x or domain.endswith("." + x) for x in EXCLUDED_RESULT_HOSTS):
        return True
    # Prospect Discovery targets commercial companies, not public-sector or
    # academic/reference sites. These suffixes are fail-closed at intake.
    return domain.endswith((".gov", ".gov.in", ".gov.ae", ".edu", ".ac.in"))


def _commercial_search_result(result: dict, domain: str | None, query_type: str | None = None, *, buyer_scene: bool=False) -> bool:
    """Cheap query-aware prefilter before spending website-research budget."""
    if _excluded_host(domain):
        return False
    if any(domain == x or domain.endswith("." + x) for x in INFORMATIONAL_RESULT_HOSTS):
        return False
    text = " ".join(str(result.get(k) or "") for k in ("title", "description")).lower()
    if any(term in text for term in NONINDUSTRIAL_RESULT_SIGNALS):
        return False
    # Exact queries already contain an exact product keyword + supplier +
    # country. After blocking informational/platform hosts and article-like
    # titles, allow the result into bounded website research even when the
    # snippet itself omits industry/role words.
    if query_type == "exact":
        return True
    industrial = any(term in text for term in INDUSTRIAL_RESULT_SIGNALS + (ICP.LOCAL_INDUSTRY if buyer_scene else ()))
    if not industrial:
        return False
    commercial = any(term in text for term in COMMERCIAL_ROLE_SIGNALS + (ICP.LOCAL_ROLE if buyer_scene else ()))
    title = str(result.get("title") or "").lower()
    if query_type == "application":
        if any(term in title for term in APPLICATION_INFORMATIONAL_TITLE_SIGNALS):
            return False
        if commercial:
            return True
        # Application discovery often finds a real compounder/masterbatch company's
        # product/home page whose snippet lists only products, not words such as
        # "supplier" or "manufacturer". Allow plausible first-party company pages
        # into bounded website research; country/buyer-fit/product evidence still
        # decide whether the company can become a candidate.
        raw_url = str(result.get("url") or "").strip()
        path = (urlparse(raw_url).path or "").lower() if raw_url else ""
        companyish_title = any(term in title for term in (
            "㈜", "주식회사", " co.", " co.,", " ltd", " inc", " corp",
            "산업", "화성", "케미칼", "chemical", "polymer", "masterbatch", "compound",
        ))
        return companyish_title and bool(raw_url)
    if query_type in {"generic_distributor", "generic_supplier"} and domain and domain.endswith(".kr"):
        # Korean company snippets often list products/business scope without literal
        # distributor/supplier wording. ccTLD + industrial signal + non-article
        # first-party result is enough to spend bounded website-research budget.
        if any(term in title for term in APPLICATION_INFORMATIONAL_TITLE_SIGNALS):
            return False
        return bool(str(result.get("url") or "").strip())
    return commercial


def _effective_research_budget(base: int, results: list[dict], query_type: str | None, *, buyer_scene: bool=False) -> int:
    """Expand research depth on commercially dense queries without making runs unbounded."""
    commercial = sum(
        1 for row in results
        if _commercial_search_result(row, _host(row.get("url") or ""), query_type,buyer_scene=buyer_scene)
    )
    extra = 0
    if commercial >= 4:
        extra = 2
    if commercial >= 7:
        extra = 3
    if query_type in {"generic_distributor", "buyer_type", "application"} and commercial >= 3:
        extra = max(extra, 2)
    return max(1, min(8, int(base) + extra))


def _category_opportunity_match(*, product: dict | None, buyer_fit: dict,
                                company_type: str | None, country_status: str | None,
                                official_text: str, negative: bool,
                                support_matches: list[dict] | None = None) -> dict | None:
    """Keep a category opportunity only from category-relevant buyer/application evidence."""
    if negative or not product:
        return None
    if str(country_status or "") not in {"confirmed", "likely"}:
        return None
    if str(buyer_fit.get("fit") or "") not in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}:
        return None
    category = str(product.get("category") or "").strip()
    code = str(product.get("product_code") or "").strip()
    if not category or not code or not str(official_text or "").strip():
        return None
    category_support = any(
        str(m.get("match_type") or "") == "medium"
        and 15 <= int(m.get("match_score") or 0) < 25
        for m in (support_matches or [])
    )
    if not category_support:
        return None
    return {
        "category": category,
        "opportunity_type": "category_only",
        "opportunity_score": 10,
        "source_product_code": code,
        "reason": (
            f"类别机会待复核：现有公开证据显示其从事聚合物原料分销/母粒/配混等业务，"
            f"与 {category} 存在潜在采购场景；目前没有足够证据把机会归到所选具体牌号"
        ),
    }


def _candidate_signal_match(*, buyer_fit: dict, company_type: str | None,
                            country_status: str | None, official_text: str) -> dict | None:
    # Website/search evidence path. Audited source-profile Buyer ICP evidence
    # is handled separately by _source_buyer_icp_signal so it cannot invent a
    # concrete product/category match.
    """Retain a relevant polymer-additives buyer without inventing a product category."""
    if str(country_status or "") not in {"confirmed", "likely"}:
        return None
    if str(buyer_fit.get("fit") or "") not in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}:
        return None
    hay = " " + " ".join(str(official_text or "").lower().split()) + " "
    additive_signal = any(term in hay for term in (
        " additive", " additives", "special additives", "첨가제",
    ))
    polymer_signal = any(term in hay for term in (
        " polymer", " polymers", " plastic", " plastics", " resin", " resins",
        "masterbatch", " master batch", " compound", " compounding",
        "고분자", "플라스틱", "수지", "마스터배치", "컴파운드",
    ))
    buyer_role_signal = any(term in hay for term in (
        " distributor", " distributing", " distribution", " importer", " importing", " trader", " trading",
        " distribuidor", " distribuidora", "유통", "수입", "대리점", "총판",
        "masterbatch", " master batch", " compounder", " compounding",
        " compound manufacturer", " compounds manufacturer", " cable compound", " polymer compound",
        "network of suppliers", "network of supplier", "suppliers around the world",
    ))
    if not (additive_signal and polymer_signal and buyer_role_signal):
        return None
    return {
        "signal_type": "polymer_additives_buyer",
        "signal_score": 5,
        "reason": (
            "候选信号：公开证据显示其从事聚合物添加剂分销、进口或相关加工；"
            "值得继续研究所选产品，但当前没有足够证据归入任何所选产品类别"
        ),
    }


def _source_buyer_icp_profile(*, source_type: str | None, country_status: str | None,
                              source_text: str, company_type: str | None,
                              buyer_fit: dict) -> tuple[str | None, dict]:
    """Pilot-only Buyer ICP override from audited Source/downstream evidence.

    Ordinary Web Search discovery keeps the shared deterministic classifier
    unchanged. This helper is only called for DS-04 source-attributed rows.
    """
    if str(source_type or "") not in {"exhibition_directory", "association_directory","public_directory","trade_directory","trade_council_directory"}:
        return company_type, buyer_fit
    if str(country_status or "") not in {"confirmed", "likely"}:
        return company_type, buyer_fit
    if str((buyer_fit or {}).get("fit") or "") == "supplier_peer":
        return company_type, buyer_fit

    hay = " " + " ".join(str(source_text or "").lower().split()) + " "
    downstream = (
        "masterbatch", " master batch", "pvc compound", "cable compound",
        "wire compound", "rubber compound", "plastic compound", "polymer compound",
        "plastic granules", "hạt nhựa", "plastic packaging", "flexible packaging",
        "packaging film", "plastic film", "film manufacturer",
        "fibc", "woven sack", "woven bag", "woven fabric", "laminated bag", "laminated sack",
        "extrusão", "injecao", "injeção", "rotomoldagem", "termoformagem",
        "embalagens", "filmes", "tubos", "pré-formas", "pre-formas",
        "injection plastique", "injection des plastiques", "thermoformage",
        "rotomoulage", "transformation plastique", "transformation des plastiques",
        "pièces plastiques", "pieces plastiques", "emballage plastique",
        "films plastiques", "tubes plastiques", "profilés plastiques", "profiles plastiques",
        "recyclage plastique", "plastique recyclé", "plastique recycle",
        "verified_downstream_processor", "downstream plastics processing",
        "unionplast_trasformatore", "unionplast_downstream_activity",
    )
    hits = [term.strip() for term in downstream if term in hay]
    if not hits:
        return company_type, buyer_fit

    effective_type = company_type
    if any(term in hay for term in ("masterbatch", " master batch")):
        if effective_type in {None, "manufacturer"}:
            effective_type = "masterbatch"
    elif any(term in hay for term in (
        "pvc compound", "cable compound", "wire compound", "rubber compound",
        "plastic compound", "polymer compound", "plastic granules", "hạt nhựa",
    )):
        if effective_type in {None, "manufacturer"}:
            effective_type = "compounder"
    elif any(term in hay for term in (
        "plastic packaging", "flexible packaging", "packaging film",
        "plastic film", "film manufacturer",
    )):
        effective_type = effective_type or "manufacturer"

    current_fit = str((buyer_fit or {}).get("fit") or "unknown")
    if current_fit in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}:
        return effective_type, buyer_fit

    return effective_type, {
        "fit": "target_buyer",
        "reason": "经审计 Source/官网证据显示为下游聚合物加工 Buyer ICP；具体牌号需求仍待验证",
        "signals": list(dict.fromkeys(hits))[:6],
    }


def _source_buyer_icp_signal(*, source_type: str | None, buyer_fit: dict,
                             country_status: str | None, source_text: str) -> dict | None:
    """Retain a clear downstream buyer from an audited source profile.

    This does not assert any selected product/category. It only preserves a
    high-value Buyer ICP company as a low-score discovered candidate.
    """
    if str(source_type or "") not in {"exhibition_directory", "association_directory","public_directory","trade_directory","trade_council_directory"}:
        return None
    if str(country_status or "") not in {"confirmed", "likely"}:
        return None
    if str(buyer_fit.get("fit") or "") not in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}:
        return None
    hay = " " + " ".join(str(source_text or "").lower().split()) + " "
    downstream = (
        "masterbatch", " master batch", "compound", "compounding", "compoundage",
        "pvc compound", "cable compound", "wire compound", "wire & cable", "wire and cable",
        "plastic packaging", "flexible packaging", "plastic film", "plastic pipe",
        "plastic sheet", "plastic profile", "plastic recycling", "plastic manufacturing",
        "injection molding", "injection moulding", "blow molding", "blow moulding",
        "extrusion", "thermoforming", "rotomolding", "rotomoulding",
        "engineering plastics", "plastic granules", "hạt nhựa", "polymer", "polymers",
        "fibc", "woven sack", "woven bag", "woven fabric", "laminated bag", "laminated sack",
        "extrusão", "injecao", "injeção", "rotomoldagem", "termoformagem", "moldação", "moldacao",
        "embalagens", "filmes", "tubos", "pré-formas", "pre-formas", "espumas",
        "plásticos", "plasticos", "polímeros", "polimeros",
        "plasturgie", "polymère", "polymères", "moulage", "soufflage",
        "mélanges maîtres", "melanges maitres",
        "injection plastique", "injection des plastiques", "thermoformage",
        "rotomoulage", "transformation plastique", "transformation des plastiques",
        "pièces plastiques", "pieces plastiques", "emballage plastique",
        "films plastiques", "tubes plastiques", "profilés plastiques", "profiles plastiques",
        "recyclage plastique", "plastique recyclé", "plastique recycle",
        "kunststofftechnik", "kunststoffverarbeitung", "kunststoffteile",
        "spritzguss", "blasformen", "folien", "thermoplast",
        "verified_downstream_processor", "downstream plastics processing",
        "unionplast_trasformatore", "unionplast_downstream_activity",
    )
    hits = [term.strip() for term in downstream if term in hay]
    if not hits:
        return None
    return {
        "signal_type": "audited_source_buyer_icp",
        "signal_score": 3,
        "reason": (
            "Buyer ICP 保留：经审计的展会/协会公开资料显示该公司从事母粒、配混、"
            "线缆料、塑料包装或其他下游聚合物加工；当前未把机会映射到任何具体牌号或类别"
        ),
        "signals": list(dict.fromkeys(hits))[:6],
    }


def _is_specific_product_match(match: dict | None) -> bool:
    if not match:
        return False
    mt = str(match.get("match_type") or "")
    score = int(match.get("match_score") or 0)
    return mt == "strong" or (mt == "medium" and score >= 25)


def _specific_product_matches(matches: list[dict] | None) -> list[dict]:
    return [m for m in (matches or []) if _is_specific_product_match(m)]


def _discovery_contact_candidates(research: dict, company_domain: str) -> list[dict]:
    """Select first-party contact facts from previously fetched company pages.

    This step does not verify or approve contacts and does not fetch URLs.
    """
    pages={
        str(p.get("url") or ""):str(p.get("text") or "")
        for p in research.get("pages") or []
        if str(p.get("url") or "").startswith("https://")
        and _host(str(p.get("url") or ""))==company_domain
    }
    selected=[]
    for contact in (research.get("contacts") or [])[:30]:
        url=str(contact.get("source_url") or "")
        email=PCS.normalize_email(contact.get("email"))
        if url not in pages or not email:continue
        if email.rsplit("@",1)[-1]!=company_domain:continue
        if email.lower() not in pages[url].lower():continue
        if not str(contact.get("source_type") or "").startswith("company_"):continue
        at=pages[url].lower().find(email.lower())
        selected.append({
            **contact,
            "source_text":pages[url][max(0,at-120):at+len(email)+180],
        })
    return selected[:3]


def _identity_title_segments(text):
    return [x.strip(" ,;:-") for x in re.split(
        r"\s+\|+\s+|\s+[–—-]\s+|\s+::\s+",str(text or "").strip(),maxsplit=4)
        if x.strip(" ,;:-")]


def _title_brand_anchor(name, domain):
    """Observed brand must match host stem, not just any legal-looking phrase."""
    compact=lambda x:re.sub(r"[^a-z0-9]","",str(x or "").casefold())
    stem=compact(str(domain or "").split(".")[0])
    brand=compact(PDS.norm_name(name))
    if len(brand)<4 or not stem:
        return False
    if brand==stem:
        return True
    # Geographic website suffix, not permission to infer a company name.
    # Bangladesh sites commonly use the bd suffix with or without the full
    # country name in their explicitly observed brand.
    if stem.endswith("bd"):
        if brand.endswith("bangladesh"):
            brand=brand[:-len("bangladesh")]
        return len(brand)>=4 and brand==stem[:-2]
    return False


def _observed_homepage_title_brand(text,domain):
    # Only the leading title segment, before a visible separator. Do not
    # search the body for any unrelated supplier or marketing heading.
    pieces=_identity_title_segments(str(text or "")[:220])
    if len(pieces)<2:return None
    name=pieces[0]
    if (_title_brand_anchor(name,domain)
            and not IDENTITY_RISK.needs_repair(name,domain)):
        return name
    return None


def _company_name_from_result(title: str, domain: str) -> str:
    raw = " ".join(str(title or "").split())
    if raw.lower().startswith("welcome to "):
        welcomed = raw[len("welcome to "):].strip(" ,;:-")
        if welcomed and not _looks_like_generic_page_title(welcomed) and _looks_like_company_name(welcomed, domain):
            return welcomed[:160]
        # Search snippets sometimes inline the homepage slogan immediately
        # after the brand: "Welcome to BabanPlastic Where Ordinary ...".
        # A brand literally observed in the title and matching the official
        # domain is safer than copying the marketing sentence.
        branded = _domain_brand_from_text(domain, welcomed)
        if branded and _looks_like_company_name(branded, domain):
            return branded
    parts = [x.strip(" ,;:-") for x in re.split(r"\s+\|\s+|\s+·\s+|\s+[–—-]\s+|\s+::\s+", raw) if x.strip(" ,;:-")]
    for part in parts:
        if _title_brand_anchor(part,domain) and not IDENTITY_RISK.needs_repair(part,domain):
            return part[:160]
    compact_domain = re.sub(r"[^a-z0-9]", "", (domain.split(".")[0] if domain else "").lower())
    # Prefer a title segment that directly matches the root-domain brand before
    # considering descriptive/SEO segments such as "Plastic Compounding Korea".
    for part in parts:
        compact_part = re.sub(r"[^a-z0-9]", "", part.lower())
        if compact_part and (
            compact_part == compact_domain
            or (re.fullmatch(r"[A-Z0-9&.-]{2,12}", part) and compact_part in compact_domain)
        ):
            return part[:160]
    for part in parts:
        if len(part) < 2 or _looks_like_generic_page_title(part):
            continue
        if _looks_like_company_name(part, domain):
            return part[:160]
    pretty = _pretty_domain_name(domain)
    if pretty:
        return pretty[:160]
    if raw and len(raw) <= 160 and not _looks_like_generic_page_title(raw):
        return raw
    return domain


_GENERIC_COMPANY_TITLE_TERMS = {
    "antioxidant", "antioxidants", "ao", "hals", "uv", "stabilizer", "stabilizers",
    "supplier", "suppliers", "manufacturer", "manufacturers", "manufacturing",
    "distributor", "distributors", "exporter", "exporters", "producer", "producers",
    "masterbatch", "masterbatches", "compound", "compounds", "polymer", "polymers",
    "plastic", "plastics", "chemical", "chemicals", "products", "product", "factory",
    "purging", "agent", "additive", "additives", "pigment", "pigments",
}


def _looks_like_generic_page_title(name: str) -> bool:
    raw = " ".join(str(name or "").lower().split())
    # Share the same identity gate as prospect review and promotion; previous
    # discovery-only heuristics let names through that review already flagged.
    if IDENTITY_RISK.needs_repair(name, None):
        return True
    identity = PDS.company_identity_quality(name, None)
    if raw in {"home", "company", "products", "product", "antioxidant", "antioxidants", "flame retardant", "flame retardants"}:
        return True
    tokens = re.findall(r"[a-z0-9]+", raw)
    generic_tokens = _GENERIC_COMPANY_TITLE_TERMS | {"home", "company", "factory", "manufacturing", "plastic", "plastics"}
    if tokens and all(t in generic_tokens for t in tokens):
        return True
    # High-confidence search-result / navigation / article titles should never
    # become the canonical company identity. Legal company names are exempt.
    noisy_title = bool(
        re.search(r"^top\s+\d+\b", raw)
        or re.search(r"^search\b.*\b(?:news|contact|welcome)\b", raw)
        or re.search(r"\.\s+(?:this|the|our|we|you)\b", raw)
        or (
            len(tokens) >= 7
            and sum(t in {"search", "news", "contact", "welcome", "today", "call", "best", "top"} for t in tokens) >= 2
        )
    )
    if noisy_title and not identity.get("legal_signal"):
        return True
    commercial = any(x in raw for x in ("manufacturer", "manufacturers", "supplier", "suppliers", "distributor"))
    seo = any(x in raw for x in (
        " in india", " in uae", " in korea", " south korea", " korea", " in brazil", " in turkey",
        " in indonesia", " in vietnam", " in thailand", " in malaysia", "call us", "best price",
        "manufacturers, suppliers",
    ))
    return commercial and seo


def _pretty_domain_name(domain: str) -> str:
    stem = (domain.split(".")[0] if domain else "").replace("-", " ").replace("_", " ")
    parts = re.findall(r"[A-Za-z]+|\d+", stem)
    return " ".join(x.upper() if len(x) <= 2 else x.capitalize() for x in parts) or domain


def _looks_like_company_name(name: str, domain: str) -> bool:
    if PDS.strip_company_navigation_prefix(name) != " ".join(str(name or "").split()):
        return False
    normalized = PDS.normalize_candidate_identity(name, None).get("normalized_name") or ""
    tokens = [t for t in normalized.split() if t]
    if not tokens or len(normalized) < 3:
        return False
    meaningful = [t for t in tokens if t not in _GENERIC_COMPANY_TITLE_TERMS and not t.isdigit()]
    if not meaningful:
        return False
    stem = (domain.split(".")[0] if domain else "").replace("-", " ").replace("_", " ")
    stem_tokens = [t for t in stem.lower().split() if len(t) >= 4]
    legal_signal = any(x in str(name).lower() for x in (
        " ltd", " limited", " pvt", " private", " llc", " fzc", " fze", " inc", " gmbh",
        " corporation", " corp", " co.",
    ))
    compact_name = re.sub(r"[^a-z0-9]", "", normalized.lower())
    compact_stem = re.sub(r"[^a-z0-9]", "", stem.lower())
    domain_signal = any(t in normalized for t in stem_tokens) or (len(compact_stem) >= 4 and compact_stem in compact_name)
    return legal_signal or domain_signal or len(meaningful) >= 2


def _domain_brand_from_text(domain: str, text: str) -> str | None:
    """Find an exact domain-brand phrase in homepage text without fuzzy identity guessing."""
    stem = re.sub(r"[^a-z0-9]", "", (domain.split(".")[0] if domain else "").lower())
    if len(stem) < 4:
        return None
    tokens = re.findall(r"[A-Za-z0-9&.'-]+", str(text or "")[:1800])
    legal = {"pvt", "private", "ltd", "limited", "llc", "fzc", "fze", "gmbh", "inc"}
    for start in range(len(tokens)):
        joined = ""
        for end in range(start, min(len(tokens), start + 5)):
            joined += re.sub(r"[^a-z0-9]", "", tokens[end].lower())
            if joined == stem:
                picked = [t for t in tokens[start:end + 1] if re.search(r"[A-Za-z0-9]", t)]
                j = end + 1
                while j < len(tokens) and j < end + 4 and tokens[j].lower().strip(".") in legal:
                    picked.append(tokens[j])
                    j += 1
                candidate = " ".join(x.strip(" ,;:-") for x in picked).strip(" ,;:-")
                if candidate:
                    return candidate[:160]
            if not stem.startswith(joined):
                break
    return None


def _explicit_company_name_from_text(text: str) -> str | None:
    """Extract only explicit self-identification phrases from homepage copy."""
    sample = " ".join(str(text or "")[:3000].split())
    welcome_pos = sample.lower().find("welcome to ")
    if welcome_pos >= 0:
        tail = sample[welcome_pos + len("welcome to "):]
        upper_parts: list[str] = []
        for part in tail.split()[:6]:
            clean = part.strip(" ,;:-")
            letters = re.sub(r"[^A-Za-z]", "", clean)
            if letters and letters.isupper():
                upper_parts.append(clean)
            else:
                break
        if len(upper_parts) >= 2:
            welcomed=PDS.strip_company_navigation_prefix(" ".join(upper_parts))
            if welcomed:
                return welcomed.title()[:160]
    # Corporate names commonly contain a standalone ampersand:
    # "Perfect Colourants & Plastics Pvt.Ltd". Splitting at '&' used to
    # misidentify only the trailing "Plastics Pvt.Ltd" as the company.
    token = r"(?:[A-Z][A-Za-z0-9&.'-]*|&)"
    legal = r"(?:Pvt\.?|Private|Ltd\.?|Limited|LLC|FZC|FZE|GmbH|Inc\.?|Co\.?|Company)"
    patterns = (
        rf"(?i:Welcome to)\s+(.{{2,120}}?)(?=,\s|\s+(?i:where)\b|\s+{token}(?:\s+{token}){{0,5}}\s+is\b)",
        rf"({token}(?:\s+{token}){{1,6}}(?:\s+{legal}){{0,3}})\s+is\s+(?:a|an|one\s+of|India['’]s)\b",
    )
    leading_roles = {"supplier", "suppliers", "manufacturer", "manufacturers", "distributor", "distributors"}
    for pattern in patterns:
        m = re.search(pattern, sample)
        if m:
            candidate = PDS.strip_company_navigation_prefix(
                " ".join(m.group(1).split()).strip(" ,;:-"))
            # A flattened menu can precede the actual self-identification,
            # e.g. "Materials Reprocessed Materials Contact Us BLAPLAS Pty Ltd is a ...".
            # Keep only the explicit name after the last strong menu boundary.
            boundaries = list(PDS._NAV_BOUNDARY.finditer(candidate))
            if boundaries:
                candidate = PDS.strip_company_navigation_prefix(
                    candidate[boundaries[-1].end():].strip(" ,;:|-"))
            parts = candidate.split()
            while parts and parts[0].lower().strip(".,") in leading_roles:
                parts.pop(0)
            upper_prefix = 0
            for part in parts:
                letters = re.sub(r"[^A-Za-z]", "", part)
                if letters and letters.isupper() and not any(ch.isdigit() for ch in part):
                    upper_prefix += 1
                else:
                    break
            if upper_prefix >= 2 and len(parts) - upper_prefix >= 2:
                parts = parts[upper_prefix:]
            candidate = " ".join(parts).strip()
            descriptive_prefix=re.match(
                r"(?i)^(?:industry\s+)?(?:manufacturers?|suppliers?|distributors?)"
                r"\s*&\s*(?:manufacturers?|suppliers?|distributors?)\s+(.+)$",
                candidate,
            )
            if descriptive_prefix:
                candidate=descriptive_prefix.group(1).strip()
            if candidate.isupper():
                observed = re.findall(r"(?i)(?<!\w)"+re.escape(candidate)+r"(?!\w)",sample)
                candidate = next((x for x in observed if not x.isupper() and not x.islower()),candidate.title())
            if candidate and not PDS.company_identity_quality(candidate,None).get("navigation_noise"):
                return candidate[:160]
    return None


def _company_name_from_research(fallback: str, domain: str, research: dict) -> str:
    """Prefer a conservative company identity from the researched homepage over a search-result title."""
    pages = research.get("pages") or []
    homepage = next((p for p in pages if p.get("page_type") == "homepage"), pages[0] if pages else None)
    text = " ".join(str((homepage or {}).get("text") or "").split())
    if text:
        # Some themes concatenate a legal company name directly with navigation
        # text (`CO.,LTD Menu Close About Us ...`). Only apply this shortcut when
        # a navigation boundary is visible near the start; otherwise normal identity
        # resolution handles marketing copy that merely mentions a legal entity.
        nav = re.search(r"\b(?:menu\s+close|open\s+menu|about\s+us|product(?:s)?|contact)\b", text[:160], re.IGNORECASE)
        if nav:
            lead = text[:nav.start()].strip(" ,;:-")
            legal_lead = re.match(
                r"^(.{2,120}?\b(?:co\.?\s*,?\s*ltd\.?|company\s+limited|ltd\.?|limited|llc|inc\.?|gmbh|fzc|fze))\.?$",
                lead, re.IGNORECASE,
            )
            if legal_lead:
                legal_name = " ".join(legal_lead.group(1).split()).strip(" ,;:-")
                if _looks_like_company_name(legal_name, domain):
                    return legal_name[:160]
        if (PDS.company_identity_quality(fallback,domain).get("legal_signal")
                and not IDENTITY_RISK.needs_repair(fallback,domain)
                and fallback.lower() in text.lower()):
            return fallback[:160]
        title_brand=_observed_homepage_title_brand(text,domain)
        if title_brand and IDENTITY_RISK.needs_repair(fallback,domain):
            return title_brand
        explicit = _explicit_company_name_from_text(text)
        domain_brand = _domain_brand_from_text(domain, text)
        lead_match = re.match(r"^(.{2,100}?)(?::\s|-\s)", text[:220])
        lead_name = " ".join(lead_match.group(1).split()).strip(" ,;:-") if lead_match else None
        if lead_name and _looks_like_company_name(lead_name, domain):
            return lead_name[:160]
        domain_has_legal = bool(domain_brand and re.search(
            r"\b(?:pvt\.?|private|ltd\.?|limited|llc|fzc|fze|gmbh|inc\.?|co\.?)\b",
            domain_brand, re.IGNORECASE,
        ))
        if explicit and domain_brand:
            explicit_norm = PDS.normalize_candidate_identity(explicit, None).get("normalized_name") or ""
            brand_norm = PDS.normalize_candidate_identity(domain_brand, None).get("normalized_name") or ""
            # Homepage marketing copy such as "Welcome to your premier key ... At Masterbatch Global"
            # can satisfy the explicit-name regex even though the exact domain brand is embedded inside it.
            # Prefer the domain brand only when the captured phrase is clearly much longer/promotional.
            if (
                brand_norm and brand_norm in explicit_norm
                and len(explicit.split()) >= len(domain_brand.split()) + 4
                and re.search(r"(?i)(?:^your\b|^our\b|^the\b|\bwhere\b|\.\s*at\s+)", explicit)
                and _looks_like_company_name(domain_brand, domain)
            ):
                return domain_brand
        if domain_has_legal and _looks_like_company_name(domain_brand, domain):
            return domain_brand
        if explicit and _looks_like_company_name(explicit, domain):
            return explicit
        if domain_brand and _looks_like_company_name(domain_brand, domain):
            return domain_brand
        for sep in (" | ", " · ", " – ", " — ", " - ", " :: "):
            if sep in text[:300]:
                candidate = text[:300].split(sep, 1)[0].strip()[:160]
                if _looks_like_company_name(candidate, domain):
                    return candidate
    if _looks_like_generic_page_title(fallback):
        # A prettified URL stem is not independently observed company evidence.
        # Let final intake reject unresolved identity instead of inventing one.
        return fallback
    return fallback


def _final_candidate_company_name(
    researched_name: str, domain: str, research: dict,
    *, structured_source_name: str = "", search_result_title: str = "",
) -> str | None:
    """Final intake identity must be grounded, not a search/source page title.

    Sources may provide a legitimate distinct company name, but a navigation
    heading or generic product phrase cannot override checked homepage data.
    If still ambiguous, defer intake rather than create a fake commercial
    buyer whose name a later Agent must investigate.
    """
    chosen=str(researched_name or "").strip()[:160]
    source=str(structured_source_name or "").strip()[:160]
    homepage=next(
        (x for x in research.get("pages") or [] if x.get("page_type")=="homepage"),
        None,
    )
    homepage_text=str((homepage or {}).get("text") or "")
    if source and not (
        IDENTITY_RISK.needs_repair(source,domain)
        or _looks_like_generic_page_title(source)
    ):
        chosen=source
    # For ordinary search results the URL stem is merely an inferred label.
    # Without a separate official-page observation it is *not* a company name.
    if not source and chosen.casefold()==_pretty_domain_name(domain).casefold():
        observed=_domain_brand_from_text(domain,homepage_text)
        explicit=_explicit_company_name_from_text(homepage_text)
        if observed and not PDS.company_identity_quality(observed,domain)["suspicious"]:
            chosen=observed
        elif explicit and not PDS.company_identity_quality(explicit,domain)["suspicious"]:
            chosen=explicit
        elif search_result_title.strip() and any(
            re.sub(r"[^a-z0-9]","",segment.lower())
            == re.sub(r"[^a-z0-9]","",chosen.lower())
            for segment in re.split(
                r"\s+\|\s+|\s+·\s+|\s+[–—-]\s+|\s+::\s+",
                search_result_title)
        ):
            # Explicit branded result segment is a useful *lead*, unlike a
            # name inferred from an unrelated product page's URL.
            pass
        else:
            return None
    if (IDENTITY_RISK.needs_repair(chosen,domain)
            or _looks_like_generic_page_title(chosen)):
        title_brand=_observed_homepage_title_brand(homepage_text,domain)
        if title_brand:
            return title_brand
        # A polluted self-identification can contain a longer, explicitly
        # observed company name than the shorter domain-matching brand.
        if PDS.company_identity_quality(chosen,domain).get("navigation_noise"):
            explicit=_explicit_company_name_from_text(homepage_text)
            if (explicit and not IDENTITY_RISK.needs_repair(explicit,domain)
                    and not _looks_like_generic_page_title(explicit)
                    and _looks_like_company_name(explicit,domain)):
                return explicit
        official_brand=_domain_brand_from_text(
            domain,homepage_text
        )
        if (official_brand
                and not IDENTITY_RISK.needs_repair(official_brand,domain)
                and not _looks_like_generic_page_title(official_brand)):
            return official_brand
        explicit=_explicit_company_name_from_text(homepage_text)
        if (explicit and not IDENTITY_RISK.needs_repair(explicit,domain)
                and not _looks_like_generic_page_title(explicit)
                and _looks_like_company_name(explicit,domain)):
            return explicit
        return None
    return chosen


def _looks_like_directory_or_portal_site(company_name: str, domain: str, research: dict) -> bool:
    """Reject acquisition sources (directories/events/associations), not their member companies."""
    identity_quality = PDS.company_identity_quality(company_name, domain)
    if identity_quality.get("platform_signal"):
        return True
    pages = research.get("pages") or []
    homepage = next((p for p in pages if p.get("page_type") == "homepage"), pages[0] if pages else None)
    sample = " ".join(str(research.get("combined_text") or (homepage or {}).get("text") or "")[:12000].lower().split())
    hits = {term for term in DIRECTORY_PORTAL_SIGNALS if term in sample}
    event_hits = {term for term in EVENT_PORTAL_SIGNALS if term in sample}
    association_hits = {term for term in ASSOCIATION_PORTAL_SIGNALS if term in sample}
    identity_text = " ".join((str(company_name or ""), str(domain or "").replace("-", " "))).lower()
    directory_identity = "directory" in identity_text or "yellow pages" in identity_text or "yellowpages" in identity_text
    event_identity = bool(re.search(r"\b(?:expo|exhibition|trade\s*fair|trade\s*show)\b", identity_text))
    association_identity = bool(re.search(r"\b(?:association|chamber)\b", identity_text))
    return bool(
        (directory_identity and len(hits) >= 1)
        or len(hits) >= 3
        or (event_identity and len(event_hits) >= 1)
        or len(event_hits) >= 3
        or (association_identity and len(association_hits) >= 1)
        or len(association_hits) >= 3
    )


def _looks_like_nonbuyer_service_site(company_name: str, domain: str, research: dict) -> bool:
    """Reject consultancies/service firms whose pages discuss suppliers but are not buyers."""
    sample = " ".join(str(research.get("combined_text") or "").lower().split())
    hits = {term for term in NONBUYER_SERVICE_SIGNALS if term in sample}
    consulting_identity = any(
        term in sample for term in ("consulting", "consultancy", "market entry support", "doing business in ")
    )
    return len(hits) >= 3 and consulting_identity


def _explicit_company_name_from_search_description(description: str, domain: str) -> str | None:
    """Extract a company self-identification from the search description only.

    Keeping the title out avoids duplicated brand tokens (e.g. `HKC | HKC Hankook...`)
    and prevents SEO title copy from being absorbed into the company identity.
    """
    candidate = _explicit_company_name_from_text(description)
    if not candidate:
        return None
    if ". " in candidate:
        tail = candidate.rsplit(". ", 1)[1].strip(" ,;:-")
        if tail and _looks_like_company_name(tail, domain):
            candidate = tail
    words = candidate.split()
    if len(words) >= 2 and len(words) % 2 == 0:
        half = len(words) // 2
        if [x.lower() for x in words[:half]] == [x.lower() for x in words[half:]]:
            candidate = " ".join(words[:half])
    if candidate.isupper():
        candidate = candidate.title()
    return candidate[:160] if _looks_like_company_name(candidate, domain) else None


def _snippet_supports_target_country_origin(snippet: str, target_country: str | None) -> bool:
    text = " " + " ".join(str(snippet or "").lower().split()) + " "
    country = str(target_country or "").strip().lower()
    if not text.strip() or not country:
        return False
    aliases = {country}
    if country == "south korea":
        aliases.update({"korea", "korean", "한국", "대한민국"})
    role = (
        r"(?:manufacturer|supplier|distributor|company|factory|producer|compounder|masterbatch|colorant|"
        r"제조|제조업체|공급|공급업체|유통|유통업체|회사|업체|마스터배치|컴파운드)"
    )
    for alias in sorted(aliases, key=len, reverse=True):
        a = re.escape(alias)
        if re.search(rf"\b{role}\b.{{0,45}}\b(?:in|from|based\s+in)\s+{a}\b", text):
            return True
        if re.search(rf"\b{role}\b.{{0,28}}\b{a}\b", text):
            return True
        if re.search(rf"\b{a}\b.{{0,35}}\b{role}\b", text):
            return True
    return False


def _apply_sparse_site_search_fallback(research: dict, result: dict, products: list[dict], country_validation: dict,
                                       current_product_code: str | None = None,
                                       query_type: str | None = None,
                                       target_country: str | None = None) -> dict:
    """Use an official-domain search snippet only when website extraction is too sparse.

    This is a candidate-discovery fallback, not verified company evidence. Confirmed
    official sites retain the normal path. For JS/empty official sites, buyer/application
    snippets may be used only when they explicitly identify the target-country origin;
    country status itself is never upgraded from the snippet. Only exact/same-category
    evidence may become a product match; broader buyer/application signals remain
    candidate/category review evidence. The original search result remains the evidence source.
    """
    existing_matches = research.get("matches") or []
    has_worthy_existing_match = any(_is_specific_product_match(m) for m in existing_matches)
    if has_worthy_existing_match:
        return research
    official_text = " ".join(str(research.get("combined_text") or "").split())
    snippet = " ".join(x for x in (str(result.get("title") or ""), str(result.get("description") or "")) if x).strip()
    status = str(country_validation.get("status") or "unknown")
    snippet_domain = _host(result.get("url") or "") or ""
    profile = PDS.COUNTRY_PROFILES.get(str(target_country or "")) or {}
    target_tld = str(profile.get("tld") or "").lower()
    cctld_support = bool(
        status == "likely"
        and target_tld
        and (snippet_domain == target_tld.lstrip(".") or snippet_domain.endswith(target_tld))
    )
    sparse_snippet_country_clue = (
        status in {"likely", "unknown"}
        and len(official_text) < 80
        and str(query_type or "") in {
            "buyer_type", "application", "generic_distributor", "generic_supplier"
        }
        and (
            _snippet_supports_target_country_origin(snippet, target_country)
            or cctld_support
        )
    )
    if status != "confirmed" and not sparse_snippet_country_clue:
        return research
    rich_local_distributor = (
        len(official_text) >= 240
        and str(query_type or "") == "buyer_type"
        and research.get("company_type") in {"distributor", "trader"}
    )
    if len(official_text) >= 240 and not rich_local_distributor:
        return research
    if not snippet:
        return research
    snippet_type = PDS.classify_company_type(snippet)
    fallback_matches = []
    candidate_support_matches = []
    candidate_support = False
    for product in products:
        match = PDS.match_product(product, snippet)
        if not match:
            continue
        if _is_specific_product_match({
            "match_type": match.match_type,
            "match_score": match.match_score,
        }):
            fallback_matches.append({
                "product_code": match.product_code,
                "match_type": match.match_type,
                "match_score": match.match_score,
                "reason": "搜索摘要线索（官网抓取文本不足，待人工核验）：" + match.reason,
                "evidence_count": 0,
                "evidence": [],
            })
        elif match.match_type == "medium" and 15 <= int(match.match_score or 0) < 25:
            candidate_support = True
            candidate_support_matches.append({
                "product_code": match.product_code,
                "match_type": match.match_type,
                "match_score": match.match_score,
                "reason": "搜索摘要候选线索（不作为具体产品匹配）：" + match.reason,
                "evidence_count": 0,
                "evidence": [],
            })
        elif match.match_type == "weak":
            candidate_support = True
    if current_product_code:
        hay = " " + " ".join(snippet.lower().split()) + " "
        distributor_signal = (
            any(term in hay for term in (" distributor ", " distributors ", " distribution "))
            or any(term in hay for term in ("유통", "공급", "대리점", "총판"))
        )
        additive_signal = " additive" in hay or "첨가제" in hay
        polymer_signal = (
            " polymer" in hay
            or any(term in hay for term in ("고분자", "플라스틱", "마스터배치", "컴파운드"))
        )
        candidate_support = candidate_support or (
            (distributor_signal or rich_local_distributor) and additive_signal and polymer_signal
        )
    if not fallback_matches and not candidate_support:
        return research
    research = dict(research)
    research["matches"] = fallback_matches
    if candidate_support:
        research["candidate_support_text"] = snippet
        research["candidate_support_matches"] = candidate_support_matches
    if not research.get("company_type") and snippet_type in {"distributor", "trader", "masterbatch", "compounder"}:
        research["company_type"] = snippet_type
    research["search_snippet_fallback"] = True
    if sparse_snippet_country_clue:
        research["search_snippet_country_clue"] = True
    explicit_snippet_name = _explicit_company_name_from_search_description(
        str(result.get("description") or ""), snippet_domain
    )
    if explicit_snippet_name:
        research["search_snippet_company_name"] = explicit_snippet_name
    return research


def _first(values):
    return values[0] if values else None


def _preferred_phone_for_country(values, target_country: str | None):
    if not values:
        return None
    profile = PDS.COUNTRY_PROFILES.get(str(target_country or "")) or {}
    prefix = str(profile.get("phone_prefix") or "").strip()
    prefix_digits = re.sub(r"\D", "", prefix)
    if prefix_digits:
        for value in values:
            raw = str(value or "").strip()
            digits = re.sub(r"\D", "", raw)
            if raw.startswith(prefix) or digits.startswith(prefix_digits):
                return value
    # If the page lists foreign agencies first, prefer a local/national-format number
    # over an explicit foreign international number for the candidate summary field.
    for value in values:
        if value and not str(value).strip().startswith("+"):
            return value
    return values[0]


def _preferred_email_for_domain(values, domain: str | None):
    if not values:
        return None
    host = str(domain or "").lower().removeprefix("www.")
    preferred_locals = ("info", "contact", "sales", "enquiry", "inquiry", "export", "marketing", "office", "hello")
    deprioritized_locals = ("hr", "jobs", "job", "careers", "career", "recruitment", "recruiting")

    def parts(value):
        raw = str(value or "").strip().lower()
        if "@" not in raw:
            return raw, ""
        return raw.split("@", 1)

    company = [v for v in values if parts(v)[1] == host or (host and parts(v)[1].endswith("." + host))]
    pool = company or list(values)
    for local in preferred_locals:
        for value in pool:
            if parts(value)[0] == local:
                return value
    for value in pool:
        if parts(value)[0] not in deprioritized_locals:
            return value
    return pool[0]


INTENT_COUNTER_FIELDS = (
    "search_results", "commercial_pass", "website_researched", "buyer_fit_target",
    "supplier_peer_filtered", "country_mismatch_filtered", "candidates_created", "qualified_created",
    "existing_prospects_enriched",
)


def _new_intent_stats(queries: list[dict]) -> dict:
    stats: dict[str, dict[str, int]] = {}
    for q in queries:
        kind = str(q.get("query_type") or "unknown")
        stats.setdefault(kind, {field: 0 for field in INTENT_COUNTER_FIELDS})
    return stats


def _intent_bucket(stats: dict, query_type: str | None) -> dict:
    kind = str(query_type or "unknown")
    return stats.setdefault(kind, {field: 0 for field in INTENT_COUNTER_FIELDS})


FUNNEL_FIELDS = (
    "search_result", "excluded_host", "duplicate_domain_in_run", "noncommercial_result",
    "existing_prospect_or_crm", "existing_crm_customer", "existing_prospect_already_matched",
    "existing_prospect_enriched", "existing_prospect_proactive_scanned",
    "existing_prospect_proactive_enriched", "existing_prospect_proactive_already_matched",
    "existing_prospect_proactive_rejected", "existing_prospect_proactive_no_match",
    "website_fetch_failed", "directory_or_portal", "nonbuyer_service", "excluded_country",
    "country_mismatch", "supplier_peer", "no_worthy_product_match", "research_budget_skipped",
    "category_opportunity_retained", "candidate_signal_retained", "source_buyer_icp_retained",
    "existing_enrichment_budget_skipped", "sparse_site_retry", "final_duplicate",
    "candidate_created", "qualified_created",
    "existing_prospect_proactive_cached_skipped", "company_identity_unresolved", "cross_subject_evidence_rejected",
)


def _new_funnel_stats() -> dict[str, int]:
    return {field: 0 for field in FUNNEL_FIELDS}


_MATCH_RANK = {"negative": 0, "weak": 1, "medium": 2, "strong": 3}
MAX_EXISTING_ENRICHMENTS_PER_QUERY = 2


def _insert_evidence_once(
    conn, evidence_gen: IdGen, *, candidate_id: str, product_code: str | None,
    evidence_type: str, source_url: str, source_title: str | None,
    raw_text: str, confidence: float, metadata: dict | None = None,
    provenance: str | None = None,
) -> bool:
    from prospect_discovery_repository import DiscoveryRepository
    return DiscoveryRepository(conn,dialect="sqlite").evidence_once(evidence_gen.next,
        candidate_id=candidate_id,product_code=product_code,evidence_type=evidence_type,
        source_url=source_url,source_title=source_title,raw_text=raw_text,confidence=confidence,
        metadata=metadata,provenance=provenance)


def _insert_category_opportunity_once(
    conn, evidence_gen: IdGen, *, candidate_id: str, opportunity: dict,
    source_url: str, run_id: str, query: str | None = None,
    provenance: str = "discovery_category_opportunity",
) -> bool:
    category = str(opportunity.get("category") or "").strip()
    if not category:
        return False
    safe_source = str(source_url or "").strip() or f"candidate://{candidate_id}"
    return _insert_evidence_once(
        conn, evidence_gen,
        candidate_id=candidate_id,
        product_code=None,
        evidence_type="category_opportunity",
        source_url=safe_source,
        source_title=category,
        raw_text=str(opportunity.get("reason") or ""),
        confidence=0.55,
        metadata={
            "category": category,
            "opportunity_type": opportunity.get("opportunity_type") or "category_only",
            "opportunity_score": int(opportunity.get("opportunity_score") or 0),
            "source_product_code": opportunity.get("source_product_code"),
            "run_id": run_id,
            "query": query,
        },
        provenance=provenance,
    )


def _insert_candidate_signal_once(
    conn, evidence_gen: IdGen, *, candidate_id: str, signal: dict,
    source_url: str, run_id: str, query: str | None = None,
    provenance: str = "discovery_candidate_signal",
) -> bool:
    safe_source = str(signal.get("source_url") or source_url or "").strip() or f"candidate://{candidate_id}"
    signal_type = str(signal.get("signal_type") or "polymer_additives_buyer")
    source_title = (
        "Audited Source Buyer ICP"
        if signal_type == "audited_source_buyer_icp"
        else "Official downstream production scene" if signal_type=="official_buyer_scene"
        else "Polymer additives buyer/importer"
    )
    confidence = 0.60 if signal_type == "audited_source_buyer_icp" else 0.50
    return _insert_evidence_once(
        conn, evidence_gen,
        candidate_id=candidate_id,
        product_code=None,
        evidence_type="candidate_signal",
        source_url=safe_source,
        source_title=source_title,
        raw_text=str(signal.get("reason") or ""),
        confidence=confidence,
        metadata={
            "signal_type": signal_type,
            "signal_score": int(signal.get("signal_score") or 0),
            "signals":signal.get("signals") or [],
            "application_evidence":signal.get("application_evidence") or [],
            "run_id": run_id,
            "query": query,
        },
        provenance=provenance,
    )


def _upsert_existing_match(conn, match_gen: IdGen, candidate_id: str, match: dict) -> bool:
    from prospect_discovery_repository import DiscoveryRepository
    return DiscoveryRepository(conn,dialect="sqlite").upsert_match(match_gen.next,candidate_id,match)


def _enrich_existing_prospect(
    conn, *, candidate_id: str, run_id: str, q: dict, result: dict, source_url: str,
    domain: str, country: str, research: dict, match_rows: list[dict],
    country_validation: dict, buyer_fit: dict, ctype: str | None, priority: dict,
    evidence_gen: IdGen, match_gen: IdGen, scope_codes: set[str],
    category_opportunities: list[dict] | None = None,
    candidate_signal: dict | None = None,
) -> bool:
    row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)).fetchone()
    if not row:
        return False
    candidate = dict(row)
    if candidate.get("discovery_status") in {"rejected", "promoted_to_crm"} or candidate.get("crm_customer_id"):
        return False

    import prospect_multisource_v3 as MS
    changed = MS.preserve_touch(conn,result,country=country,run_id=run_id,query=q.get("query"),evidence_gen=evidence_gen,candidate_id=candidate_id)
    _insert_evidence_once(
        conn, evidence_gen,
        candidate_id=candidate_id,
        product_code=None if ICP.lineage(q) else q.get("product_code"),
        evidence_type=(
            result.get("source_type")
            if result.get("source_type") in {"exhibition_directory", "association_directory","public_directory","trade_directory","trade_council_directory"}
            else "web_search_result"
        ),
        source_url=result.get("source_url") or source_url,
        source_title=result.get("title"),
        raw_text=json.dumps({
            "query": q.get("query"),
            **ICP.lineage(q),
            "description": result.get("description") or "",
            "provider": result.get("provider") or "web_search",
            "provider_id": result.get("provider_id"),
            "source_id":result.get("source_id"),
            "source_name":result.get("source_name"),
            "company_url": source_url,
            "run_id": run_id,
            "enrichment": True,
        }, ensure_ascii=False),
        confidence=0.55,
        metadata={"run_id": run_id, "enrichment": True},
        provenance="discovery_run_enrichment",
    )
    for page in research.get("pages") or []:
        _insert_evidence_once(
            conn, evidence_gen,
            candidate_id=candidate_id, product_code=None,
            evidence_type="website_page",
            source_url=str(page.get("url") or "").strip(),
            source_title=page.get("page_type"),
            raw_text=str(page.get("text") or "")[:8000],
            confidence=0.80,
            metadata={"run_id": run_id, "enrichment": True},
            provenance="discovery_run_enrichment",
        )

    for opportunity in category_opportunities or []:
        if _insert_category_opportunity_once(
            conn, evidence_gen,
            candidate_id=candidate_id,
            opportunity=opportunity,
            source_url=result.get("source_url") or source_url,
            run_id=run_id,
            query=q.get("query"),
            provenance="discovery_run_enrichment",
        ):
            changed = True

    if candidate_signal and _insert_candidate_signal_once(
        conn, evidence_gen,
        candidate_id=candidate_id,
        signal=candidate_signal,
        source_url=result.get("source_url") or source_url,
        run_id=run_id,
        query=q.get("query"),
        provenance="discovery_run_enrichment",
    ):
        changed = True

    for match in _specific_product_matches(match_rows):
        product_code = str(match.get("product_code") or "").strip()
        if product_code not in scope_codes:
            continue
        if _upsert_existing_match(conn, match_gen, candidate_id, match):
            changed = True
        mt = match.get("match_type")
        for hit in match.get("evidence") or []:
            hit_url = str(hit.get("source_url") or "").strip()
            if not hit_url:
                continue
            _insert_evidence_once(
                conn, evidence_gen,
                candidate_id=candidate_id, product_code=product_code,
                evidence_type="website_product_match",
                source_url=hit_url,
                source_title=hit.get("page_type"),
                raw_text=json.dumps({
                    "reason": hit.get("reason") or match.get("reason") or "",
                    "matched_terms": hit.get("matched_terms") or [],
                    "match_type": hit.get("match_type") or mt,
                    "run_id": run_id,
                    "enrichment": True,
                }, ensure_ascii=False),
                confidence=0.90 if mt == "strong" else 0.75,
                metadata={"run_id": run_id, "enrichment": True},
                provenance="discovery_run_enrichment",
            )

    current_fit = str(candidate.get("buyer_fit") or "unknown")
    fresh_fit = str(buyer_fit.get("fit") or "unknown")
    if current_fit in {"unknown", "mixed_peer_buyer"} and fresh_fit in {"target_buyer", "distributor_buyer"}:
        next_fit = fresh_fit
        next_fit_reason = buyer_fit.get("reason")
        next_fit_signals = json.dumps(buyer_fit.get("signals") or [], ensure_ascii=False)
    else:
        next_fit = candidate.get("buyer_fit")
        next_fit_reason = candidate.get("buyer_fit_reason")
        next_fit_signals = candidate.get("buyer_fit_signals_json") or "[]"

    current_country_state = str(candidate.get("country_validation_status") or "unknown")
    fresh_country_state = str(country_validation.get("status") or "unknown")
    use_fresh_country = current_country_state in {"", "unknown", "likely"} and fresh_country_state in {"likely", "confirmed"}
    new_priority = max(int(candidate.get("review_priority") or 0), int(priority.get("score") or 0))
    priority_upgraded = new_priority > int(candidate.get("review_priority") or 0)

    conn.execute(
        """UPDATE prospect_candidates SET
             country=CASE WHEN ?=1 THEN COALESCE(?,country) ELSE country END,
             country_validation_status=CASE WHEN ?=1 THEN ? ELSE country_validation_status END,
             country_validation_reason=CASE WHEN ?=1 THEN ? ELSE country_validation_reason END,
             country_validation_signals_json=CASE WHEN ?=1 THEN ? ELSE country_validation_signals_json END,
             company_type=COALESCE(company_type,?),
             buyer_fit=?,buyer_fit_reason=?,buyer_fit_signals_json=?,
             review_priority=?,
             review_tier=CASE WHEN ?=1 THEN ? ELSE review_tier END,
             review_priority_reason=CASE WHEN ?=1 THEN ? ELSE review_priority_reason END,
             description=CASE WHEN COALESCE(LENGTH(description),0)<100 THEN ? ELSE description END,
             email=COALESCE(email,?),
             phone=COALESCE(phone,?),
             linkedin_url=COALESCE(linkedin_url,?),
             updated_at=?
           WHERE id=?""",
        (
            1 if use_fresh_country else 0, country_validation.get("country"),
            1 if use_fresh_country else 0, country_validation.get("status"),
            1 if use_fresh_country else 0, country_validation.get("reason"),
            1 if use_fresh_country else 0, json.dumps(country_validation.get("signals") or [], ensure_ascii=False),
            ctype,
            next_fit, next_fit_reason, next_fit_signals,
            new_priority,
            1 if priority_upgraded else 0, priority.get("tier"),
            1 if priority_upgraded else 0, priority.get("reason"),
            str(research.get("combined_text") or "")[:1200] or None,
            _preferred_email_for_domain(research.get("emails") or [], domain),
            _preferred_phone_for_country(research.get("phones") or [], country),
            research.get("linkedin_url"),
            now_str(), candidate_id,
        ),
    )
    PSS.recalculate(conn, candidate_id)
    return changed


def _cached_existing_prospect_text(conn, candidate: dict) -> str:
    parts = [str(candidate.get("description") or "")]
    for row in conn.execute(
        """SELECT evidence_type,source_title,raw_text FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type IN ('website_page','web_search_result')
           ORDER BY created_at DESC,id DESC LIMIT 16""",
        (candidate["id"],),
    ):
        evidence_type = str(row["evidence_type"] or "")
        raw = str(row["raw_text"] or "").strip()
        if evidence_type == "website_page":
            if raw:
                parts.append(raw)
            continue
        # Historical search evidence is useful when the original site was JS/sparse.
        # Only reuse the result title/description; never reuse the search query itself,
        # otherwise selected product keywords could manufacture a false product match.
        try:
            payload = json.loads(raw or "{}")
        except (TypeError, json.JSONDecodeError):
            payload = {}
        title = str(row["source_title"] or "").strip()
        description = str(payload.get("description") or "").strip()
        if title:
            parts.append(title)
        if description:
            parts.append(description)
    return " ".join(" ".join(part.split()) for part in parts if part).strip()[:40000]


def cached_navigation_name_repair(conn, candidate):
    """Return a correction only when retained homepage and snippet agree.
    Never invent an identity from a domain or edit a linked CRM customer.
    """
    old = str(candidate.get("company_name") or "")
    domain = str(candidate.get("domain") or "")
    if (not domain or not IDENTITY_RISK.needs_repair(old,domain)
            or candidate.get("crm_customer_id")
            or candidate.get("discovery_status") not in ("discovered", "qualified", "on_hold")):
        return None
    rows = conn.execute(
        """SELECT id,evidence_type,source_url,source_title,raw_text
           FROM prospect_evidence WHERE candidate_id=?
             AND evidence_type IN ('website_page','web_search_result')
           ORDER BY id""", (candidate["id"],)).fetchall()
    home, snippets, title_home, title_search = [], [], [], []
    for r in rows:
        if PDS.extract_domain(r["source_url"]) != domain:
            continue
        if r["evidence_type"]=="website_page" and r["source_title"]=="homepage":
            name=_explicit_company_name_from_text(r["raw_text"])
            if name: home.append((name,r["id"]))
            title_name=_observed_homepage_title_brand(r["raw_text"],domain)
            if title_name:title_home.append((title_name,r["id"]))
        elif r["evidence_type"]=="web_search_result":
            try: payload=json.loads(r["raw_text"] or "{}")
            except (ValueError,TypeError): continue
            if not isinstance(payload,dict): continue
            name=_explicit_company_name_from_search_description(payload.get("description") or "",domain)
            if name: snippets.append((name,r["id"]))
            if payload.get("provider")!="existing_prospect_cached_scan" and payload.get("provider"):
                for part in _identity_title_segments(r["source_title"]):
                    if _title_brand_anchor(part,domain) and not IDENTITY_RISK.needs_repair(part,domain):
                        title_search.append((part,r["id"]))
    # Two matching independently retained observations, exact brand/domain
    # anchor, no conflicting identity. A copied cache title is not evidence.
    anchored=[]
    for name,eid in title_home:
        corroboration=next((sid for other,sid in title_search+snippets
                            if other.casefold()==name.casefold()),None)
        if corroboration:
            anchored.append((name,eid,corroboration))
    if len({name.casefold() for name,_,_ in anchored})>1:
        return None
    for name,eid in home:
        if (IDENTITY_RISK.needs_repair(name,domain)
                or not old.casefold().endswith(name.casefold())
                or not PDS.company_identity_quality(name,domain).get("domain_signal")):
            continue
        normalized=PDS.normalize_candidate_identity(name,None)["normalized_name"]
        # Require independent retained search-description self-identification,
        # not the title copied from the previously polluted candidate.
        corroboration=next((sid for other,sid in snippets
            if other.casefold()==name.casefold()),None)
        if not corroboration: continue
        anchored.append((name,eid,corroboration))
    if len({name.casefold() for name,_,_ in anchored})>1:
        return None
    for name,eid,corroboration in anchored:
        if name.casefold()==old.casefold():continue
        normalized=PDS.norm_name(name)
        if conn.execute("""SELECT 1 FROM prospect_candidates WHERE id<>?
            AND (domain=? OR normalized_name=?) LIMIT 1""",
            (candidate["id"],domain,normalized)).fetchone(): continue
        if conn.execute("""SELECT 1 FROM customers WHERE domain=? OR
            lower(trim(name))=lower(?) LIMIT 1""",(domain,name)).fetchone(): continue
        return {"company_name":name,"normalized_name":normalized,
                "homepage_evidence_id":eid,"snippet_evidence_id":corroboration}
    return None


def repair_cached_navigation_names(conn, *, limit=10):
    """Bounded autonomous maintenance; audit corrections, preserve all other facts."""
    from services import log_change
    rows=conn.execute("""SELECT * FROM prospect_candidates
        WHERE COALESCE(crm_customer_id,'')=''
          AND discovery_status IN ('discovered','qualified','on_hold')
        ORDER BY id""").fetchall()
    repaired=[]
    for row in rows:
        if len(repaired)>=max(0,int(limit)): break
        candidate=dict(row)
        fix=cached_navigation_name_repair(conn,candidate)
        if not fix: continue
        evidence={k:fix[k] for k in ("homepage_evidence_id","snippet_evidence_id")}
        evidence["domain"]=candidate["domain"]
        result=conn.execute("""UPDATE prospect_candidates
            SET company_name=?,normalized_name=?,updated_at=?
            WHERE id=? AND company_name=? AND COALESCE(crm_customer_id,'')=''
              AND discovery_status=?""",
            (fix["company_name"],fix["normalized_name"],now_str(),candidate["id"],
             candidate["company_name"],candidate["discovery_status"]))
        if result.rowcount!=1: continue
        for field in ("company_name","normalized_name"):
            log_change(conn,"prospect_candidate",candidate["id"],field,
                candidate.get(field),fix[field],reason="cached official identity navigation repair",
                actor="system",evidence=evidence)
        repaired.append(candidate["id"])
    return {"repaired":repaired,"count":len(repaired)}


def _reject_existing_prospect(conn, candidate_id: str, reason: str) -> None:
    conn.execute(
        """UPDATE prospect_candidates
           SET discovery_status='rejected',hold_reason=?,review_priority=0,review_tier='low',
               review_priority_reason=?,updated_at=?
           WHERE id=?""",
        (reason, reason, now_str(), candidate_id),
    )


_CACHED_RESCAN_DDL = """CREATE TABLE IF NOT EXISTS prospect_cached_rescan_memo(
    candidate_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    evidence_fingerprint TEXT NOT NULL,
    outcome TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY(candidate_id,scope_key)
)"""


def _cached_rescan_fingerprint(candidate: dict, text: str, matched_codes: set[str]) -> str:
    """Only reuse a previous no-op when scope, evidence and core gates agree."""
    payload={
        "name":candidate.get("company_name"),
        "domain":candidate.get("domain"),
        "status":candidate.get("discovery_status"),
        "buyer_fit":candidate.get("buyer_fit"),
        "country":candidate.get("country_validation_status"),
        "target_country":candidate.get("target_country"),
        "phone":candidate.get("phone"),
        "text":text,
        "matched_codes":sorted(matched_codes),
    }
    return hashlib.sha256(
        json.dumps(payload,sort_keys=True,ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _remember_cached_noop(conn,cid,scope_key,fingerprint,outcome):
    conn.execute(
        """INSERT INTO prospect_cached_rescan_memo(
           candidate_id,scope_key,evidence_fingerprint,outcome,checked_at)
           VALUES(?,?,?,?,?)
           ON CONFLICT(candidate_id,scope_key) DO UPDATE SET
             evidence_fingerprint=excluded.evidence_fingerprint,
             outcome=excluded.outcome,
             checked_at=excluded.checked_at""",
        (cid,scope_key,fingerprint,outcome,now_str()),
    )


def _proactively_enrich_existing_prospects(
    conn, *, run_id: str, country: str, products: list[dict],
    evidence_gen: IdGen, match_gen: IdGen, funnel_stats: dict,
) -> dict:
    """Rescan cached evidence for existing country prospects before web discovery.

    This closes the structural gap where a prior prospect only gained new product
    matches if a later search engine run happened to surface the same domain again.
    """
    summary = {"scanned": 0, "enriched": 0, "already_matched": 0, "rejected": 0,
               "no_match": 0, "cached_skipped": 0}
    if not country or not products:
        return summary
    conn.execute(_CACHED_RESCAN_DDL)
    scope_codes = {str(p["product_code"]) for p in products}
    scope_key=hashlib.sha256(
        json.dumps([country.strip().lower(),sorted(scope_codes)],ensure_ascii=False).encode()
    ).hexdigest()
    products_by_code = {str(p["product_code"]): p for p in products}
    country_key = country.strip().lower()
    rows = conn.execute(
        """SELECT * FROM prospect_candidates
           WHERE crm_customer_id IS NULL
             AND discovery_status NOT IN ('rejected','promoted_to_crm')
             AND NOT EXISTS(SELECT 1 FROM discovery_runs dr WHERE dr.id=prospect_candidates.discovery_run_id AND dr.created_by='lookalike_pilot')
             AND (
               lower(trim(coalesce(target_country,'')))=?
               OR lower(trim(coalesce(country,'')))=?
             )
           ORDER BY id""",
        (country_key, country_key),
    ).fetchall()
    for row in rows:
        candidate = dict(row)
        domain = str(candidate.get("domain") or "").strip().lower()
        text = _cached_existing_prospect_text(conn, candidate)
        matched_codes = {
            str(r["product_code"])
            for r in conn.execute(
                "SELECT product_code FROM prospect_product_matches WHERE candidate_id=?",
                (candidate["id"],),
            )
        }
        fingerprint=_cached_rescan_fingerprint(candidate,text,matched_codes)
        prior=conn.execute(
            """SELECT outcome FROM prospect_cached_rescan_memo
               WHERE candidate_id=? AND scope_key=? AND evidence_fingerprint=?
               LIMIT 1""",
            (candidate["id"],scope_key,fingerprint),
        ).fetchone()
        if prior and prior["outcome"] in {"no_match","already_matched"}:
            summary["cached_skipped"]+=1
            funnel_stats["existing_prospect_proactive_cached_skipped"]+=1
            continue
        summary["scanned"] += 1
        funnel_stats["existing_prospect_proactive_scanned"] += 1
        identity_quality = PDS.company_identity_quality(candidate.get("company_name"), domain)
        if _excluded_host(domain) or identity_quality.get("platform_signal"):
            _reject_existing_prospect(conn, candidate["id"], "Discovery复核：黄页/展会/协会/第三方平台仅作为获客数据源，不作为目标买家")
            summary["rejected"] += 1
            funnel_stats["existing_prospect_proactive_rejected"] += 1
            continue

        if text:
            cached_research = {"combined_text": text, "pages": []}
            if _looks_like_directory_or_portal_site(candidate.get("company_name") or "", domain, cached_research):
                _reject_existing_prospect(conn, candidate["id"], "Discovery复核：目录/市场平台，不作为目标买家")
                summary["rejected"] += 1
                funnel_stats["existing_prospect_proactive_rejected"] += 1
                continue
            if _looks_like_nonbuyer_service_site(candidate.get("company_name") or "", domain, cached_research):
                _reject_existing_prospect(conn, candidate["id"], "Discovery复核：咨询/市场进入/供应商寻找服务，不是化工原料买家")
                summary["rejected"] += 1
                funnel_stats["existing_prospect_proactive_rejected"] += 1
                continue
            pre_ctype = PDS.classify_company_type(text) or candidate.get("company_type")
            pre_fit = PDS.classify_buyer_fit(text, pre_ctype, [])
            if pre_fit["fit"] == "supplier_peer":
                _reject_existing_prospect(conn, candidate["id"], "Discovery复核：同类添加剂供应商/同行，缺少明确外采场景")
                summary["rejected"] += 1
                funnel_stats["existing_prospect_proactive_rejected"] += 1
                continue

        missing_codes = scope_codes - matched_codes
        if not missing_codes:
            summary["already_matched"] += 1
            _remember_cached_noop(conn,candidate["id"],scope_key,fingerprint,"already_matched")
            funnel_stats["existing_prospect_proactive_already_matched"] += 1
            funnel_stats["existing_prospect_already_matched"] += 1
            continue

        if not text:
            summary["no_match"] += 1
            _remember_cached_noop(conn,candidate["id"],scope_key,fingerprint,"no_match")
            funnel_stats["existing_prospect_proactive_no_match"] += 1
            continue

        missing_products = [products_by_code[code] for code in sorted(missing_codes) if code in products_by_code]
        raw_match_rows = []
        for product in missing_products:
            match = PDS.match_product(product, text)
            if match:
                raw_match_rows.append({
                    "product_code": match.product_code,
                    "match_type": match.match_type,
                    "match_score": match.match_score,
                    "reason": match.reason,
                    "evidence_count": 0,
                    "evidence": [],
                })
        ctype = pre_ctype
        buyer_fit = PDS.classify_buyer_fit(text, ctype, raw_match_rows)
        if buyer_fit["fit"] == "supplier_peer":
            _reject_existing_prospect(conn, candidate["id"], "Discovery复核：同类添加剂供应商/同行，缺少明确外采场景")
            summary["rejected"] += 1
            funnel_stats["existing_prospect_proactive_rejected"] += 1
            continue

        country_validation = PDS.validate_candidate_country(
            country, domain, {
                "combined_text": text,
                "phones": [candidate.get("phone")] if candidate.get("phone") else [],
                "pages": [],
            },
        )
        if country_validation.get("status") == "mismatch":
            summary["no_match"] += 1
            _remember_cached_noop(conn,candidate["id"],scope_key,fingerprint,"no_match")
            funnel_stats["existing_prospect_proactive_no_match"] += 1
            continue
        effective_country_status = str(country_validation.get("status") or "unknown")
        if effective_country_status == "unknown":
            existing_country_status = str(candidate.get("country_validation_status") or "unknown")
            if existing_country_status in {"confirmed", "likely"}:
                effective_country_status = existing_country_status
            elif (
                str(candidate.get("country") or "").strip().lower() == country_key
                or str(candidate.get("target_country") or "").strip().lower() == country_key
            ):
                effective_country_status = "likely"
        effective_country_validation = dict(country_validation)
        effective_country_validation["status"] = effective_country_status
        if not effective_country_validation.get("country") and effective_country_status in {"confirmed", "likely"}:
            effective_country_validation["country"] = country

        match_rows = _specific_product_matches(raw_match_rows)
        matched_specific_codes = {str(m.get("product_code") or "") for m in match_rows}
        category_opportunities = []
        official_text = " ".join(text.split())
        category_representatives: dict[str, dict] = {}
        for product in missing_products:
            category_representatives.setdefault(str(product.get("category") or "").strip(), product)
        specific_categories = {
            str(products_by_code.get(code, {}).get("category") or "").strip()
            for code in matched_specific_codes
        }
        raw_by_code = {str(m.get("product_code") or ""): m for m in raw_match_rows}
        for category, product in category_representatives.items():
            if not category or category in specific_categories:
                continue
            category_codes = {
                str(p.get("product_code") or "") for p in missing_products
                if str(p.get("category") or "").strip() == category
            }
            negative = any(
                raw_by_code.get(code, {}).get("match_type") == "negative"
                for code in category_codes
            )
            category_support_matches = [
                m for m in raw_match_rows
                if str(products_by_code.get(str(m.get("product_code") or ""), {}).get("category") or "").strip()
                == category
            ]
            opportunity = _category_opportunity_match(
                product=product,
                buyer_fit=buyer_fit,
                company_type=ctype,
                country_status=effective_country_status,
                official_text=official_text,
                negative=negative,
                support_matches=category_support_matches,
            )
            if opportunity:
                category_opportunities.append(opportunity)
        if not match_rows and not category_opportunities:
            summary["no_match"] += 1
            _remember_cached_noop(conn,candidate["id"],scope_key,fingerprint,"no_match")
            funnel_stats["existing_prospect_proactive_no_match"] += 1
            continue

        research = {
            "combined_text": text,
            "pages": [],
            "matches": match_rows,
            "company_type": ctype,
            "emails": [candidate.get("email")] if candidate.get("email") else [],
            "phones": [candidate.get("phone")] if candidate.get("phone") else [],
            "linkedin_url": candidate.get("linkedin_url"),
        }
        priority = PDS.compute_review_priority(
            buyer_fit=buyer_fit["fit"], matches=match_rows,
            country_validation_status=effective_country_status,
            has_contact=bool(candidate.get("email") or candidate.get("phone")),
            total_score=int(candidate.get("total_score") or 0),
        )
        website = str(candidate.get("website") or (f"https://{domain}/" if domain else "")).strip()
        changed = _enrich_existing_prospect(
            conn,
            candidate_id=candidate["id"], run_id=run_id,
            q={"query": "[existing prospect cached evidence rescan]", "product_code": None, "query_type": "existing_prospect_rescan"},
            result={
                "title": candidate.get("company_name"),
                "url": website,
                "source_url": website,
                "description": "Cached website evidence rescan for newly selected products",
                "provider": "existing_prospect_cached_scan",
            },
            source_url=website, domain=domain, country=country, research=research,
            match_rows=match_rows, country_validation=effective_country_validation, buyer_fit=buyer_fit,
            ctype=ctype, priority=priority, evidence_gen=evidence_gen, match_gen=match_gen,
            scope_codes=scope_codes, category_opportunities=category_opportunities,
        )
        if changed:
            summary["enriched"] += 1
            funnel_stats["existing_prospect_proactive_enriched"] += 1
            funnel_stats["existing_prospect_enriched"] += 1
        else:
            summary["already_matched"] += 1
            funnel_stats["existing_prospect_proactive_already_matched"] += 1
            funnel_stats["existing_prospect_already_matched"] += 1
    conn.commit()
    return summary


def enabled_exhibition_sources(conn) -> list[dict]:
    try:
        rows=conn.execute("SELECT * FROM discovery_providers WHERE provider_type='exhibition_directory' AND is_enabled=1 ORDER BY provider_id").fetchall()
    except Exception:
        return []
    out=[]
    for row in rows:
        d=dict(row)
        try: d["config"]=json.loads(d.get("config_json") or "{}")
        except (TypeError,json.JSONDecodeError): d["config"]={}
        out.append(d)
    return out


def exhibition_results(
    conn, *, country: str, product_codes: list[str], discoverer=None,
    source_stats: dict | None = None, allowed_source_ids: set[str] | None = None,
) -> list[dict]:
    discover=discoverer or PEX.discover; out=[]
    if source_stats is not None:
        out.extend(PSPILOT.collect_enabled_source_results(
            conn, source_type="exhibition", country=country,
            product_codes=product_codes, stats=source_stats,
            direct_discoverer=discover, allowed_source_ids=allowed_source_ids,
        ))
    if isinstance(source_stats,PSPILOT.AutonomousStats):return out
    for provider in enabled_exhibition_sources(conn):
        urls=(provider.get("config") or {}).get("directory_urls") or []
        try: rows=discover(directory_urls=urls,country=country,product_codes=product_codes,limit=PEX.DEFAULT_LIMIT)
        except Exception: continue
        for row in rows:
            row=dict(row); row["provider_id"]=provider["provider_id"]; out.append(row)
    return out


def enabled_association_sources(conn) -> list[dict]:
    try:
        rows=conn.execute("SELECT * FROM discovery_providers WHERE provider_type='association_directory' AND is_enabled=1 ORDER BY provider_id").fetchall()
    except Exception:
        return []
    out=[]
    for row in rows:
        d=dict(row)
        try: d["config"]=json.loads(d.get("config_json") or "{}")
        except (TypeError,json.JSONDecodeError): d["config"]={}
        out.append(d)
    return out

def association_results(
    conn, *, country: str, product_codes: list[str], discoverer=None,
    source_stats: dict | None = None, allowed_source_ids: set[str] | None = None,
) -> list[dict]:
    discover=discoverer or PAS.discover; out=[]
    if source_stats is not None:
        out.extend(PSPILOT.collect_enabled_source_results(
            conn, source_type="association", country=country,
            product_codes=product_codes, stats=source_stats,
            direct_discoverer=discover, allowed_source_ids=allowed_source_ids,
        ))
    if isinstance(source_stats,PSPILOT.AutonomousStats):return out
    for provider in enabled_association_sources(conn):
        urls=(provider.get("config") or {}).get("directory_urls") or []
        try: rows=discover(directory_urls=urls,country=country,product_codes=product_codes,limit=PAS.DEFAULT_LIMIT)
        except Exception: continue
        for row in rows:
            row=dict(row); row["provider_id"]=provider["provider_id"]; out.append(row)
    return out


def public_directory_results(
    conn, *, country: str, product_codes: list[str], discoverer=None,
    source_stats: dict | None = None, allowed_source_ids: set[str] | None = None,
) -> list[dict]:
    """DS-09 public-directory sources use the same bounded Buyer funnel."""
    discover=discoverer or PAS.discover
    if source_stats is None:
        return []
    return PSPILOT.collect_enabled_source_results(
        conn, source_type="public_directory", country=country,
        product_codes=product_codes, stats=source_stats,
        direct_discoverer=discover, allowed_source_ids=allowed_source_ids,
    )


def trade_source_results(
    conn, *, country: str, product_codes: list[str],
    source_stats: dict | None = None, allowed_source_ids: set[str] | None = None,
) -> list[dict]:
    """DS-09 trade-council/company sources; trade signals remain evidence-only."""
    if source_stats is None:
        return []
    return PSPILOT.collect_enabled_source_results(
        conn, source_type="trade", country=country,
        product_codes=product_codes, stats=source_stats,
        allowed_source_ids=allowed_source_ids,
    )


def create_run(
    conn, *, product_codes: list[str], country: str, candidate_limit: int | None = None,
    created_by: str = "manual_api", acquisition_run_id: str | None = None,
    strategy_context: dict | None = None,
) -> dict:
    import prospect_lookalike_v3 as LOOK
    lookalike=created_by==LOOK.ORIGIN
    if lookalike:
        if not conn.in_transaction:
            raise ValueError("Lookalike pilot requires serialized authorization transaction")
        profile_id=str((strategy_context or {}).get("lookalike_profile_id") or "")
        if (strategy_context or {}).get("manual_confirmed") is not True:
            raise ValueError("Lookalike pilot requires manual confirmation")
        pilot=LOOK.plan(conn,profile_id,country)
        if not pilot["eligible"]:raise ValueError("Lookalike pilot blocked: "+", ".join(pilot["blocked_by"]))
        if conn.execute("SELECT 1 FROM discovery_runs WHERE status IN ('pending','running') LIMIT 1").fetchone():
            raise ValueError("Existing Discovery run is active")
        product_codes=pilot["product_codes"]
        candidate_limit=LOOK.MAX_CANDIDATES
        # No caller-supplied overlays or seed text enter runtime.
        strategy_context={"lookalike_v3":{"version":LOOK.VERSION,"profile_id":profile_id,
            "seed_lineage":pilot["lineage"],"manual_confirmed":True,"score_bonus":0,
            "max_queries":LOOK.MAX_QUERIES,"candidate_cap":LOOK.MAX_CANDIDATES},
            "supply_recovery":{"web_search_only":True}}
    else:
        PSET.seed_defaults(conn)
    cset=PSET.country_setting(conn,country)
    if not cset or not int(cset.get("is_enabled") or 0):
        raise ValueError(f"Discovery country is not enabled: {country}")
    products = PDS.load_active_products(conn, product_codes)
    found_codes = {x["product_code"] for x in products}
    missing = [x for x in product_codes if x not in found_codes]
    if missing:
        raise ValueError("inactive/unknown product: " + ", ".join(missing))
    v3_icp=created_by=="daily_acquisition" or lookalike
    if v3_icp:
        queries=pilot["queries"] if lookalike else ICP.plan(conn,country,product_codes)
        strategy_context=dict(strategy_context or {})
        strategy_context["v3_buyer_icp"]={"version":ICP.VERSION,"enabled":True,
            "seed_product_codes":list(product_codes),"matching_catalog":"all_active",
            "catalog_count":len(ICP.active_catalog(conn)),
            "planned_scenes":list(dict.fromkeys(q["buyer_icp"] for q in queries)),
            "no_purchase_inference":True}
    else:
        queries = PDS.generate_search_queries(conn, product_codes, country)
    experiment = (strategy_context or {}).get("weekend_experiment") or {}
    qg04 = (strategy_context or {}).get("qg04_quality") or {}
    if qg04.get("enabled"):
        experiment = qg04
    qg05 = (strategy_context or {}).get("qg05_feedback") or {}
    if qg05.get("enabled"):
        experiment = qg05
    if experiment.get("enabled") and not v3_icp:
        types = [str(x) for x in experiment.get("query_priority") or []]
        rank = {kind: i for i,kind in enumerate(types)}
        queries.sort(key=lambda q:rank.get(str(q.get("query_type") or ""),len(rank)))
    if v3_icp and ((strategy_context or {}).get("qg11_buyer_supply") or {}).get("enabled"):
        strategy_context["qg11_buyer_supply"]={**strategy_context["qg11_buyer_supply"],"actual_probe":{"applied":False,"reason":"superseded_by_v3_scene_rotation"}}
    elif ((strategy_context or {}).get("qg11_buyer_supply") or {}).get("enabled"):
        queries,probe=QG11.diversify_queries(
            conn,country=country,product_codes=product_codes,queries=queries
        )
        strategy_context=dict(strategy_context or {})
        strategy_context["qg11_buyer_supply"]={
            **dict(strategy_context.get("qg11_buyer_supply") or {}),
            "actual_probe":probe,
        }
    if created_by=="daily_acquisition" or ((strategy_context or {}).get("qg06_novelty") or {}).get("enabled"):
        novelty=QG06.query_decision(
            conn,country=country,product_codes=product_codes,queries=queries
        )
        queries=novelty["queries"]
        strategy_context=dict(strategy_context or {})
        if v3_icp:
            strategy_context["v3_buyer_icp"]["selected_query_count"]=len(queries)
            strategy_context["v3_buyer_icp"]["selected_scenes"]=list(dict.fromkeys(q["buyer_icp"] for q in queries))
        strategy_context["qg06_novelty"]={
            **dict(strategy_context.get("qg06_novelty") or {}),
            "enabled":True,
            "novel_query_count":novelty["novel_count"],
            "recently_used_query_count":novelty["recently_used_count"],
            "all_recently_searched":novelty["all_recently_searched"],
            "search_query_cap":novelty["max_probe_queries"],
            "actual_recent_executions":novelty["recent"],
            "source_only":novelty["source_only"],
        }
    # Only scheduled CRM Discovery consumes real conversion-based feedback.
    # One adjacent swap, no extra query, budget, country, or source mutations.
    query_feedback=(strategy_context or {}).get("query_conversion_feedback") or {}
    if created_by=="daily_acquisition" and not v3_icp and query_feedback.get("status")=="measured":
        import prospect_conversion_source_feedback as CONVERSION_FEEDBACK
        queries, changed=CONVERSION_FEEDBACK.bounded_query_reorder(
            queries,query_feedback.get("directions") or {}
        )
        strategy_context=dict(strategy_context or {})
        strategy_context["query_conversion_feedback"]={
            **dict(query_feedback),
            "applied":bool(changed),
            "query_count_unchanged":True,
        }
    settings_snapshot=PSET.new_run_snapshot(conn)
    effective_candidate_limit = (
        MAX_CANDIDATES_PER_RUN
        if candidate_limit is None
        else max(1, min(int(candidate_limit), MAX_CANDIDATES_PER_RUN))
    )
    progress = {"candidate_limit": effective_candidate_limit}
    if strategy_context:
        progress["strategy_context"] = strategy_context
    run_id = IdGen(conn, "discovery_runs", "DRN").next()
    now = now_str()
    conn.execute(
        """INSERT INTO discovery_runs
           (id,product_scope,country_scope,created_by,acquisition_run_id,
            queries_json,settings_snapshot_json,progress_json,status,started_at,
            found_companies,new_candidates,qualified_candidates)
           VALUES(?,?,?,?,?,?,?,?, 'pending', ?,0,0,0)""",
        (
            run_id,
            json.dumps(product_codes, ensure_ascii=False),
            json.dumps([country], ensure_ascii=False),
            str(created_by or "manual_api"),
            acquisition_run_id,
            json.dumps(queries, ensure_ascii=False),
            json.dumps(settings_snapshot, ensure_ascii=False),
            json.dumps(progress, ensure_ascii=False),
            now,
        ),
    )
    conn.commit()
    return {
        "id": run_id, "queries": queries, "products": products, "country": country,
        "settings_snapshot": settings_snapshot,
        "candidate_limit": effective_candidate_limit,
        "created_by": str(created_by or "manual_api"),
        "acquisition_run_id": acquisition_run_id,
        "strategy_context": strategy_context,
    }


MAX_QUERIES_PER_BATCH = 1
MAX_RETRIES_PER_BATCH = 1
MAX_WEBSITE_RESEARCH_PER_QUERY = 3
MAX_SPARSE_SITE_RETRIES = 2


def _load_json(raw, default):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def _persisted_run_counts(conn, run_id: str, qualified_threshold: int | None = None) -> tuple[int, int]:
    if qualified_threshold is None:
        row=conn.execute("SELECT settings_snapshot_json FROM discovery_runs WHERE id=?",(run_id,)).fetchone()
        snap=_load_json(row["settings_snapshot_json"], {}) if row else {}
        qualified_threshold=int((snap.get("core") or {}).get("qualified_threshold") or 60)
    row=conn.execute("""SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN total_score>=? THEN 1 ELSE 0 END),0) q
                        FROM prospect_candidates WHERE discovery_run_id=?""",(qualified_threshold,run_id)).fetchone()
    return int(row["n"] or 0), int(row["q"] or 0)


def _run_lock_path(conn, run_id: str) -> str:
    import database_access as DB_ACCESS
    if DB_ACCESS.db_dialect(conn) == "postgresql":
        dbfile = (
            "postgresql:"
            + str(os.environ.get("CRM_PG_DATABASE") or "lanjing_crm")
            + ":"
            + str(os.environ.get("CRM_PG_SCHEMA") or "lanjing_crm")
        )
    else:
        dbrow = conn.execute("PRAGMA database_list").fetchone()
        if dbrow is None:
            dbfile = "memory"
        elif isinstance(dbrow, (tuple, list)):
            dbfile = str((dbrow[2] if len(dbrow) > 2 else "") or "memory")
        else:
            dbfile = str(dbrow["file"] or "memory")
    digest = hashlib.sha256((dbfile + "|" + run_id).encode()).hexdigest()[:20]
    return os.path.join(tempfile.gettempdir(), f"luoke-discovery-{digest}.lock")


def _save_progress(conn, run_id: str, *, status: str, found: int, created: int,
                   qualified: int, intent_stats: dict, funnel_stats: dict,
                   progress: dict, errors: list[str], completed: bool = False):
    persisted_created,persisted_qualified=_persisted_run_counts(conn,run_id)
    created=max(int(created),persisted_created); qualified=max(int(qualified),persisted_qualified)
    funnel_stats["candidate_created"]=max(int(funnel_stats.get("candidate_created") or 0),persisted_created)
    funnel_stats["qualified_created"]=max(int(funnel_stats.get("qualified_created") or 0),persisted_qualified)
    conn.execute(
        """UPDATE discovery_runs SET status=?,completed_at=?,found_companies=?,new_candidates=?,
           qualified_candidates=?,intent_stats_json=?,funnel_stats_json=?,progress_json=?,error=? WHERE id=?""",
        (
            status, now_str() if completed else None, found, created, qualified,
            json.dumps(intent_stats, ensure_ascii=False), json.dumps(funnel_stats, ensure_ascii=False),
            json.dumps(progress, ensure_ascii=False), "\n".join(errors[-20:]) if errors else None, run_id,
        ),
    )
    conn.commit()


def _learning_adjusted_research_budget(base: int, progress: dict) -> dict[str, Any]:
    configured = max(1, min(int(base or 3), 8))
    context = progress.get("strategy_context") if isinstance(progress, dict) else None
    context = context if isinstance(context, dict) else {}
    learning = context.get("research_budget")
    learning = learning if isinstance(learning, dict) else {}
    delta = 0
    if str(learning.get("status") or "") == "stable_budget_ready":
        try:
            delta = int(learning.get("runtime_delta") or 0)
        except (TypeError, ValueError):
            delta = 0
    delta = max(-1, min(1, delta))
    effective = max(1, min(8, configured + delta))
    return {
        "configured_base": configured,
        "runtime_delta": delta,
        "effective_base": effective,
        "learning_version": learning.get("version"),
        "learning_status": learning.get("status"),
        "mutates_settings": False,
    }


def _bounded_source_result_reorder(results: list[dict], directions: dict[str, str]) -> list[dict]:
    """Move a source result by at most one adjacent slot; never suppress a source."""
    ordered = list(results)
    moved = set()

    def key(index: int, row: dict) -> str:
        return f"{index}:{row.get('url') or row.get('title') or ''}"

    def source(row: dict) -> str:
        return str(row.get("provider_id") or row.get("provider") or "").strip()

    indexed = [(i, row) for i, row in enumerate(ordered)]
    for index in range(1, len(indexed)):
        current = indexed[index]
        previous = indexed[index - 1]
        ck, pk = key(*current), key(*previous)
        if (
            ck not in moved and pk not in moved
            and directions.get(source(current[1])) == "increase"
        ):
            indexed[index - 1], indexed[index] = current, previous
            moved.update({ck, pk})
    for index in range(len(indexed) - 2, -1, -1):
        current = indexed[index]
        following = indexed[index + 1]
        ck, fk = key(*current), key(*following)
        if (
            ck not in moved and fk not in moved
            and directions.get(source(current[1])) == "decrease"
        ):
            indexed[index], indexed[index + 1] = following, current
            moved.update({ck, fk})
    return [row for _original_index, row in indexed]


def _execute_run_batch_unlocked(conn, run_id: str, *, searcher=None, researcher=None,
                                max_queries: int = MAX_QUERIES_PER_BATCH) -> dict:
    search_fn = searcher or PWS.search
    research_fn = researcher or PWR.research_website
    row = conn.execute("SELECT * FROM discovery_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        raise KeyError(run_id)
    run = dict(row)
    if run["status"] not in {"pending", "running", "failed"}:
        raise ValueError(f"run is not executable from status={run['status']}")

    scope_codes=json.loads(run["product_scope"] or "[]")
    placeholders=",".join("?" for _ in scope_codes)
    products=[dict(r) for r in conn.execute(f"SELECT * FROM discovery_products WHERE product_code IN ({placeholders}) ORDER BY product_code",scope_codes)] if scope_codes else []
    products_by_code={str(p.get("product_code") or ""):p for p in products}
    settings_snapshot=_load_json(run.get("settings_snapshot_json"), {})
    core=dict(PSET.DEFAULT_CORE); core.update((settings_snapshot.get("core") or {}))
    qualified_threshold=int(core.get("qualified_threshold") or 60)
    configured_research_budget=max(1,min(int(core.get("website_research_budget") or 3),8))
    country_scope = json.loads(run["country_scope"] or "[]")
    country = country_scope[0] if country_scope else ""
    queries = json.loads(run["queries_json"] or "[]")
    progress = _load_json(run.get("progress_json"), {})
    research_budget_context = _learning_adjusted_research_budget(configured_research_budget, progress)
    research_budget_base = int(research_budget_context["effective_base"])
    progress["research_budget_runtime"] = research_budget_context
    candidate_limit = max(
        1,
        min(
            int(progress.get("candidate_limit") or MAX_CANDIDATES_PER_RUN),
            MAX_CANDIDATES_PER_RUN,
        ),
    )
    progress["candidate_limit"] = candidate_limit
    strategy_context = progress.get("strategy_context")
    strategy_context = strategy_context if isinstance(strategy_context, dict) else {}
    import prospect_lookalike_v3 as LOOK
    lookalike=run.get("created_by")==LOOK.ORIGIN
    if lookalike:
        cfg=strategy_context.get("lookalike_v3") or {}
        ready=LOOK.build(conn)
        profile=next((x for x in ready["profiles"] if x["profile_id"]==cfg.get("profile_id")),None)
        if (not ready["ready"] or not profile or LOOK.region(country)!=profile["region"]
                or not (PSET.country_setting(conn,country) or {}).get("is_enabled")
                or cfg.get("manual_confirmed") is not True
                or not LOOK.budget(conn,exclude_run=run_id)["available"]):
            conn.execute("UPDATE discovery_runs SET status='failed',error=?,completed_at=? WHERE id=?",
                         ("lookalike maturity/authorization/budget no longer valid",now_str(),run_id))
            conn.commit()
            return {"id":run_id,"status":"failed","errors":["lookalike_gate_changed"],"new_candidates":int(run.get("new_candidates") or 0)}
        candidate_limit=min(candidate_limit,LOOK.MAX_CANDIDATES)
        progress["candidate_limit"]=candidate_limit
        queries=queries[:LOOK.MAX_QUERIES]
        research_budget_base=min(research_budget_base,LOOK.MAX_RESEARCH_PER_QUERY)
    seed_products=products
    buyer_scene_mode=(run.get("created_by")=="daily_acquisition" or lookalike) and bool((strategy_context.get("v3_buyer_icp") or {}).get("enabled"))
    if buyer_scene_mode:
        products=ICP.active_catalog(conn)
        products_by_code={str(p["product_code"]):p for p in products}
    source_directions = {
        str(key): str(value) for key, value in dict(strategy_context.get("source_directions") or {}).items()
        if str(value) in {"increase", "decrease"}
    }
    source_pilot_cfg = strategy_context.get("source_pilot")
    source_pilot_cfg = source_pilot_cfg if isinstance(source_pilot_cfg, dict) else {}
    source_pilot_enabled = bool(source_pilot_cfg.get("enabled"))
    source_result_cap = PSPILOT.PILOT_SOURCE_RESULT_CAP
    if source_pilot_enabled:
        try:
            source_result_cap = max(
                1,
                min(
                    PSPILOT.PILOT_SOURCE_RESULT_CAP,
                    int(source_pilot_cfg.get("source_result_cap") or PSPILOT.PILOT_SOURCE_RESULT_CAP),
                ),
            )
        except (TypeError, ValueError):
            source_result_cap = PSPILOT.PILOT_SOURCE_RESULT_CAP
    allowed_source_ids = {
        str(x) for x in (source_pilot_cfg.get("source_ids") or []) if str(x)
    }
    supply_recovery_cfg = strategy_context.get("supply_recovery")
    supply_recovery_cfg = supply_recovery_cfg if isinstance(supply_recovery_cfg, dict) else {}
    web_search_only = bool(supply_recovery_cfg.get("web_search_only"))
    source_pilot_stats = progress.get("source_pilot_stats")
    source_pilot_stats = source_pilot_stats if isinstance(source_pilot_stats, dict) else {}
    if run.get("created_by")=="daily_acquisition":
        source_pilot_stats=PSPILOT.AutonomousStats(source_pilot_stats)
    progress["source_pilot_stats"] = source_pilot_stats
    progress["source_pilot_runtime"] = {
        "enabled": source_pilot_enabled,
        "source_result_cap": source_result_cap,
        "allowed_source_ids": sorted(allowed_source_ids),
        "runtime_mode": source_pilot_cfg.get("runtime_mode"),
        "portfolio_tier": source_pilot_cfg.get("portfolio_tier"),
    }
    pilot_max_queries_total = len(queries)
    if source_pilot_enabled:
        try:
            pilot_max_queries_total = max(
                1, min(len(queries), int(source_pilot_cfg.get("max_queries_total") or 1))
            )
        except (TypeError, ValueError):
            pilot_max_queries_total = 1
    progress["source_allocation_runtime"] = {
        "directions": source_directions,
        "max_position_shift": 1,
        "suppresses_sources": False,
        "mutates_settings": False,
    }
    next_index = int(progress.get("next_query_index") or 0)
    effective_query_count = pilot_max_queries_total if source_pilot_enabled else len(queries)
    weekend_exp = (strategy_context.get("weekend_experiment") or {})
    if weekend_exp.get("enabled"):
        effective_query_count=min(
            effective_query_count,
            max(1,min(int(weekend_exp.get("query_limit") or 2),4)),
        )
    quality = strategy_context.get("qg04_quality") or {}
    if quality.get("enabled") and quality.get("search_query_cap"):
        effective_query_count=min(
            effective_query_count,
            max(1,min(int(quality["search_query_cap"]),4)),
        )
    feedback = strategy_context.get("qg05_feedback") or {}
    if feedback.get("enabled") and feedback.get("search_query_cap"):
        effective_query_count=min(
            effective_query_count,
            max(1,min(int(feedback["search_query_cap"]),4)),
        )
    novelty=strategy_context.get("qg06_novelty") or {}
    if novelty.get("enabled") and novelty.get("search_query_cap"):
        effective_query_count=min(
            effective_query_count,
            max(1,min(int(novelty["search_query_cap"]),4)),
        )
    if next_index >= effective_query_count:
        progress["done"] = True
        progress["remaining_queries"] = 0
        _save_progress(
            conn, run_id, status="completed",
            found=int(run.get("found_companies") or 0),
            created=int(run.get("new_candidates") or 0),
            qualified=int(run.get("qualified_candidates") or 0),
            intent_stats=_load_json(run.get("intent_stats_json"), {}),
            funnel_stats=_load_json(run.get("funnel_stats_json"), {}) or _new_funnel_stats(),
            progress=progress, errors=list(progress.get("errors") or []), completed=True,
        )
        return {"id": run_id, "status": "completed", "progress": progress,
                "found_companies": int(run.get("found_companies") or 0),
                "new_candidates": int(run.get("new_candidates") or 0),
                "qualified_candidates": int(run.get("qualified_candidates") or 0),
                "intent_stats": _load_json(run.get("intent_stats_json"), {}),
                "funnel_stats": _load_json(run.get("funnel_stats_json"), {}), "errors": []}
    if run["status"] != "running":
        conn.execute(
            "UPDATE discovery_runs SET status='running',started_at=COALESCE(started_at,?),completed_at=NULL,error=NULL WHERE id=?",
            (now_str(), run_id),
        )
        conn.commit()

    candidate_gen = IdGen(conn, "prospect_candidates", "PRO")
    evidence_gen = IdGen(conn, "prospect_evidence", "PEV")
    match_gen = IdGen(conn, "prospect_product_matches", "PMT")
    found = int(run.get("found_companies") or 0)
    persisted_created,persisted_qualified=_persisted_run_counts(conn,run_id,qualified_threshold)
    created = max(int(run.get("new_candidates") or 0),persisted_created)
    qualified = max(int(run.get("qualified_candidates") or 0),persisted_qualified)
    errors: list[str] = list(progress.get("errors") or [])
    seen_domains: set[str] = set(progress.get("seen_domains") or [])
    sparse_retry_counts: dict[str, int] = {
        str(k): int(v or 0) for k, v in dict(progress.get("sparse_retry_counts") or {}).items()
    }
    intent_stats = _load_json(run.get("intent_stats_json"), {}) or _new_intent_stats(queries)
    funnel_stats = _load_json(run.get("funnel_stats_json"), {}) or _new_funnel_stats()
    for q in queries:
        _intent_bucket(intent_stats, q.get("query_type"))
    for field in FUNNEL_FIELDS:
        funnel_stats.setdefault(field, 0)
    funnel_stats["candidate_created"]=max(int(funnel_stats.get("candidate_created") or 0),persisted_created)
    funnel_stats["qualified_created"]=max(int(funnel_stats.get("qualified_created") or 0),persisted_qualified)
    if lookalike:
        progress["existing_prospect_rescan_done"]=True
    if not progress.get("existing_prospect_rescan_done"):
        rescan = _proactively_enrich_existing_prospects(
            conn, run_id=run_id, country=country, products=seed_products,
            evidence_gen=evidence_gen, match_gen=match_gen, funnel_stats=funnel_stats,
        )
        progress["existing_prospect_rescan_done"] = True
        progress["existing_prospect_rescan"] = rescan
        _save_progress(
            conn, run_id, status="running", found=found, created=created, qualified=qualified,
            intent_stats=intent_stats, funnel_stats=funnel_stats, progress=progress, errors=errors,
        )

    query_outcomes=list(progress.get("v3_query_outcomes") or [])
    auto=run.get("created_by")=="daily_acquisition"
    recent_queries=QG06.recent_executed(conn,country=country,product_codes=scope_codes)["queries"] if auto or lookalike else {}
    executed_this_run={QG06._normalized(x.get("query")) for x in query_outcomes if x.get("status")=="success"}
    pilot_attempted=set(progress.get("lookalike_attempted_indexes") or []) if lookalike else set()
    retry_count = 0
    total_retry_count = int(progress.get("retry_count") or 0)
    end_index = min(effective_query_count, next_index + max(1, int(max_queries)))

    try:
        for query_index in range(next_index, end_index):
            q = queries[query_index]
            if created >= candidate_limit:
                break
            search_deferred=False
            if lookalike:
                if query_index in pilot_attempted:
                    query_outcomes.append({"query":q["query"],**ICP.lineage(q),"status":"deferred_uncertain_prior_attempt"})
                    progress["next_query_index"]=query_index+1
                    progress["v3_query_outcomes"]=query_outcomes
                    _save_progress(conn,run_id,status="running",found=found,created=created,qualified=qualified,
                        intent_stats=intent_stats,funnel_stats=funnel_stats,progress=progress,errors=errors)
                    continue
                pilot_attempted.add(query_index)
                progress["lookalike_attempted_indexes"]=sorted(pilot_attempted)
                _save_progress(conn,run_id,status="running",found=found,created=created,qualified=qualified,
                    intent_stats=intent_stats,funnel_stats=funnel_stats,progress=progress,errors=errors)
            try:
                query_key=QG06._normalized(q["query"])
                search_deferred=bool(q.get("v3_source_only") or query_key in executed_this_run or
                    ((auto or lookalike) and query_key in recent_queries and not q.get("v3_repeat_probe")))
                if search_deferred:
                    results=[]
                    query_outcomes.append({"query":q["query"],**ICP.lineage(q),"status":"deferred_cooldown"})
                else:
                    results = list(search_fn(q["query"], limit=SEARCH_RESULTS_PER_QUERY) or [])
                    query_outcomes.append({"query":q["query"],**ICP.lineage(q),"status":"success","result_count":len(results),"fingerprint":LIFE.fingerprint([x.get("url") for x in results])})
                    executed_this_run.add(query_key)
            except Exception as exc:
                query_outcomes.append({"query":q["query"],**ICP.lineage(q),"status":"failed"})
                errors.append(f"search {q['query']}: {exc}")
                results=[]
            # Exhibition is an additional discovery source, never a shortcut around the funnel.
            # Run once on the first query so its bounded results flow through the exact same
            # host/domain dedup, website research, country/product/buyer scoring and Promotion guard.
            if query_index == 0 and not web_search_only and (not auto or source_pilot_enabled):
                allowed = allowed_source_ids if allowed_source_ids else None
                source_rows=[]
                for source_kind, collector in (("exhibition",exhibition_results),("association",association_results),
                                               ("public_directory",public_directory_results),("trade",trade_source_results)):
                    try:
                        source_rows.extend(collector(conn,country=country,product_codes=[p["product_code"] for p in products],
                            source_stats=source_pilot_stats if source_pilot_enabled else None,allowed_source_ids=allowed))
                    except Exception as exc:
                        errors.append(f"source {source_kind}: {type(exc).__name__}: {exc}"[:300])
                if auto:
                    for offered in source_rows:
                        offered_bucket=PSPILOT.bucket_for_result(source_pilot_stats,offered)
                        if offered_bucket is not None:
                            offered_bucket["offered_rows"]=int(offered_bucket.get("offered_rows") or 0)+1
                if source_pilot_enabled:
                    source_rows = __import__("prospect_multisource_v3").fair_source_rows(source_rows,source_result_cap) if auto else source_rows[:source_result_cap]
                if source_pilot_enabled and bool(source_pilot_cfg.get("source_first", True)):
                    results = source_rows + list(results)
                else:
                    results = list(results) + source_rows
            bucket = _intent_bucket(intent_stats, q.get("query_type"))
            bucket["search_results"] += len(results)
            funnel_stats["search_result"] += len(results)
            first_commercial = any(
                not _excluded_host(_host(x.get("url") or ""))
                and _commercial_search_result(x, _host(x.get("url") or ""), q.get("query_type"),buyer_scene=buyer_scene_mode)
                for x in results
            )
            if (
                not first_commercial
                and not search_deferred
                and not q.get("v3_repeat_probe")
                and not q.get("intent_version")==ICP.VERSION
                and retry_count < MAX_RETRIES_PER_BATCH
                # Bounded weekend exploration: a normal 4-query probe may
                # issue ONE additional alternative query across all batches,
                # not one retry after each low-quality result.
                and (
                    not (weekend_exp.get("enabled") or quality.get("enabled")
                         or feedback.get("enabled") or novelty.get("enabled"))
                    or total_retry_count < 1
                )
                and q.get("query_type") in RETRY_QUERY_TYPES
            ):
                retry_query = PDS.generate_retry_query(q["query"], q.get("query_type"), country)
                if retry_query and QG06._normalized(retry_query)!=QG06._normalized(q["query"]) and (not auto or (QG06._normalized(retry_query) not in recent_queries and QG06._normalized(retry_query) not in executed_this_run)):
                    retry_count += 1
                    total_retry_count += 1
                    try:
                        retry_rows = list(search_fn(retry_query, limit=SEARCH_RESULTS_PER_QUERY) or [])
                        executed_this_run.add(QG06._normalized(retry_query))
                        query_outcomes.append({"query":retry_query,**ICP.lineage(q),"retry_of":q["query"],"status":"success","result_count":len(retry_rows),"fingerprint":LIFE.fingerprint([x.get("url") for x in retry_rows])})
                        for row2 in retry_rows:
                            row2.setdefault("retry_of", q["query"])
                        results = list(results) + list(retry_rows)
                        bucket["search_results"] += len(retry_rows)
                        funnel_stats["search_result"] += len(retry_rows)
                    except Exception as exc:
                        query_outcomes.append({"query":retry_query,"status":"failed"})
                        errors.append(f"search retry {retry_query}: {exc}")
            results = _bounded_source_result_reorder(list(results), source_directions)
            if source_pilot_enabled:
                results = PSPILOT.reorder_by_prefilter(
                    list(results),
                    target_country=country,
                    product_codes=[str(p["product_code"]) for p in products],
                )
            found += len(results)
            query_outcome_idx = (
                len(query_outcomes) - 1
                if (not search_deferred and query_outcomes and query_outcomes[-1].get("status") == "success")
                else None
            )
            query_duplicate_hits = 0
            researched_this_query = 0
            query_research_budget = _effective_research_budget(research_budget_base, list(results), q.get("query_type"),buyer_scene=buyer_scene_mode)
            if source_pilot_enabled:
                pilot_rows_in_query = sum(1 for r in results if r.get("source_id"))
                if pilot_rows_in_query > query_research_budget:
                    query_research_budget = min(pilot_rows_in_query, PSPILOT.PILOT_SOURCE_RESULT_CAP)
            if lookalike:query_research_budget=min(query_research_budget,LOOK.MAX_RESEARCH_PER_QUERY)
            researched_existing_this_query = 0
            import prospect_multisource_v3 as MS
            for result in results:
                if created >= candidate_limit:
                    break
                source_bucket = PSPILOT.bucket_for_result(source_pilot_stats, result)
                if auto and source_bucket is not None:
                    source_bucket["evaluated_rows"]=int(source_bucket.get("evaluated_rows") or 0)+1
                source_url = str(result.get("url") or "").strip()
                domain = _host(source_url)
                if not domain:
                    funnel_stats["excluded_host"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "identity_rejected")
                    continue
                if domain in seen_domains:
                    attached=MS.preserve_touch(conn,result,country=country,run_id=run_id,query=q.get("query"),evidence_gen=evidence_gen)
                    if attached:funnel_stats["v3_assisted_source_touches"]=int(funnel_stats.get("v3_assisted_source_touches") or 0)+1
                    MS.note_dedup(source_bucket,result,disposition="same_run_domain_dedup")
                    funnel_stats["duplicate_domain_in_run"] += 1
                    query_duplicate_hits += 1
                    PSPILOT.bump(source_pilot_stats, result, "deduped")
                    continue
                if _excluded_host(domain):
                    funnel_stats["excluded_host"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "identity_rejected")
                    continue
                company_name = _company_name_from_result(result.get("title") or "", domain)
                if PDS.company_identity_quality(company_name, domain).get("platform_signal"):
                    seen_domains.add(domain)
                    funnel_stats["directory_or_portal"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "identity_rejected")
                    continue
                if result.get("source_type") not in {"exhibition_directory", "association_directory","public_directory","trade_directory","trade_council_directory"} and not _commercial_search_result(result, domain, q.get("query_type"),buyer_scene=buyer_scene_mode):
                    funnel_stats["noncommercial_result"] += 1
                    continue
                bucket["commercial_pass"] += 1
                website = f"https://{domain}/"
                dedup = PDS.dedup_candidate(conn, company_name=company_name, website=website)
                existing_prospect_id = None
                if dedup["status"] == "existing_crm_customer":
                    MS.note_dedup(source_bucket,result,disposition="existing_crm_customer",customer_id=dedup.get("crm_customer_id"))
                    funnel_stats["existing_prospect_or_crm"] += 1
                    funnel_stats["existing_crm_customer"] += 1
                    query_duplicate_hits += 1
                    PSPILOT.bump(source_pilot_stats, result, "deduped")
                    seen_domains.add(domain)
                    continue
                if source_bucket is not None and source_pilot_enabled:
                    prefilter = PSPILOT.prefilter_result(
                        source_pilot_stats,
                        result,
                        target_country=country,
                        product_codes=[str(p["product_code"]) for p in products],
                    )
                    result["source_prefilter"] = prefilter
                    if prefilter.get("decision") == "reject":
                        # Source-specific rejection is not a company-wide identity verdict.
                        continue
                if dedup["status"] == "possible_duplicate":
                    existing_prospect_id = dedup.get("prospect_id")
                    isolated=conn.execute("""SELECT 1 FROM prospect_candidates pc JOIN discovery_runs dr
                        ON dr.id=pc.discovery_run_id WHERE pc.id=? AND dr.created_by='lookalike_pilot'""",(existing_prospect_id,)).fetchone()
                    if lookalike or isolated:
                        funnel_stats["existing_prospect_or_crm"]+=1
                        query_duplicate_hits += 1
                        seen_domains.add(domain)
                        continue
                    attached=MS.preserve_touch(conn,result,country=country,run_id=run_id,query=q.get("query"),evidence_gen=evidence_gen,candidate_id=existing_prospect_id)
                    if attached:funnel_stats["v3_assisted_source_touches"]=int(funnel_stats.get("v3_assisted_source_touches") or 0)+1
                    MS.note_dedup(source_bucket,result,disposition="existing_prospect",candidate_id=existing_prospect_id)
                    existing = conn.execute(
                        "SELECT discovery_status,crm_customer_id FROM prospect_candidates WHERE id=?",
                        (existing_prospect_id,),
                    ).fetchone()
                    if not existing or existing["discovery_status"] in {"rejected", "promoted_to_crm"} or existing["crm_customer_id"]:
                        funnel_stats["existing_prospect_or_crm"] += 1
                        query_duplicate_hits += 1
                        PSPILOT.bump(source_pilot_stats, result, "deduped")
                        if existing and (existing["discovery_status"] == "promoted_to_crm" or existing["crm_customer_id"]):
                            funnel_stats["existing_crm_customer"] += 1
                        seen_domains.add(domain)
                        continue
                    matched_codes = {
                        str(r["product_code"])
                        for r in conn.execute(
                            "SELECT product_code FROM prospect_product_matches WHERE candidate_id=?",
                            (existing_prospect_id,),
                        )
                    }
                    scope_set = {str(p["product_code"]) for p in seed_products}
                    if (buyer_scene_mode and matched_codes) or (scope_set and scope_set.issubset(matched_codes)):
                        funnel_stats["existing_prospect_or_crm"] += 1
                        funnel_stats["existing_prospect_already_matched"] += 1
                        query_duplicate_hits += 1
                        PSPILOT.bump(source_pilot_stats, result, "deduped")
                        seen_domains.add(domain)
                        continue
                    if researched_existing_this_query >= MAX_EXISTING_ENRICHMENTS_PER_QUERY:
                        funnel_stats["existing_enrichment_budget_skipped"] += 1
                        continue
                    researched_existing_this_query += 1
                else:
                    if researched_this_query >= query_research_budget:
                        # Do not poison cross-query dedup for a domain we never researched.
                        # A later intent/query may rank the same real company high enough to inspect.
                        funnel_stats["research_budget_skipped"] += 1
                        continue
                    researched_this_query += 1
                seen_domains.add(domain)
                try:
                    research = research_fn(website, products)
                    bucket["website_researched"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "researched")
                except Exception as exc:
                    errors.append(f"website {domain}: {exc}")
                    funnel_stats["website_fetch_failed"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "website_fetch_reject")
                    PSPILOT.bump(
                        source_pilot_stats, result, "funnel_rejected",
                        error=f"website {domain}: {exc}",
                    )
                    continue

                if buyer_scene_mode:
                    official_pages=research.get("pages") or []
                    if any(_host(str(page.get("url") or ""))!=domain for page in official_pages):
                        funnel_stats["cross_subject_evidence_rejected"]=int(funnel_stats.get("cross_subject_evidence_rejected") or 0)+1
                        PSPILOT.bump(source_pilot_stats,result,"identity_rejected")
                        continue
                    fetched_urls={str(page.get("url") or "") for page in official_pages}
                    valid_matches=[]
                    for m in research.get("matches") or []:
                        evidence=m.get("evidence") or []
                        if m.get("product_code") in products_by_code and evidence and all(
                            str(e.get("source_url") or "") in fetched_urls for e in evidence
                        ):
                            valid_matches.append(m)
                    research={**research,"matches":valid_matches}
                # Search titles are often product/category titles rather than company names.
                # Re-resolve identity from the researched homepage before the final dedup/write.
                company_name = _company_name_from_research(company_name, domain, research)
                if _looks_like_directory_or_portal_site(company_name, domain, research):
                    funnel_stats["directory_or_portal"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "identity_rejected")
                    continue
                if _looks_like_nonbuyer_service_site(company_name, domain, research):
                    funnel_stats["nonbuyer_service"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "nonbuyer_reject")
                    PSPILOT.bump(source_pilot_stats, result, "funnel_rejected")
                    continue
                country_validation = PDS.validate_candidate_country(country, domain, research)
                excluded_country = PDS.detect_hard_excluded_country(country_validation)
                if excluded_country["blocked"]:
                    funnel_stats["excluded_country"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "country_reject")
                    PSPILOT.bump(source_pilot_stats, result, "funnel_rejected")
                    continue
                if country_validation["status"] == "mismatch":
                    bucket["country_mismatch_filtered"] += 1
                    funnel_stats["country_mismatch"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "country_reject")
                    PSPILOT.bump(source_pilot_stats, result, "funnel_rejected")
                    continue
                research = _apply_sparse_site_search_fallback(
                    research, result, products, country_validation, q.get("product_code"), q.get("query_type"), country
                )
                if research.get("search_snippet_company_name"):
                    company_name = str(research["search_snippet_company_name"])[:160]
                if PDS.company_identity_quality(company_name, domain).get("platform_signal"):
                    funnel_stats["directory_or_portal"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "identity_rejected")
                    continue

                raw_match_rows = list(research.get("matches") or []) + list(
                    research.get("candidate_support_matches") or []
                )
                match_rows = _specific_product_matches(raw_match_rows)
                exact = any(m.get("match_type") == "strong" for m in match_rows)
                category = any(
                    m.get("match_type") == "medium" and int(m.get("match_score") or 0) >= 25
                    for m in match_rows
                )

                ctype = research.get("company_type")
                source_context_text = (
                    str(result.get("source_context_text") or "").strip()
                    if source_bucket is not None else ""
                )
                if source_bucket is not None:
                    source_email = str(result.get("email") or "").strip()
                    source_phone = str(result.get("phone") or "").strip()
                    if source_email:
                        research["emails"] = [source_email] + [
                            x for x in (research.get("emails") or []) if str(x).strip().lower() != source_email.lower()
                        ]
                    if source_phone:
                        research["phones"] = [source_phone] + [
                            x for x in (research.get("phones") or []) if str(x).strip() != source_phone
                        ]
                candidate_text = " ".join(
                    x for x in (
                        str(research.get("combined_text") or "").strip(),
                        str(research.get("candidate_support_text") or "").strip(),
                        source_context_text,
                    ) if x
                )
                source_ctype = PDS.classify_company_type(source_context_text) if source_context_text else None
                if ctype is None and source_ctype is not None:
                    ctype = source_ctype
                buyer_fit = PDS.classify_buyer_fit(candidate_text, ctype, raw_match_rows)
                scene_evidence=ICP.evidence_scene(research.get("pages")) if buyer_scene_mode else []
                if scene_evidence and buyer_fit.get("fit")=="unknown" and ctype in {None,"manufacturer"}:
                    buyer_fit={"fit":"target_buyer","reason":"官网明确自营下游制品生产，具体助剂采购尚未证实",
                               "signals":[e["output"] for e in scene_evidence[:4]]}
                if source_bucket is not None:
                    ctype, buyer_fit = _source_buyer_icp_profile(
                        source_type=result.get("source_type"),
                        country_status=country_validation.get("status"),
                        source_text=candidate_text,
                        company_type=ctype,
                        buyer_fit=buyer_fit,
                    )
                    # A structured source adapter may already have stronger role
                    # evidence than generic website text. Preserve that evidence
                    # instead of allowing page headings/industry words to turn a
                    # directory TRADER into a processor/target buyer.
                    source_company_type = str(result.get("source_company_type") or "").strip()
                    source_buyer_fit = str(result.get("source_buyer_fit") or "").strip()
                    if source_company_type in {"distributor", "trader"}:
                        ctype = source_company_type
                    if source_buyer_fit in {"target_buyer","distributor_buyer","mixed_peer_buyer","supplier_peer"} and not (buyer_scene_mode and buyer_fit.get("fit") in {"supplier_peer","industry_service_provider"}):
                        buyer_fit = {
                            "fit": source_buyer_fit,
                            "reason": result.get("source_buyer_fit_reason") or "structured source buyer-role evidence",
                            "signals": ["structured_source_buyer_role"],
                        }
                if buyer_fit["fit"] == "supplier_peer":
                    bucket["supplier_peer_filtered"] += 1
                    funnel_stats["supplier_peer"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "supplier_peer_reject")
                    PSPILOT.bump(source_pilot_stats, result, "funnel_rejected")
                    continue
                if buyer_fit["fit"] in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}:
                    bucket["buyer_fit_target"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "buyer_icp_pass")

                current_code = str(q.get("product_code") or "")
                current_category = str(
                    products_by_code.get(current_code, {}).get("category") or ""
                ).strip()
                current_raw_match = next(
                    (m for m in raw_match_rows if str(m.get("product_code") or "") == current_code),
                    None,
                )
                specific_categories = {
                    str(
                        products_by_code.get(str(m.get("product_code") or ""), {}).get("category") or ""
                    ).strip()
                    for m in match_rows
                }
                category_representatives: dict[str, dict] = {}
                for product in products:
                    category_name = str(product.get("category") or "").strip()
                    if category_name:
                        category_representatives.setdefault(category_name, product)

                category_opportunities = []
                opportunity_text = " ".join(
                    x for x in (
                        candidate_text,
                        str(result.get("description") or "").strip(),
                    ) if x
                )
                effective_opportunity_country = (
                    "likely" if research.get("search_snippet_country_clue")
                    else country_validation.get("status")
                )
                for category_name, representative in category_representatives.items():
                    if category_name in specific_categories:
                        continue
                    category_support_matches = [
                        m for m in raw_match_rows
                        if str(
                            products_by_code.get(str(m.get("product_code") or ""), {}).get("category") or ""
                        ).strip() == category_name
                    ]
                    positive_category_support = any(
                        str(m.get("match_type") or "") == "medium"
                        and 15 <= int(m.get("match_score") or 0) < 25
                        for m in category_support_matches
                    )
                    allow_broad = not buyer_scene_mode and category_name == current_category
                    category_opportunity = _category_opportunity_match(
                        product=representative,
                        buyer_fit=buyer_fit,
                        company_type=ctype,
                        country_status=effective_opportunity_country,
                        official_text=opportunity_text,
                        negative=bool(
                            allow_broad
                            and not positive_category_support
                            and current_raw_match
                            and current_raw_match.get("match_type") == "negative"
                        ),
                        support_matches=category_support_matches,
                    )
                    if category_opportunity:
                        category_opportunities.append(category_opportunity)
                        funnel_stats["category_opportunity_retained"] += 1

                candidate_signal = _candidate_signal_match(
                    buyer_fit=buyer_fit,
                    company_type=ctype,
                    country_status=effective_opportunity_country,
                    official_text=opportunity_text,
                )
                if not candidate_signal and scene_evidence and buyer_fit.get("fit")=="target_buyer" and effective_opportunity_country in {"confirmed","likely"}:
                    candidate_signal={"signal_type":"official_buyer_scene","signal_score":3,
                        "reason":"官网生产场景证据，保留为待研究买家；不证明任何助剂类别或具体牌号采购",
                        "signals":[e["output"] for e in scene_evidence[:4]],
                        "source_url":scene_evidence[0]["source_url"],"application_evidence":scene_evidence[:4]}
                if not candidate_signal and source_bucket is not None:
                    candidate_signal = _source_buyer_icp_signal(
                        source_type=result.get("source_type"),
                        buyer_fit=buyer_fit,
                        country_status=effective_opportunity_country,
                        source_text=" ".join(
                            x for x in (source_context_text, candidate_text) if x
                        ),
                    )
                    if candidate_signal:
                        funnel_stats["source_buyer_icp_retained"] += 1
                if candidate_signal:
                    funnel_stats["candidate_signal_retained"] += 1

                if not match_rows and not category_opportunities and not candidate_signal:
                    funnel_stats["no_worthy_product_match"] += 1
                    PSPILOT.bump(source_pilot_stats, result, "product_signal_reject")
                    PSPILOT.bump(source_pilot_stats, result, "funnel_rejected")
                    if country_validation.get("status") == "confirmed" and len(candidate_text) < 240:
                        query_type = str(q.get("query_type") or "")
                        if query_type not in {"buyer_type", "application"}:
                            # Generic/exact discovery often yields weak snippets. Keep the domain
                            # eligible until a buyer/application intent gets a chance to evaluate it.
                            seen_domains.discard(domain)
                            funnel_stats["sparse_site_retry"] += 1
                        elif sparse_retry_counts.get(domain, 0) < MAX_SPARSE_SITE_RETRIES:
                            sparse_retry_counts[domain] = sparse_retry_counts.get(domain, 0) + 1
                            seen_domains.discard(domain)
                            funnel_stats["sparse_site_retry"] += 1
                    continue
                if existing_prospect_id:
                    enriched = _enrich_existing_prospect(
                        conn,
                        candidate_id=existing_prospect_id,
                        run_id=run_id,
                        q=q,
                        result=result,
                        source_url=source_url,
                        domain=domain,
                        country=country,
                        research=research,
                        match_rows=match_rows,
                        country_validation=country_validation,
                        buyer_fit=buyer_fit,
                        ctype=ctype,
                        priority=PDS.compute_review_priority(
                            buyer_fit=buyer_fit["fit"], matches=match_rows,
                            country_validation_status=country_validation["status"],
                            has_contact=bool(research.get("emails") or research.get("phones")),
                            total_score=0,
                        ),
                        evidence_gen=evidence_gen,
                        match_gen=match_gen,
                        scope_codes={str(p["product_code"]) for p in products},
                        category_opportunities=category_opportunities,
                        candidate_signal=candidate_signal,
                    )
                    if enriched:
                        funnel_stats["existing_prospect_enriched"] += 1
                        bucket["existing_prospects_enriched"] += 1
                    else:
                        funnel_stats["existing_prospect_already_matched"] += 1
                        query_duplicate_hits += 1
                    conn.commit()
                    continue

                score = PDS.simple_score(
                    exact=exact,
                    category=category,
                    distributor=ctype in {"distributor", "trader"},
                    compounder=ctype in {"compounder", "masterbatch"},
                    has_contact=bool(research.get("emails") or research.get("phones")),
                    negative=False,
                    weak_only=not match_rows and bool(category_opportunities or candidate_signal),
                    qualified_threshold=qualified_threshold,
                )
                status = score["status"]
                priority = PDS.compute_review_priority(
                    buyer_fit=buyer_fit["fit"], matches=match_rows,
                    country_validation_status=country_validation["status"],
                    has_contact=bool(research.get("emails") or research.get("phones")),
                    total_score=int(score["total_score"]),
                )
                # Recheck after network research in case another run created the company while
                # this run was fetching the website. No write transaction is held during I/O.
                dedup = PDS.dedup_candidate(conn, company_name=company_name, website=website)
                if dedup["status"] != "new":
                    funnel_stats["final_duplicate"] += 1
                    query_duplicate_hits += 1
                    PSPILOT.bump(source_pilot_stats, result, "deduped")
                    continue

                # Structured external source names are hints, not ground truth.
                # They used to overwrite the checked homepage identity AFTER
                # final dedup, potentially storing a long SEO/navigation title.
                source_company_name = str(result.get("source_company_name") or "").strip()
                company_name=_final_candidate_company_name(
                    company_name,domain,research,
                    structured_source_name=(
                        source_company_name if source_bucket is not None else ""
                    ),
                    search_result_title=str(result.get("title") or ""),
                )
                if not company_name:
                    funnel_stats["company_identity_unresolved"]+=1
                    PSPILOT.bump(source_pilot_stats,result,"identity_rejected")
                    continue
                # Final name must be deduplicated AFTER all source overrides.
                dedup=PDS.dedup_candidate(conn,company_name=company_name,website=website)
                if dedup["status"]!="new":
                    funnel_stats["final_duplicate"]+=1
                    query_duplicate_hits += 1
                    PSPILOT.bump(source_pilot_stats,result,"deduped")
                    continue
                cid = candidate_gen.next()
                created_at = now_str()
                conn.execute(
                    """INSERT INTO prospect_candidates
                       (id,discovery_run_id,company_name,normalized_name,country,target_country,
                        country_validation_status,country_validation_reason,country_validation_signals_json,
                        website,domain,company_type,buyer_fit,buyer_fit_reason,buyer_fit_signals_json,
                        review_priority,review_tier,review_priority_reason,
                        description,email,phone,linkedin_url,discovery_status,total_score,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        cid, run_id, company_name, dedup["normalized_name"], country_validation.get("country"), country,
                        country_validation["status"], country_validation.get("reason"),
                        json.dumps(country_validation.get("signals") or [], ensure_ascii=False),
                        website, domain, ctype, buyer_fit["fit"], buyer_fit.get("reason"),
                        json.dumps(buyer_fit.get("signals") or [], ensure_ascii=False),
                        priority["score"], priority["tier"], priority["reason"],
                        str(research.get("combined_text") or "")[:1200] or None,
                        _preferred_email_for_domain(research.get("emails") or [], domain), _preferred_phone_for_country(research.get("phones") or [], country),
                        research.get("linkedin_url"), status, int(score["total_score"]), created_at, created_at,
                    ),
                )
                conn.execute(
                    """INSERT INTO prospect_evidence
                       (id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,confidence,metadata_json,provenance,observed_at,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        evidence_gen.next(), cid, None if ICP.lineage(q) else q.get("product_code"),
                        result.get("source_type") if result.get("source_type") in {"exhibition_directory","association_directory","public_directory","trade_directory","trade_council_directory"} else "web_search_result",
                        result.get("source_url") or source_url,
                        result.get("title"), json.dumps({
                            "query": q["query"],
                            "run_id":run_id,
                            "claim_scope":"discovery_clue_not_trade_or_purchase",
                            **ICP.lineage(q),
                            "description": result.get("description") or "",
                            "provider": result.get("provider") or "web_search",
                            "provider_id": result.get("provider_id"),
                            "source_id": result.get("source_id"),
                            "source_name": result.get("source_name"),
                            "company_url": source_url,
                            "source_company_name": result.get("source_company_name"),
                            "source_country_clue": result.get("source_country_clue"),
                            "source_context_text": str(result.get("source_context_text") or "")[:3000],
                            "source_prefilter": result.get("source_prefilter") or result.get("source_prefilter_preview"),
                        }, ensure_ascii=False),
                        0.55, json.dumps({"run_id":run_id,"source_id":result.get("source_id"),"claim_scope":"discovery_clue_not_trade_or_purchase","purchase_proof":False},ensure_ascii=False), "discovery_run_initial",created_at,created_at,
                    ),
                )
                for page in research.get("pages") or []:
                    conn.execute(
                        """INSERT INTO prospect_evidence
                           (id,candidate_id,evidence_type,source_url,source_title,raw_text,confidence,created_at)
                           VALUES(?,?, 'website_page', ?,?,?,?,?)""",
                        (
                            evidence_gen.next(), cid, page["url"], page.get("page_type"),
                            str(page.get("text") or "")[:8000], 0.80, now_str(),
                        ),
                    )
                # Reuse the official-page contact facts the CRM Discovery
                # worker already paid to retrieve. Do not mark them accepted:
                # later autonomous Agent verification still owns that gate.
                for contact in _discovery_contact_candidates(research,domain):
                    assessed=PCS.evaluate_contact(contact,domain)
                    if not (assessed["is_gateway"] or assessed["role_type"] in {
                        "procurement","supply_chain","rd","technical","product",
                        "commercial","management","sales_referral",
                    }):
                        continue
                    PCS.upsert_contact(conn,cid,{
                        **contact,**assessed,"verification_status":"likely",
                    })
                for category_opportunity in category_opportunities:
                    _insert_category_opportunity_once(
                        conn, evidence_gen,
                        candidate_id=cid,
                        opportunity=category_opportunity,
                        source_url=result.get("source_url") or source_url,
                        run_id=run_id,
                        query=q.get("query"),
                    )

                if candidate_signal:
                    _insert_candidate_signal_once(
                        conn, evidence_gen,
                        candidate_id=cid,
                        signal=candidate_signal,
                        source_url=result.get("source_url") or source_url,
                        run_id=run_id,
                        query=q.get("query"),
                    )

                for match in _specific_product_matches(match_rows):
                    mt = match.get("match_type")
                    from database_access import sql_for
                    conn.execute(
                        sql_for(
                            conn,
                            sqlite="""INSERT OR REPLACE INTO prospect_product_matches
                               (id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at)
                               VALUES(?,?,?,?,?,?,?,?,?)""",
                            pg="""INSERT INTO prospect_product_matches
                               (id,candidate_id,product_code,match_type,match_score,reason,evidence_count,created_at,updated_at)
                               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
                               ON CONFLICT (candidate_id, product_code) DO UPDATE SET
                                 match_type=excluded.match_type,
                                 match_score=excluded.match_score,
                                 reason=excluded.reason,
                                 evidence_count=excluded.evidence_count,
                                 updated_at=excluded.updated_at""",
                        ),
                        (
                            match_gen.next(), cid, match["product_code"], mt,
                            int(match.get("match_score") or 0), match.get("reason") or "",
                            int(match.get("evidence_count") or 0), now_str(), now_str(),
                        ),
                    )
                    for hit in match.get("evidence") or []:
                        hit_url = str(hit.get("source_url") or "").strip()
                        if not hit_url:
                            continue
                        conn.execute(
                            """INSERT INTO prospect_evidence
                               (id,candidate_id,product_code,evidence_type,source_url,source_title,
                                raw_text,confidence,created_at)
                               VALUES(?,?,?, 'website_product_match', ?,?,?,?,?)""",
                            (
                                evidence_gen.next(), cid, match["product_code"], hit_url,
                                hit.get("page_type"),
                                json.dumps({
                                    "reason": hit.get("reason") or match.get("reason") or "",
                                    "matched_terms": hit.get("matched_terms") or [],
                                    "match_type": hit.get("match_type") or match.get("match_type"),
                                }, ensure_ascii=False),
                                0.90 if mt == "strong" else 0.75,
                                now_str(),
                            ),
                        )
                # V2 score is part of the persisted candidate state. Calculate it only
                # after product/evidence rows are present, then commit everything atomically.
                PSS.recalculate(conn, cid)
                created += 1
                PSPILOT.add_candidate(
                    source_pilot_stats, result, cid,
                    qualified=(status == "qualified"),
                    contactable=bool(research.get("emails") or research.get("phones")),
                )
                qualified += status == "qualified"
                bucket["candidates_created"] += 1
                bucket["qualified_created"] += status == "qualified"
                funnel_stats["candidate_created"] += 1
                funnel_stats["qualified_created"] += status == "qualified"
                conn.commit()

            if query_outcome_idx is not None and 0 <= query_outcome_idx < len(query_outcomes):
                query_outcomes[query_outcome_idx]["duplicate_hits"] = query_duplicate_hits
                query_outcomes[query_outcome_idx]["duplicate_hits_measured"] = True
            if auto and query_index==0:
                for lifecycle_bucket in source_pilot_stats.values():
                    if isinstance(lifecycle_bucket,dict):
                        LIFE.preserve_unconsumed_cursor(lifecycle_bucket)
            progress = {
                "strategy_context": progress.get("strategy_context"),
                "research_budget_runtime": progress.get("research_budget_runtime"),
                "source_allocation_runtime": progress.get("source_allocation_runtime"),
                "source_pilot_runtime": progress.get("source_pilot_runtime"),
                "source_pilot_stats": source_pilot_stats,
                "v3_query_outcomes":query_outcomes,
                "lookalike_attempted_indexes":sorted(pilot_attempted),
                "next_query_index": query_index + 1,
                "total_queries": len(queries),
                "processed_queries": query_index + 1,
                "remaining_queries": max(0, len(queries) - query_index - 1),
                "seen_domains": sorted(seen_domains),
                "sparse_retry_counts": sparse_retry_counts,
                "retry_count": total_retry_count,
                "errors": errors[-20:],
                "existing_prospect_rescan_done": bool(progress.get("existing_prospect_rescan_done")),
                "existing_prospect_rescan": progress.get("existing_prospect_rescan") or {},
                "candidate_limit": candidate_limit,
                "done": False,
            }
            _save_progress(
                conn, run_id, status="running", found=found, created=created, qualified=qualified,
                intent_stats=intent_stats, funnel_stats=funnel_stats, progress=progress, errors=errors,
            )
    except Exception as exc:
        errors.append(str(exc))
        progress.update({"v3_query_outcomes":query_outcomes,"seen_domains": sorted(seen_domains), "sparse_retry_counts": sparse_retry_counts,
                         "retry_count": total_retry_count, "errors": errors[-20:],
                         "candidate_limit": candidate_limit, "done": False})
        _save_progress(
            conn, run_id, status="failed", found=found, created=created, qualified=qualified,
            intent_stats=intent_stats, funnel_stats=funnel_stats, progress=progress,
            errors=errors, completed=True,
        )
        raise

    persisted_created,persisted_qualified=_persisted_run_counts(conn,run_id,qualified_threshold)
    created=max(created,persisted_created); qualified=max(qualified,persisted_qualified)
    funnel_stats["candidate_created"]=max(int(funnel_stats.get("candidate_created") or 0),created)
    funnel_stats["qualified_created"]=max(int(funnel_stats.get("qualified_created") or 0),qualified)
    next_index = int(progress.get("next_query_index") or end_index)
    done = next_index >= effective_query_count or created >= candidate_limit
    progress["done"] = done
    progress["remaining_queries"] = 0 if done else effective_query_count - next_index
    final_status = "completed" if done else "running"
    _save_progress(
        conn, run_id, status=final_status, found=found, created=created, qualified=qualified,
        intent_stats=intent_stats, funnel_stats=funnel_stats, progress=progress,
        errors=errors, completed=done,
    )
    return {
        "id": run_id, "status": final_status, "progress": progress, "found_companies": found,
        "new_candidates": created, "qualified_candidates": qualified,
        "intent_stats": intent_stats, "funnel_stats": funnel_stats, "errors": errors,
    }


def execute_run_batch(conn, run_id: str, *, searcher=None, researcher=None,
                      max_queries: int = MAX_QUERIES_PER_BATCH) -> dict:
    """Execute one bounded batch with a cross-process per-run advisory lock.

    The lock is released automatically if the worker exits, preventing parallel
    retries from creating candidates while stale run counters overwrite each other.
    """
    path=_run_lock_path(conn,run_id)
    fh=open(path,"a+")
    try:
        try:
            fcntl.flock(fh.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(f"discovery run {run_id} is already executing") from exc
        return _execute_run_batch_unlocked(conn,run_id,searcher=searcher,researcher=researcher,max_queries=max_queries)
    finally:
        try: fcntl.flock(fh.fileno(),fcntl.LOCK_UN)
        finally: fh.close()



def execute_run(conn, run_id: str, *, searcher=None, researcher=None) -> dict:
    """Compatibility helper for tests/internal callers; API should execute short batches."""
    while True:
        result = execute_run_batch(conn, run_id, searcher=searcher, researcher=researcher)
        if result["status"] == "completed":
            return result
