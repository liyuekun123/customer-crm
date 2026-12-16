"""Core deterministic logic for Prospect Discovery MVP.

No network calls and no outbound messaging live here. The module only:
- generates bounded search queries from discovery product profiles;
- normalizes/deduplicates candidate company identity;
- classifies website text;
- matches products using explicit keyword evidence;
- calculates the simple MVP score.
"""
from __future__ import annotations

import functools
import json
import re
from dataclasses import dataclass
from typing import Iterable

from importers.common import extract_domain, find_customer, norm_name


HARD_EXCLUDED_COUNTRIES = {"Iran", "Russia"}

# Target-market selector.  Keep this focused on practical polymer-additives
# markets rather than every country in the world; Iran/Russia remain hard
# excluded and are intentionally absent.
COUNTRY_REGIONS = {
    "South Asia": ("India", "Pakistan", "Bangladesh"),
    "Middle East": ("UAE", "Saudi Arabia", "Turkey"),
    "Southeast Asia": ("Vietnam", "Thailand", "Indonesia", "Malaysia", "Philippines", "Singapore"),
    "East Asia": ("South Korea", "Japan", "Taiwan"),
    "Europe": (
        "Germany", "Italy", "Poland", "France", "Spain", "Netherlands",
        "Belgium", "United Kingdom", "Czech Republic", "Romania", "Portugal",
    ),
    "North America": ("United States", "Canada"),
    "Africa": ("Egypt", "South Africa"),
    "Latin America": ("Brazil", "Argentina", "Mexico", "Chile"),
    "Oceania": ("Australia",),
}
# Legacy constant name retained for API/test compatibility; it now represents
# the full enabled-by-default target market set rather than the original MVP 16.
MVP_ACTIVE_COUNTRIES = tuple(country for countries in COUNTRY_REGIONS.values() for country in countries)
MVP_OPTIONAL_COUNTRIES = ()
MAX_QUERIES_PER_RUN = 20

WEAK_TERMS = ("plastics", "chemicals", "polymers", "coatings", "플라스틱", "고분자", "화학")

# Very short grade codes can also be ordinary web/UI vocabulary.  They only count
# as exact-grade evidence when the surrounding official-page text also proves the
# intended chemical context.  Keep this narrow so legitimate grade evidence still works.
AMBIGUOUS_EXACT_CONTEXT = {
    "APP": (
        "ammonium polyphosphate",
        "polyphosphate",
        "flame retardant",
        "fire retardant",
        "intumescent",
        "phosphorus flame retardant",
    ),
    "CUI": (
        "copper(i) iodide",
        "cuprous iodide",
        "7681-65-4",
        "heat stabilizer",
        "thermal stabilizer",
        "copper halide",
        "polyamide",
        "pa6",
        "pa66",
        "nylon",
        "compound",
        "polymer",
    ),
    "KBR": (
        "potassium bromide",
        "7758-02-3",
        "heat stabilizer",
        "thermal stabilizer",
        "co-stabilizer",
        "copper halide",
        "polyamide",
        "pa6",
        "pa66",
        "nylon",
        "compound",
        "polymer",
    ),
}
AMBIGUOUS_EXACT_CONTEXT_RADIUS = 180

# Search directories/marketplaces are evidence sources, not target-company
# identities.  Keep this shared with Promotion Guard so historical candidates
# cannot cross into CRM merely because they were created before intake filters
# became stricter.
import third_party_directory_policy as DIR_POLICY

NON_COMPANY_PLATFORM_DOMAINS = set(DIR_POLICY.DIRECTORY_PLATFORM_DOMAINS)
_NON_COMPANY_HOST_MARKERS = tuple(dict.fromkeys(
    DIR_POLICY.DIRECTORY_HOST_MARKERS + (
        "yellowpages", "yellow-pages", "business-directory", "b2b-directory",
        "company-directory", "supplier-directory",
    )
))
_NON_COMPANY_HOST_TOKENS = {
    "expo", "exhibition", "tradefair", "tradeshow", "association", "chamber",
}
_NON_COMPANY_NAME_PATTERNS = (
    "business directory", "company directory", "supplier directory",
    "b2b directory", "b2c directory", "business listing directory",
    "business listings", "supplier marketplace", "b2b marketplace",
    "yellow pages", "yellowpages", "exhibitor directory", "exhibition directory",
    "exhibitor list", "trade fair", "trade show", "industry association",
    "chamber of commerce", "industry exhibition", "international exhibition",
)
TYPE_SIGNALS = (
    ("distributor", (
        "distributor", "distribution company", "distribution services", "distribution solutions",
        "distribution of chemicals", "distribution of polymer", "polymer additives supplier",
        "유통", "원료 유통", "원료 공급", "대리점", "공식 대리점", "총판",
    )),
    ("trader", ("trader", "trading company", "chemical trading",
                "무역회사", "무역업체", "무역업", "무역상사")), 
    ("masterbatch", ("masterbatch", "master batch", "마스터배치")),
    ("compounder", ("compounder", "compounding", "plastic compound", "polymer compound", "컴파운드", "컴파운딩")),
    ("manufacturer", ("manufacturer", "manufacturing", "producer", "제조", "생산")),
)

DOWNSTREAM_BUYER_SIGNALS = (
    "masterbatch", "master batch", "compounder", "compounding", "plastic compound",
    "polymer compound", "cable compound", "wire and cable", "engineering plastics",
    "film manufacturer", "pipe manufacturer", "sheet manufacturer",
    "마스터배치", "컴파운드", "컴파운딩", "엔지니어링 플라스틱", "케이블 컴파운드",
)
ADDITIVE_SUPPLIER_SIGNALS = (
    "additives manufacturer", "additive manufacturer", "antioxidant manufacturer",
    "stabilizer manufacturer", "flame retardant manufacturer", "supplier of additives",
    "additives supplier", "polymer additive supplier", "polymer additives supplier",
    "specialty additives supplier", "our additives", "our antioxidants",
    "our stabilizers", "our flame retardants",
)


COUNTRY_PROFILES = {
    "India": {"phone_prefix":"+91","tld":".in","text":(" india","india "," gujarat"," vadodara"," mumbai"," delhi"," chennai"," pune")},
    "UAE": {"phone_prefix":"+971","tld":".ae","text":(" united arab emirates"," uae"," dubai"," sharjah"," abu dhabi"," ajman")},
    "Saudi Arabia": {"phone_prefix":"+966","tld":".sa","text":(" saudi arabia"," riyadh"," jeddah"," dammam"," jubail")},
    "Turkey": {"phone_prefix":"+90","tld":".tr","text":(" turkey"," türkiye"," istanbul"," izmir"," bursa")},
    "Vietnam": {"phone_prefix":"+84","tld":".vn","text":(" vietnam"," ho chi minh"," hanoi"," binh duong")},
    "Thailand": {"phone_prefix":"+66","tld":".th","text":(" thailand"," ประเทศไทย"," bangkok"," กรุงเทพ"," chonburi"," rayong")},
    "South Korea": {"phone_prefix":"+82","tld":".kr","text":(" south korea"," korea"," seoul"," busan"," incheon"," 대한민국"," 한국"," 서울"," 부산"," 인천")},
    "Indonesia": {"phone_prefix":"+62","tld":".id","text":(" indonesia"," jakarta"," surabaya"," tangerang")},
    "Malaysia": {"phone_prefix":"+60","tld":".my","text":(" malaysia"," kuala lumpur"," selangor"," johor")},
    "Pakistan": {"phone_prefix":"+92","tld":".pk","text":(" pakistan"," karachi"," lahore"," faisalabad")},
    "Bangladesh": {"phone_prefix":"+880","tld":".bd","text":(" bangladesh"," dhaka"," chittagong"," gazipur")},
    "Egypt": {"phone_prefix":"+20","tld":".eg","text":(" egypt"," cairo"," alexandria"," giza")},
    "South Africa": {"phone_prefix":"+27","tld":".za","text":(" south africa"," johannesburg"," durban"," cape town")},
    "Brazil": {"phone_prefix":"+55","tld":".br","text":(" brazil"," são paulo"," sao paulo"," rio de janeiro"," curitiba")},
    "Argentina": {"phone_prefix":"+54","tld":".ar","text":(" argentina"," buenos aires"," rosario"," córdoba"," cordoba")},
    "Mexico": {"phone_prefix":"+52","tld":".mx","text":(" mexico"," mexico city"," monterrey"," guadalajara")},
    "Philippines": {"phone_prefix":"+63","tld":".ph","text":(" philippines"," manila"," quezon city"," cebu")},
    "Singapore": {"phone_prefix":"+65","tld":".sg","text":(" singapore"," jurong"," tuas")},
    "Japan": {"phone_prefix":"+81","tld":".jp","text":(" japan"," tokyo"," osaka"," nagoya"," 日本"," 東京"," 大阪")},
    "Taiwan": {"phone_prefix":"+886","tld":".tw","text":(" taiwan"," taipei"," taichung"," kaohsiung")},
    "Germany": {"phone_prefix":"+49","tld":".de","text":(" germany"," deutschland"," berlin"," hamburg"," düsseldorf"," dusseldorf"," frankfurt"," munich"," münchen")},
    "Italy": {"phone_prefix":"+39","tld":".it","text":(" italy"," italia"," milano"," milan"," bergamo"," brescia"," torino"," turin")},
    "Poland": {"phone_prefix":"+48","tld":".pl","text":(" poland"," polska"," warsaw"," warszawa"," krakow"," wroclaw")},
    "France": {"phone_prefix":"+33","tld":".fr","text":(" france"," paris"," lyon"," marseille")},
    "Spain": {"phone_prefix":"+34","tld":".es","text":(" spain"," españa"," espana"," madrid"," barcelona"," valencia")},
    "Netherlands": {"phone_prefix":"+31","tld":".nl","text":(" netherlands"," nederland"," amsterdam"," rotterdam"," eindhoven")},
    "Belgium": {"phone_prefix":"+32","tld":".be","text":(" belgium"," belgique"," belgië"," belgie"," antwerp"," antwerpen"," brussels"," bruxelles")},
    "United Kingdom": {"phone_prefix":"+44","tld":".uk","text":(" united kingdom"," uk "," england"," london"," manchester"," birmingham")},
    "Czech Republic": {"phone_prefix":"+420","tld":".cz","text":(" czech republic"," czechia"," prague"," praha"," brno")},
    "Romania": {"phone_prefix":"+40","tld":".ro","text":(" romania"," bucuresti"," bucharest"," cluj")},
    "Portugal": {"phone_prefix":"+351","tld":".pt","text":(" portugal"," lisboa"," lisbon"," porto")},
    "United States": {"phone_prefix":"+1","tld":".us","text":(" united states"," usa "," u.s.a"," new york"," texas"," california"," ohio"," new jersey")},
    "Canada": {"phone_prefix":"+1","tld":".ca","text":(" canada"," ontario"," toronto"," quebec"," montreal"," alberta"," vancouver")},
    "Chile": {"phone_prefix":"+56","tld":".cl","text":(" chile"," santiago"," valparaiso"," concepcion")},
    "Australia": {"phone_prefix":"+61","tld":".au","text":(" australia"," sydney"," melbourne"," brisbane"," perth")},
    # Mismatch-only profiles retained for country conflict detection.
    "China": {"phone_prefix":"+86","tld":".cn","text":(" china"," shanghai"," guangdong"," qingdao"," jiangsu"," zhejiang")},
    "Iran": {"phone_prefix":"+98","tld":".ir","text":(" iran"," tehran"," ایران"," تهران")},
    "Russia": {"phone_prefix":"+7","tld":".ru","text":(" russia"," russian federation"," moscow"," saint petersburg"," россия"," москва")},
    "Israel": {"phone_prefix":"+972","tld":".il","text":(" israel"," tel aviv"," kibbutz"," kfar aza")},
    "Slovenia": {"phone_prefix":"+386","tld":".si","text":(" slovenia"," šentjur"," sentjur"," ljubljana"," maribor")},
}

# Deterministic, country-specific statutory corporate suffixes, tax/registry IDs,
# and unambiguous national postal formats used as a 4th independent country signal
# (`legal_entity`) in validate_candidate_country(). Generic cross-border forms
# such as "Ltd", "Inc", "Co., Ltd" or "S.A." are intentionally excluded.
COUNTRY_LEGAL_ENTITY_SIGNALS: dict[str, tuple[tuple[str, re.Pattern], ...]] = {
    "Germany": (
        ("ust-idnr", re.compile(r"\b(?:ust[- ]?id(?:nr\.?)?|umsatzsteuer[- ]?id)\s*:?\s*de\s*\d{9}\b", re.I)),
        ("handelsregister", re.compile(r"\b(?:handelsregister|amtsgericht)\b.{0,40}\bhr[ab]\s*\d+", re.I)),
        ("gmbh_co_kg", re.compile(r"\bgmbh\s*&\s*co\.?\s*kg\b", re.I)),
        ("gmbh", re.compile(r"\bgmbh\b", re.I)),
    ),
    "Italy": (
        ("partita_iva", re.compile(r"\b(?:partita\s+iva|p\.?\s*iva)\s*:?\s*(?:it)?\s*\d{11}\b", re.I)),
        ("registro_imprese", re.compile(r"\b(?:registro\s+(?:delle\s+)?imprese|codice\s+fiscale|rea\s+[a-z]{2}[-\s]?\d{4,7})\b", re.I)),
        ("srl_spa", re.compile(r"\bs\.r\.l\.?\b|\bs\.p\.a\.?\b", re.I)),
    ),
    "Poland": (
        ("sp_z_oo", re.compile(r"\bsp\.\s*z\s*o\.o\.?\b", re.I)),
        ("nip_pl", re.compile(r"\bnip\s*:?\s*(?:pl)?\s*\d{3}[-\s]?\d{3}[-\s]?\d{2}[-\s]?\d{2}\b", re.I)),
        ("krs_regon", re.compile(r"\bkrs\s*:?\s*\d{10}\b|\bregon\s*:?\s*\d{9}\b", re.I)),
    ),
    "Czech Republic": (
        ("sro_cz", re.compile(r"\bs\.r\.o\.?\b", re.I)),
        ("ico_dic_cz", re.compile(r"\bičo\s*:?\s*\d{8}\b|\bdič\s*:?\s*cz\d{8,10}\b|obchodní\s+rejstřík", re.I)),
    ),
    "France": (
        ("siret_siren", re.compile(r"\b(?:siret|siren)\s*:?\s*\d[\d\s]{8,16}\b", re.I)),
        ("sas_sarl", re.compile(r"\bs\.a\.s\.?\b|\bs\.a\.r\.l\.?\b|\brcs\s+[a-zéèêàç-]+\s+[ab]?\s*\d{6,9}\b", re.I)),
    ),
    "Spain": (
        ("cif_nif_es", re.compile(r"\b(?:cif|nif)\s*:?\s*[a-z]\s*-?\s*\d{7,8}[a-z0-9]?\b|registro\s+mercantil", re.I)),
        ("sl_slu", re.compile(r"\bs\.l\.u\.?\b|\bs\.l\.\b", re.I)),
    ),
    "Netherlands": (
        ("kvk_nl", re.compile(r"\bkvk(?:\s*(?:nr\.?|nummer))?\s*:?\s*\d{8}\b|\bbtw[-\s]*(?:nr\.?|nummer)\s*:?\s*nl\d", re.I)),
        ("bv_nl", re.compile(r"\bb\.v\.\b", re.I)),
    ),
    "Belgium": (
        ("btw_tva_be", re.compile(r"\b(?:btw|tva)\s*:?\s*be\s*0?\d{3}\.?\d{3}\.?\d{3}\b|\b(?:bvba|sprl)\b", re.I)),
    ),
    "Romania": (
        ("cui_ro", re.compile(r"\bcui\s*:?\s*(?:ro)?\s*\d{6,10}\b|registrul\s+comer[tț]ului|\bj\d{1,2}/\d+/\d{4}\b", re.I)),
    ),
    "Portugal": (
        ("nipc_pt", re.compile(r"\bnipc\s*:?\s*\d{9}\b|\blda\.?\b", re.I)),
    ),
    "United Kingdom": (
        ("companies_house_uk", re.compile(r"\b(?:companies\s+house|registered\s+in\s+(?:england|scotland|wales))\b", re.I)),
        ("vat_gb", re.compile(r"\bvat\s*(?:no\.?|number|reg\.?)?\s*:?\s*gb\s*\d{9}\b", re.I)),
    ),
    "South Korea": (
        ("kr_biz_no", re.compile(r"사업자등록번호|사업자번호|통신판매업")),
        ("kr_corp_form", re.compile(r"주식회사|\(주\)|㈜")),
    ),
    "Malaysia": (
        ("sdn_bhd", re.compile(r"\bsdn\.?\s*bhd\.?\b|\bsendirian\s+berhad\b", re.I)),
    ),
    "Singapore": (
        ("pte_ltd_sg", re.compile(r"\bpte\.?\s*ltd\.?\b|\buen\s*:?\s*\d{8,9}[a-z]\b", re.I)),
    ),
    "Vietnam": (
        ("vn_corp_form", re.compile(r"công\s+ty\s+(?:tnhh|cổ\s+phần)|cong\s+ty\s+(?:tnhh|co\s+phan)|mã\s+số\s+thuế|\bmst\s*:?\s*\d{10}\b", re.I)),
    ),
    "Thailand": (
        ("th_corp_form", re.compile(r"เลขประจำตัวผู้เสียภาษี|เลขทะเบียนนิติบุคคล|บริษัท.{1,60}จำกัด")),
    ),
    "Indonesia": (
        ("id_corp_form", re.compile(r"\bperseroan\s+terbatas\b|\bnpwp\s*:?\s*\d{2}\.?\d{3}|\bpt\.?\s+[a-z][a-z0-9\s.&-]{2,40}\btbk\b", re.I)),
    ),
    "Japan": (
        ("jp_corp_form", re.compile(r"株式会社|有限会社|法人番号|〒\d{3}-\d{4}")),
    ),
    "Taiwan": (
        ("tw_corp_form", re.compile(r"統一編號|股份有限公司")),
    ),
    "India": (
        ("in_gstin_cin", re.compile(r"\bgstin\s*:?\s*\d{2}[a-z]{5}\d{4}[a-z]\d[a-z\d]z[a-z\d]\b|\bcin\s*:?\s*[ul]\d{5}[a-z]{2}\d{4}[a-z]{3}\d{6}\b", re.I)),
    ),
    "Brazil": (
        ("cnpj_br", re.compile(r"\bcnpj\s*:?\s*\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2}\b|\bcnpj\b|inscri[cç][aã]o\s+estadual", re.I)),
        ("ltda_br", re.compile(r"\bltda\.?\b", re.I)),
    ),
    "Mexico": (
        ("sa_de_cv_mx", re.compile(r"\bs\.a\.?\s*de\s*c\.v\.?\b|\bs\.?\s*de\s*r\.l\.?\s*de\s*c\.v\.?\b", re.I)),
    ),
    "Argentina": (
        ("cuit_ar", re.compile(r"\bcuit\s*:?\s*\d{2}-\d{8}-\d\b", re.I)),
    ),
    "Chile": (
        ("rut_cl", re.compile(r"\brut\s*:?\s*\d{1,2}\.\d{3}\.\d{3}-[0-9k]\b", re.I)),
    ),
    "Turkey": (
        ("tr_corp_form", re.compile(r"\bsan\.?\s*(?:ve\s*)?tic\.?\s*(?:a\.?[sş]\.?|ltd\.?\s*[sş]ti\.?)\b|\bltd\.?\s*[sş]ti\.?\b|ticaret\s+sicil", re.I)),
    ),
    "Australia": (
        ("abn_pty_au", re.compile(r"\bpty\.?\s*ltd\.?\b|\babn\s*:?\s*\d{2}\s*\d{3}\s*\d{3}\s*\d{3}\b|\bacn\s*:?\s*\d{3}\s*\d{3}\s*\d{3}\b", re.I)),
    ),
    "South Africa": (
        ("pty_ltd_za", re.compile(r"\(pty\)\s*ltd\b|\bpty\s*\(\s*ltd\s*\)", re.I)),
    ),
    "United States": (
        ("us_state_zip", re.compile(
            r",\s*(?:al|ak|az|ar|ca|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy)\s+\d{5}(?:-\d{4})?\b",
            re.I,
        )),
    ),
    "Canada": (
        ("ca_postal", re.compile(r"\b(?:on|qc|bc|ab|mb|sk|ns|nb|nl|pe)\s+[a-z]\d[a-z]\s*\d[a-z]\d\b", re.I)),
    ),
    "UAE": (
        ("uae_freezone", re.compile(r"\b(?:fzco|fze|jafza|dmcc)\b|p\.?o\.?\s*box\s*\d{3,6}\s*,?\s*(?:dubai|sharjah|abu\s+dhabi|ajman)", re.I)),
    ),
    "Iran": (
        ("ir_reg", re.compile(r"شناسه\s+ملی|شماره\s+ثبت|سهامی\s+خاص")),
    ),
    "Russia": (
        ("ru_ogrn_inn", re.compile(r"\bогрн\s*:?\s*\d{13}\b|\bинн\s*:?\s*\d{10}\b")),
    ),
}


def _match_legal_entity_signal(country: str, raw_text: str) -> str | None:
    patterns = COUNTRY_LEGAL_ENTITY_SIGNALS.get(country)
    if not patterns or not raw_text:
        return None
    for label, regex in patterns:
        if regex.search(raw_text):
            return label
    return None


def _json_list(row: dict, key: str) -> list[str]:
    raw = row.get(key)
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(x).strip() for x in value if str(x).strip()] if isinstance(value, list) else []


def load_active_products(conn, product_codes: Iterable[str]) -> list[dict]:
    codes = [str(x).strip() for x in product_codes if str(x).strip()]
    if not codes:
        return []
    placeholders = ",".join("?" for _ in codes)
    return [
        dict(r) for r in conn.execute(
            f"""SELECT * FROM discovery_products
                WHERE is_active=1 AND product_code IN ({placeholders})
                ORDER BY product_code""",
            codes,
        )
    ]


def generate_search_queries(conn, product_codes: Iterable[str], country: str,
                            limit: int = MAX_QUERIES_PER_RUN) -> list[dict]:
    """Generate a small, deterministic set of high-value search queries."""
    country = str(country or "").strip()
    if country not in MVP_ACTIVE_COUNTRIES + MVP_OPTIONAL_COUNTRIES:
        raise ValueError(f"unsupported MVP country: {country}")
    cap = max(1, min(int(limit), MAX_QUERIES_PER_RUN))
    out: list[dict] = []
    seen: set[str] = set()
    active_products = load_active_products(conn, product_codes)

    # South-Korea discovery needs local-language intent. Keep this category-aware:
    # cross-category selections must not spend the local-query budget on Antioxidants only.
    # These queries are retrieval hints, never specific-grade evidence.
    if country == "South Korea":
        korea_local = {
            "Antioxidant": [
                ("산화방지제 플라스틱 첨가제 유통 업체 한국", "generic_distributor"),
                ("산화방지제 마스터배치 컴파운드 업체 한국", "application"),
            ],
            "Flame Retardant": [
                ("난연제 플라스틱 첨가제 유통 업체 한국", "generic_distributor"),
                ("난연제 엔지니어링 플라스틱 컴파운드 업체 한국", "application"),
            ],
            "UV Absorber": [
                ("자외선 흡수제 플라스틱 첨가제 유통 업체 한국", "generic_distributor"),
                ("UV 흡수제 마스터배치 플라스틱 업체 한국", "application"),
            ],
            "HALS": [
                ("광안정제 HALS 플라스틱 첨가제 유통 업체 한국", "generic_distributor"),
                ("광안정제 마스터배치 필름 업체 한국", "application"),
            ],
            "Heat Stabilizer": [
                ("폴리아미드 PA6 PA66 엔지니어링 플라스틱 컴파운딩 제조 한국", "application"),
                ("열안정제 플라스틱 첨가제 유통 업체 한국", "generic_distributor"),
            ],
        }
        by_category: dict[str, list[dict]] = {}
        for product in active_products:
            category = str(product.get("category") or "").strip()
            if category in korea_local:
                by_category.setdefault(category, []).append(product)
        localized_budget = min(4, cap)
        depth = 0
        while len(out) < localized_budget:
            added = False
            for category, category_products in by_category.items():
                local_rows = korea_local.get(category) or []
                if depth >= len(local_rows):
                    continue
                query, kind = local_rows[depth]
                key = " ".join(query.lower().split())
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "product_code": category_products[0]["product_code"],
                    "category": category,
                    "country": country,
                    "query": query,
                    "query_type": kind,
                    "localized": True,
                    "category_scope": True,
                })
                added = True
                if len(out) >= localized_budget:
                    break
            if not added:
                break
            depth += 1

    # Add a small buyer/use-case lane for common Luoke product selections.  This
    # improves retrieval intent without changing evidence matching or scoring.
    selected = {str(p.get("product_code") or "") for p in active_products}
    strategy_sets = [
        ({"AO-1010", "AO-1076", "AO-168"}, [
            "antioxidant polymer additives distributor company",
            "antioxidant masterbatch compounder manufacturer",
        ]),
        ({"HALS-770", "HALS-944", "HALS-622"}, [
            "HALS light stabilizer plastics distributor company",
            "light stabilizer coatings masterbatch manufacturer",
        ]),
        ({"UV-531", "UV-328", "UV-329", "UV-P", "UV-234"}, [
            "UV absorber stabilizer plastics distributor company",
            "UV absorber coatings masterbatch manufacturer",
        ]),
        ({"BDP", "DBDPE", "BDDP", "FR-245", "BPS"}, [
            "flame retardant distributor engineering plastics company",
            "flame retardant cable compound manufacturer",
        ]),
        ({"AO-1010", "AO-168", "HALS-770", "HALS-944"}, [
            "cable compound polymer additives manufacturer",
            "polyolefin compound wire cable additives company",
        ]),
        ({"CuI", "KBr"}, [
            "polyamide PA6 PA66 compounding engineering plastics manufacturer",
            "nylon glass fiber reinforced compound heat stabilizer manufacturer",
        ]),
    ]
    strategy_queries: list[str] = []
    for required, phrases in strategy_sets:
        if required.issubset(selected):
            strategy_queries.extend(phrases)
    # Single-grade/family searches still benefit from buyer intent even when a
    # full preset was not selected.
    categories = {str(p.get("category") or "") for p in active_products}
    family_intent = {
        "Antioxidant": "antioxidant polymer additives distributor compounder company",
        "HALS": "HALS light stabilizer plastics masterbatch distributor company",
        "UV Absorber": "UV absorber stabilizer plastics coatings distributor company",
        "Flame Retardant": "flame retardant engineering plastics cable compound distributor company",
        "Heat Stabilizer": "polyamide PA6 PA66 nylon engineering plastics compounder manufacturer",
    }
    for category in categories:
        if family_intent.get(category):
            strategy_queries.append(family_intent[category])

    # Keep this lane deliberately small so exact-grade fair sharing below still
    # dominates the bounded query budget.
    strategy_budget = min(4, max(0, cap - len(out)))
    for phrase in strategy_queries:
        if strategy_budget <= 0:
            break
        query = f"{phrase} {country}"
        key = " ".join(query.lower().split())
        if key in seen:
            continue
        seen.add(key)
        anchor = next((p for p in active_products if str(p.get("category") or "") in categories), active_products[0] if active_products else {})
        out.append({
            "product_code": str(anchor.get("product_code") or ""),
            "category": str(anchor.get("category") or ""),
            "country": country,
            "query": query,
            "query_type": "buyer_strategy",
            "strategy_scope": True,
        })
        strategy_budget -= 1

    per_product: list[tuple[str, list[tuple[str, str]]]] = []
    for p in active_products:
        code = p["product_code"]
        exact = _json_list(p, "exact_keywords_json")
        generic = _json_list(p, "generic_keywords_json")
        buyers = _json_list(p, "buyer_type_keywords_json")
        apps = _json_list(p, "application_keywords_json")
        candidates: list[tuple[str, str]] = []
        for kw in exact:
            candidates.append((f'{kw} distributor supplier company {country}', "exact"))
        for kw in generic:
            candidates.append((f'{kw} polymer additives distributor company {country}', "generic_distributor"))
            candidates.append((f'{kw} polymer additives supplier company {country}', "generic_supplier"))
        for kw in buyers:
            candidates.append((f'{kw} company manufacturer supplier {country}', "buyer_type"))
        for kw in apps:
            candidates.append((f'{kw} masterbatch compound manufacturer additives {country}', "application"))
        per_product.append((code, candidates))

    # Fair-share the bounded run budget across all selected products. The old
    # implementation exhausted the cap on the first products, which meant a
    # 5-product AO search could completely skip AO-168/AO-626.
    depth = 0
    while len(out) < cap:
        added_this_round = False
        for code, candidates in per_product:
            if depth >= len(candidates):
                continue
            query, kind = candidates[depth]
            key = " ".join(query.lower().split())
            if key not in seen:
                seen.add(key)
                out.append({
                    "product_code": code,
                    "country": country,
                    "query": query,
                    "query_type": kind,
                })
                added_this_round = True
                if len(out) >= cap:
                    return out
        if not added_this_round and all(depth >= len(candidates) for _, candidates in per_product):
            break
        depth += 1
    return out


def generate_retry_query(query: str, query_type: str | None, country: str) -> str:
    """Build one company-oriented retry query when the first retrieval has no commercial hits."""
    words = [w.strip('"') for w in str(query or "").split() if w.strip('"')]
    stop = {"supplier", "distributor", "company", "manufacturer", "polymer", "additives", country.lower()}
    core: list[str] = []
    for word in words:
        if word.lower() in stop:
            continue
        if word.lower() not in {x.lower() for x in core}:
            core.append(word)
    phrase = " ".join(core[:6]).strip()
    kind = str(query_type or "")
    if kind == "buyer_type":
        suffix = f"products contact {country}"
    elif kind == "application":
        suffix = f"masterbatch compounder company contact {country}"
    else:
        suffix = f"chemical company products contact {country}"
    return " ".join(x for x in (phrase, suffix) if x).strip()


_COMPANY_IDENTITY_GENERIC_TOKENS = {
    "additive", "additives", "antioxidant", "antioxidants", "chemical", "chemicals",
    "color", "colour", "compound", "compounds", "exporter", "exporters",
    "factory", "flame", "manufacturer", "manufacturers", "manufacturing",
    "masterbatch", "masterbatches", "plastic", "plastics", "polymer", "polymers",
    "product", "products", "retardant", "retardants", "stabilizer", "stabilizers",
    "supplier", "suppliers", "distributor", "distributors", "producer", "producers",
    "pigment", "pigments", "resin", "resins", "uv",
}
_COMPANY_IDENTITY_ROLE_TOKENS = {
    "manufacturer", "manufacturers", "supplier", "suppliers", "exporter", "exporters",
    "distributor", "distributors", "producer", "producers", "factory",
}
_COMPANY_IDENTITY_STOP_TOKENS = {"and", "or", "of", "for", "the", "a", "an"}
_COMPANY_LEGAL_RE = re.compile(
    r"(?i)(?:\b(?:pvt\.?|private|ltd\.?|limited|llc|fzc|fze|gmbh|inc\.?|"
    r"corporation|corp\.?|company\s+limited)\b|\bco\.?\s*,?\s*ltd\.?\b)"
)


# Multiword menu labels are not corporate identity. Do not strip single
# words such as Home, Contact or About, which may belong to a real brand.
_NAV_PREFIX = re.compile(
    r"(?i)^\s*(?:skip to (?:main )?content|contact us|about us|who we are|"
    r"company overview|company profile|our products|our services|sign in|"
    r"menu close|open menu)\b[\s|:;·–—-]*"
)


# Multiword navigation labels embedded inside a name are also page noise.
# Do not treat standalone words (e.g. Home Polymer) as navigation.
_NAV_BOUNDARY = re.compile(
    r"(?i)\b(?:skip to (?:main )?content|contact us|about us|who we are|"
    r"open menu|close menu|menu close)\b"
)


def strip_company_navigation_prefix(name: str) -> str:
    value = " ".join(str(name or "").split())
    while True:
        cleaned = _NAV_PREFIX.sub("", value, count=1).strip()
        if cleaned == value:
            return value
        value = cleaned


def company_identity_quality(company_name: str | None, domain: str | None = None) -> dict:
    """Detect SEO/product-page titles that should not become a CRM company name."""
    raw = " ".join(str(company_name or "").split()).strip(" ,;:-")
    tokens = re.findall(r"[a-z0-9]+", raw.lower())
    if not tokens:
        return {"suspicious": True, "reason": "公司名称为空或无法识别"}

    host = str(domain or "").strip().lower().split(":", 1)[0]
    platform_domain = next(
        (
            blocked for blocked in NON_COMPANY_PLATFORM_DOMAINS
            if host == blocked or host.endswith("." + blocked)
        ),
        None,
    )
    if not platform_domain:
        platform_domain = next((marker for marker in _NON_COMPANY_HOST_MARKERS if marker in host), None)
    if not platform_domain:
        host_tokens = {x for x in re.split(r"[^a-z0-9]+", host) if x}
        platform_domain = next((token for token in _NON_COMPANY_HOST_TOKENS if token in host_tokens), None)
    low_name = raw.lower()
    platform_name = next(
        (phrase for phrase in _NON_COMPANY_NAME_PATTERNS if phrase in low_name),
        None,
    )
    if not platform_name and "yellow pages" in low_name:
        platform_name = "yellow pages"
    if not platform_name and "easyfairs-internal" in low_name:
        platform_name = "easyfairs-internal"
    platform_signal = bool(platform_domain or platform_name)

    compact_name = re.sub(r"[^a-z0-9]", "", raw.lower())
    stem = (str(domain or "").split(".")[0] if domain else "").lower()
    compact_stem = re.sub(r"[^a-z0-9]", "", stem)
    domain_signal = bool(
        len(compact_stem) >= 4
        and (compact_stem in compact_name or compact_name in compact_stem)
    )
    legal_signal = bool(_COMPANY_LEGAL_RE.search(raw))
    role_signal = any(t in _COMPANY_IDENTITY_ROLE_TOKENS for t in tokens)
    content_tokens = [t for t in tokens if t not in _COMPANY_IDENTITY_STOP_TOKENS]
    generic_count = sum(t in _COMPANY_IDENTITY_GENERIC_TOKENS for t in content_tokens)
    meaningful = [t for t in content_tokens if t not in _COMPANY_IDENTITY_GENERIC_TOKENS]
    generic_ratio = generic_count / max(1, len(content_tokens))
    pure_generic_product_title = bool(
        content_tokens and not meaningful and generic_ratio >= 0.9 and not legal_signal
    )
    seo_phrase = bool(re.search(
        r"(?i)\b(?:manufacturers?|suppliers?|exporters?|distributors?|producers?)\b"
        r".{0,18}\b(?:and|&)\b.{0,18}"
        r"\b(?:manufacturers?|suppliers?|exporters?|distributors?|producers?)\b",
        raw,
    ))
    listicle_title = bool(re.search(
        r"(?i)\b(?:top|best)\s+\d+\b.*\b(?:companies|suppliers|manufacturers|distributors|producers)\b",
        raw,
    ))
    navigation_noise = (
        low_name.startswith("skip to main content")
        or low_name.startswith("english contact us company overview ")
        or strip_company_navigation_prefix(raw) != raw
        or bool(_NAV_BOUNDARY.search(raw))
    )
    tagline_noise = bool(
        re.search(r"\.{3,}|…|\|", raw)
        or re.search(r"(?i)^experience\s+in\b|\bcommitted towards you\b|\bstretches back\b",raw)
        or
        re.search(r"(?i)\bleading\b.{0,45}\bspecialists?\b", raw)
        or (
            not legal_signal
            and re.search(r"(?i)\bwhere\b.{3,75}\b(?:becomes?|meets?|begins?|starts?)\b", raw)
        )
        or re.search(r"(?i):\s*your\s*$", raw)
        or re.search(r"(?i)\btoday\s*$", raw)
        or re.search(r"(?i)^great\s+performance\s+", raw)
        or re.search(
            r"(?i)^\s*(?:the\s+)?(?:reputable|leading|trusted|reliable|experienced|"
            r"professional|premier|renowned|well[- ]known)\b.{0,90}"
            r"\b(?:manufacturers?|suppliers?|exporters?|distributors?|producers?|traders?)\b"
            r".{0,90}\b(?:since\s+(?:19|20)\d{2}|for\s+\d+\s+years)\b",
            raw,
        )
    )
    descriptive_spanish = bool(re.search(
        r"(?i)\bexpertos?\s+en\b.*\bpara\s+la\s+industria\b", raw
    ))
    role_terms = re.findall(
        r"(?i)\b(?:manufacturers?|suppliers?|exporters?|distributors?|producers?|traders?|wholesalers?)\b",
        raw,
    )
    role_chain = len({x.lower() for x in role_terms}) >= 2 and not legal_signal and not domain_signal
    # Web search titles describe pages, products and markets. A geographical
    # qualifier or a sales slogan is not a corporate identity, even when the
    # page happens to sit on the company's actual website.
    page_heading_noise = bool(
        low_name in {
            "about", "about us", "who we are", "home", "main home", "homepage", "welcome",
            "contact", "contact us", "products", "our products",
            "company profile", "our company", "services", "our services",
            "chi siamo", "nosotros", "sobre nosotros", "à propos",
        }
        or re.match(
            r"(?i)^\s*(?:global|worldwide|international|leading|trusted|"
            r"premier|professional)\s+(?:supplier|manufacturer|distributor|"
            r"provider|source)\s+of\b", raw
        )
        or re.match(
            r"(?i)^\s*(?:(?:color|colour|additive|plastic|plastics|polymer|"
            r"masterbatch|masterbatches|chemical|chemicals|resin|resins|"
            r"flame\s+retardant|uv\s+absorber)\s+){1,4}"
            r"(?:manufacturers?|suppliers?|distributors?|producers?|exporters?)"
            r"\s+(?:in|from|for)\s+[a-z][a-z\s-]{2,40}$", raw
        )
        or re.match(
            r"(?i)^\s*distribuzione\s+(?:di\s+)?materie\s+plastiche"
            r"(?:\s+in\s+\w+)?\s*$", raw
        )
    ) and not legal_signal

    suspicious = bool(
        platform_signal
        or pure_generic_product_title
        or page_heading_noise
        or listicle_title
        or navigation_noise
        or tagline_noise
        or descriptive_spanish
        or role_chain
        or (
            role_signal
            and not legal_signal
            and not domain_signal
            and (seo_phrase or len(meaningful) <= 1 or generic_ratio >= 0.75)
        )
    )
    reason = None
    if platform_signal:
        reason = (
            "候选主体是商业目录/Marketplace/第三方平台，不是可直接开发的目标公司"
        )
    elif suspicious:
        reason = (
            "公司主名称疑似产品/SEO网页标题，缺少可识别品牌、域名品牌匹配或企业主体后缀；"
            "需用官网 About/Contact/页脚主体或其他权威企业资料确认真实公司名"
        )
    return {
        "suspicious": suspicious,
        "reason": reason,
        "legal_signal": legal_signal,
        "domain_signal": domain_signal,
        "role_signal": role_signal,
        "platform_signal": platform_signal,
        "platform_domain": platform_domain,
        "platform_name_signal": platform_name,
        "generic_ratio": round(generic_ratio, 3),
        "pure_generic_product_title": pure_generic_product_title,
        "listicle_title": listicle_title,
        "navigation_noise": navigation_noise,
        "tagline_noise": tagline_noise,
        "descriptive_spanish": descriptive_spanish,
        "role_chain": role_chain,
        "page_heading_noise": page_heading_noise,
        "meaningful_tokens": meaningful,
    }


def normalize_candidate_identity(company_name: str | None, website: str | None) -> dict:
    return {
        "company_name": str(company_name or "").strip(),
        "normalized_name": norm_name(company_name),
        "domain": extract_domain(website),
        "website": str(website or "").strip() or None,
    }


def dedup_candidate(conn, *, company_name: str | None, website: str | None) -> dict:
    from prospect_discovery_repository import DiscoveryRepository
    return dedup_from_repository(DiscoveryRepository(conn,dialect="sqlite"),company_name=company_name,website=website)


def dedup_from_repository(repo, *, company_name: str | None, website: str | None) -> dict:
    """Do not merge different websites just because a search title repeats.

    "About Us" and "Masterbatch Manufacturer" can be the title of hundreds
    of unrelated official sites. A shared normalized name is not independent
    company-identity evidence when both records have distinct domains.
    """
    ident = normalize_candidate_identity(company_name, website)
    domain, normalized = ident["domain"], ident["normalized_name"]

    if domain:
        row = repo.prospect_domain(domain)
        if row:
            return {**ident, "status": "possible_duplicate", "prospect_id": row["id"], "crm_customer_id": None}
    identity_ok=not company_identity_quality(company_name,domain)["suspicious"]
    if normalized and identity_ok:
        if domain:
            row = repo.prospect_name(normalized,without_domain=True)
        else:
            row = repo.prospect_name(normalized,without_domain=False)
        if row:
            return {**ident, "status": "possible_duplicate", "prospect_id": row["id"], "crm_customer_id": None}

    # The generic importer has a name-only fallback, unsafe when discovery has
    # a distinct website. Treat two different explicit domains as separate
    # identities until an authoritative company relationship is verified.
    crm_id = None
    if domain:
        existing=repo.customer_domain(domain)
        crm_id=existing["id"] if existing else None
    elif identity_ok:
        crm_id=repo.customer_name(company_name)
    if crm_id:
        return {**ident, "status": "existing_crm_customer", "prospect_id": None, "crm_customer_id": crm_id}
    return {**ident, "status": "new", "prospect_id": None, "crm_customer_id": None}


def classify_company_type(text: str | None) -> str | None:
    hay = " ".join(str(text or "").lower().split())
    if not hay:
        return None
    import prospect_business_identity as BUSINESS
    if BUSINESS.is_equipment_only(hay):
        return BUSINESS.EQUIPMENT_TYPE
    hits: list[str] = []
    # Portuguese distributor wording often describes an external supplier network
    # plus downstream supply rather than using the literal English word distributor.
    portuguese_supplier_network = (
        "fornecedores" in hay
        and any(term in hay for term in ("fornecemos", "fornecimento", "fornecimento de produtos"))
    )
    if portuguese_supplier_network:
        hits.append("distributor")
    for label, terms in TYPE_SIGNALS:
        if any(term in hay for term in terms):
            hits.append(label)
    # Prefer more specific operational types over generic manufacturer.
    for preferred in ("distributor", "trader", "masterbatch", "compounder", "manufacturer"):
        if preferred in hits:
            return preferred
    return None


def classify_buyer_fit(text: str | None, company_type: str | None, matches: Iterable[dict]) -> dict:
    """Classify prospect commercial role without treating every product supplier as a buyer."""
    hay = " ".join(str(text or "").lower().split())
    if company_type == "industrial_equipment_supplier":
        return {
            "fit": "industry_service_provider",
            "reason": "主营工业设备；下游行业应用不证明自身采购聚合物添加剂",
            "signals": ["equipment_supplier_not_polymer_processor"],
        }
    downstream_hits = [term for term in DOWNSTREAM_BUYER_SIGNALS if term in hay]
    supplier_hits = [term for term in ADDITIVE_SUPPLIER_SIGNALS if term in hay]
    manufacturing_signal = any(x in hay for x in ("manufacturer", "manufacture", "manufacturing", "producer", "produce", "we manufacture", "we produce"))
    # For a company that is already an additives supplier/manufacturer, a bare mention of
    # "masterbatch" or "compound" is too weak: it often appears only as application/served
    # industry text. Mixed peer+buyer requires explicit evidence that the company itself
    # manufactures/produces downstream masterbatch or compounds.
    # The grammatical subject matters. A raw-additive producer that makes
    # antioxidants *for masterbatch manufacturers* is not itself a processor.
    # Accept explicit own output, and keep role-label evidence only when it
    # is not a description of the customer's industry.
    modifiers = r"(?:(?:premium|high-quality|high-performance|custom|recycled|virgin|specialty|specialised|specialized|technical|functional|color|colour|additive|filler|plastic|polymer|cable|engineering|various)\s+){0,5}"
    own_downstream_patterns = (
        ("masterbatch manufacturing", r"\b(?:manufacturer|producer|maker)\s+of\s+" + modifiers + r"master\s*batch(?:es)?\b"),
        ("masterbatch manufacturing", r"\bwe\s+(?:manufacture|produce|make)\s+" + modifiers + r"master\s*batch(?:es)?\b"),
        ("compound manufacturing", r"\b(?:manufacturer|producer|maker)\s+of\s+" + modifiers + r"compounds?\b"),
        ("compound manufacturing", r"\bwe\s+(?:manufacture|produce|make)\s+" + modifiers + r"compounds?\b"),
    )
    own_downstream_hits = [label for label, pattern in own_downstream_patterns if re.search(pattern, hay)]
    own_role_patterns = (
        ("masterbatch manufacturing", r"\bmaster\s*batch(?:es)?\s+(?:manufacturer|producer|maker)\b"),
        ("compound manufacturing", r"\b(?:plastic|polymer|cable)?\s*compounds?\s+(?:manufacturer|producer|maker)\b"),
        ("compounder", r"\bcompounder\b"),
    )
    for label, pattern in own_role_patterns:
        for match in re.finditer(pattern, hay):
            prefix = re.split(r"[.!?;]", hay[:match.start()])[-1].strip()
            # Target/customer phrases are application evidence, not own role.
            if re.search(r"\b(?:for|to|serving|serve|supplies|supply|customers?|clients?|used by|sold to|supplied to)\s+(?:[\w&/-]+\s+){0,7}$", prefix + " "):
                continue
            suffix = hay[match.end():].lstrip()
            own_production_continuation = bool(re.match(
                r"(?:producing|manufacturing|making)\s+", suffix
            ))
            if not prefix or own_production_continuation or re.search(r"\b(?:we are|we're|is an?|as an?|leading|global|specialty|specialized|specialised)\s*(?:[\w&/-]+\s+){0,4}$", prefix+" "):
                own_downstream_hits.append(label)
                break
    own_downstream_hits = list(dict.fromkeys(own_downstream_hits))
    additive_product_signal = any(x in hay for x in (
        "polymer additives", "plastic additives", "functional additives", "antioxidant", "antioxidants",
        "uv stabilizer", "uv stabilizers", "light stabilizer", "light stabilizers",
        "flame retardant", "flame retardants",
    ))
    raw_additive_manufacturing_patterns = (
        r"\b(?:antioxidant|antioxidants|uv stabilizer|uv stabilizers|light stabilizer|light stabilizers|flame retardant|flame retardants|polymer additives|plastic additives|functional additives)\s+(?:manufacturer|producer|maker)\b",
        r"\b(?:manufacturer|producer|maker)\s+(?:(?:and|&)\s+distributor\s+)?of\s+(?:polymer additives|plastic additives|functional additives|antioxidants?|uv stabilizers?|light stabilizers?|flame retardants?)\b",
        r"\b(?:additives?|antioxidants?)\s+manufacturer\b",
        r"\bwe\s+(?:manufacture|produce|make)\s+(?:polymer additives|plastic additives|functional additives|antioxidants?|uv stabilizers?|light stabilizers?|flame retardants?)\b",
        r"\b(?:leading|global|specialty|specialised|specialized)\s+(?:supplier|provider|producer|manufacturer)\s+of\s+(?:polymer|plastic|performance|functional)?\s*additives?\b",
        r"\b(?:develop|develops|developing|manufacture|manufactures|manufacturing|produce|produces|producing)\s+(?:and\s+\w+\s+){0,2}(?:polymer|plastic|performance|functional)?\s*additives?\b",
    )
    raw_additive_manufacturing_signal = additive_product_signal and any(
        re.search(pattern, hay) for pattern in raw_additive_manufacturing_patterns
    )
    additive_portfolio_signal = any(x in hay for x in (
        "polymer additives", "antioxidant additives", "flame retardant additives",
        "uv stabilizer additives", "light stabilizer additives", "performance additives",
    ))
    if manufacturing_signal and additive_portfolio_signal:
        raw_additive_manufacturing_signal = True
    if manufacturing_signal and raw_additive_manufacturing_signal:
        supplier_hits.append("manufacturer + additive product")
    supplier_hits = list(dict.fromkeys(supplier_hits))
    has_downstream = bool(downstream_hits) or company_type in {"masterbatch", "compounder"}
    has_supplier_peer = bool(supplier_hits)
    distributor_role_signal = bool(
        re.search(r"\bdistributor\b", hay)
        or any(x in hay for x in (
            "distribution company", "distribution services", "distribution solutions",
            "distribution of chemicals", "distribution of polymer",
            "유통", "원료 유통", "원료 공급", "대리점", "공식 대리점", "총판",
        ))
        or ("fornecedores" in hay and any(x in hay for x in ("fornecemos", "fornecimento")))
    )
    trader_role_signal = bool(
        re.search(r"\btrader\b", hay)
        or any(x in hay for x in ("trading company", "chemical trading",
                              "무역회사", "무역업체", "무역업", "무역상사"))
    )

    if has_supplier_peer and own_downstream_hits:
        return {
            "fit": "mixed_peer_buyer",
            "reason": "同时发现同类添加剂生产和明确的自营下游配混/母粒制造，既有同行属性也可能外采",
            "signals": supplier_hits[:3] + own_downstream_hits[:3],
        }
    if has_supplier_peer:
        return {
            "fit": "supplier_peer",
            "reason": "主要证据指向同类添加剂生产/供应，缺少明确下游采购场景",
            "signals": supplier_hits[:4],
        }
    if ((company_type == "distributor" and distributor_role_signal)
            or (company_type == "trader" and trader_role_signal)):
        return {
            "fit": "distributor_buyer",
            "reason": f"添加剂/化工分销贸易类型：{company_type}，可能存在外采和转售需求",
            "signals": [company_type],
        }
    if has_downstream:
        return {
            "fit": "target_buyer",
            "reason": "发现聚合物配混、母粒或其他下游加工场景",
            "signals": downstream_hits[:4] or [str(company_type)],
        }
    return {
        "fit": "unknown",
        "reason": "现有官网证据不足以确认采购角色",
        "signals": [],
    }


def compute_review_priority(*, buyer_fit: str | None, matches: Iterable[dict],
                            country_validation_status: str | None, has_contact: bool,
                            total_score: int = 0) -> dict:
    """Deterministic human-review priority; does not change discovery qualification."""
    fit_points = {
        "target_buyer": 35,
        "distributor_buyer": 30,
        "mixed_peer_buyer": 20,
        "unknown": 5,
        "supplier_peer": 0,
    }.get(str(buyer_fit or "unknown"), 5)
    if buyer_fit == "supplier_peer":
        return {"score": 0, "tier": "low", "reason": "同行供应商默认不进入优先人工审核"}

    match_points = 0
    match_reason = "无明确产品证据"
    for m in matches:
        mt = str(m.get("match_type") or "")
        ms = int(m.get("match_score") or 0)
        pts = 30 if mt == "strong" else 20 if mt == "medium" and ms >= 25 else 10 if mt == "medium" else 0
        if pts > match_points:
            match_points = pts
            match_reason = f"最佳产品匹配 {mt}/{ms}"

    country_points = {"confirmed": 15, "likely": 10, "unknown": 0}.get(
        str(country_validation_status or "unknown"), 0
    )
    contact_points = 10 if has_contact else 0
    score_points = min(10, max(0, int(total_score or 0) // 10))
    total = min(100, fit_points + match_points + country_points + contact_points + score_points)
    tier = "high" if total >= 70 else "medium" if total >= 45 else "low"
    return {
        "score": total,
        "tier": tier,
        "reason": f"Buyer Fit {fit_points} + {match_reason} {match_points} + 国家 {country_points} + 联系方式 {contact_points} + 原评分 {score_points}",
    }


def _phone_prefix_is_distinct(country: str) -> bool:
    """Only use phone prefix as a country signal when it identifies one profile.

    +1 is shared by the United States and Canada, so treating it as decisive
    would make each country look like a conflict with the other.
    """
    profile=COUNTRY_PROFILES.get(country) or {}
    prefix=str(profile.get("phone_prefix") or "")
    if not prefix:
        return False
    return sum(1 for p in COUNTRY_PROFILES.values() if str(p.get("phone_prefix") or "") == prefix) == 1


def validate_candidate_country(target_country: str, domain: str | None, research: dict) -> dict:
    """Validate target country from independent public website signals."""
    target = COUNTRY_PROFILES.get(str(target_country or "").strip())
    if not target:
        return {"status": "unknown", "country": None, "reason": "未配置国家校验规则", "signals": []}

    domain = str(domain or "").lower()
    raw_combined = " ".join(str(research.get("combined_text") or "").split())
    text = " " + raw_combined.lower() + " "
    def _normalize_phone(value):
        raw = str(value or "").replace(" ", "").replace("-", "")
        if raw.startswith("00"):
            raw = "+" + raw[2:]
        return raw
    phones = [_normalize_phone(x) for x in (research.get("phones") or [])]
    signals: list[dict] = []
    target_kinds: set[str] = set()
    conflicts: list[dict] = []

    if domain.endswith(target["tld"]):
        signals.append({"kind": "tld", "value": target["tld"], "country": target_country})
        target_kinds.add("tld")
    if _phone_prefix_is_distinct(target_country) and any(p.startswith(target["phone_prefix"]) for p in phones):
        signals.append({"kind": "phone", "value": target["phone_prefix"], "country": target_country})
        target_kinds.add("phone")
    target_text = next((term.strip() for term in target["text"] if term in text), None)
    if target_text:
        signals.append({"kind": "text", "value": target_text, "country": target_country})
        target_kinds.add("text")
    target_legal = _match_legal_entity_signal(target_country, raw_combined)
    if target_legal:
        signals.append({"kind": "legal_entity", "value": target_legal, "country": target_country})
        target_kinds.add("legal_entity")

    for other_country, profile in COUNTRY_PROFILES.items():
        if other_country == target_country:
            continue
        if domain.endswith(profile["tld"]):
            conflicts.append({"kind": "tld", "value": profile["tld"], "country": other_country})
        if _phone_prefix_is_distinct(other_country) and any(p.startswith(profile["phone_prefix"]) for p in phones):
            conflicts.append({"kind": "phone", "value": profile["phone_prefix"], "country": other_country})
        other_text = next((term.strip() for term in profile["text"] if term in text), None)
        if other_text:
            conflicts.append({"kind": "text", "value": other_text, "country": other_country})
        other_legal = _match_legal_entity_signal(other_country, raw_combined)
        if other_legal:
            conflicts.append({"kind": "legal_entity", "value": other_legal, "country": other_country})

    conflict_kinds: dict[str, set[str]] = {}
    for signal in conflicts:
        conflict_kinds.setdefault(str(signal.get("country") or ""), set()).add(str(signal.get("kind") or ""))

    def _strong_conflict() -> tuple[str, set[str]] | None:
        for conflict_country, kinds in conflict_kinds.items():
            clean = {x for x in kinds if x}
            if "tld" in clean or "phone" in clean or len(clean) >= 2:
                return conflict_country, clean
        return None

    strong_conflict = _strong_conflict()
    if conflicts and not target_kinds:
        c = conflicts[0]
        return {
            "status": "mismatch", "country": c["country"],
            "reason": f"目标国家为 {target_country}，但官网证据指向 {c['country']}（{c['kind']}={c['value']}）",
            "signals": conflicts,
        }
    if len(target_kinds) == 1 and strong_conflict:
        conflict_country, kinds = strong_conflict
        return {
            "status": "mismatch", "country": conflict_country,
            "reason": f"目标国家 {target_country} 仅有单一弱信号，但官网存在 {conflict_country} 强定位证据：" + ", ".join(sorted(kinds)),
            "signals": signals + conflicts,
        }
    # A legal_entity text hit alone must never override a foreign ccTLD or phone
    # conflict when target_country has neither TLD nor phone evidence. If another
    # country also has >=2 text/legal signals (multinational footprint), stay `likely`.
    if target_kinds <= {"text", "legal_entity"} and strong_conflict:
        conflict_country, kinds = strong_conflict
        if "tld" in kinds or "phone" in kinds:
            return {
                "status": "mismatch", "country": conflict_country,
                "reason": f"目标国家 {target_country} 缺少域名/电话锚点，且官网存在 {conflict_country} 强定位证据：" + ", ".join(sorted(kinds)),
                "signals": signals + conflicts,
            }
        return {
            "status": "likely", "country": target_country,
            "reason": f"官网同时存在 {target_country} 与 {conflict_country} 的多国主体信号，暂保持 likely 待核验",
            "signals": signals + conflicts,
        }
    # Global sites often list many served/export markets. A lone target-country
    # text hit is not company-location evidence when several other countries are
    # named and there is no target TLD/phone.
    if target_kinds == {"text"}:
        other_text_countries = {str(x.get("country") or "") for x in conflicts if x.get("kind") == "text"}
        if len({x for x in other_text_countries if x}) >= 3:
            return {
                "status": "unknown", "country": None,
                "reason": f"官网同时提及多个国家，单一 {target_country} 文本不足以证明公司位于目标国家",
                "signals": signals + conflicts,
            }
    if len(target_kinds) >= 2:
        return {
            "status": "confirmed", "country": target_country,
            "reason": f"至少两类官网信号确认 {target_country}：" + ", ".join(sorted(target_kinds)),
            "signals": signals + conflicts,
        }
    if len(target_kinds) == 1:
        kind = next(iter(target_kinds))
        return {
            "status": "likely", "country": target_country,
            "reason": f"单一官网信号支持 {target_country}：{kind}",
            "signals": signals + conflicts,
        }
    return {
        "status": "unknown", "country": None,
        "reason": f"官网未发现足够证据确认目标国家 {target_country}",
        "signals": conflicts,
    }


def detect_hard_excluded_country(validation: dict | None) -> dict:
    """Fail closed only on strong Iran/Russia company-location evidence.

    A plain text mention can describe an export market, so it is not enough by itself.
    A direct mismatch, an excluded-country TLD, or two independent excluded-country
    signal kinds is strong enough to block candidate persistence.
    """
    data = validation or {}
    direct_country = str(data.get("country") or "")
    signals = [x for x in (data.get("signals") or []) if str(x.get("country") or "") in HARD_EXCLUDED_COUNTRIES]
    if data.get("status") == "mismatch" and direct_country in HARD_EXCLUDED_COUNTRIES:
        return {
            "blocked": True,
            "country": direct_country,
            "reason": f"官网国家校验明确指向禁止开发国家 {direct_country}",
            "signals": signals,
        }
    by_country: dict[str, set[str]] = {}
    for signal in signals:
        country = str(signal.get("country") or "")
        by_country.setdefault(country, set()).add(str(signal.get("kind") or ""))
    for country, kinds in by_country.items():
        if "tld" in kinds or len({x for x in kinds if x}) >= 2:
            return {
                "blocked": True,
                "country": country,
                "reason": f"官网存在禁止开发国家 {country} 的强定位证据：" + ", ".join(sorted(x for x in kinds if x)),
                "signals": [x for x in signals if x.get("country") == country],
            }
    return {"blocked": False, "country": None, "reason": None, "signals": signals}


@dataclass(frozen=True)
class ProductMatch:
    product_code: str
    match_type: str
    match_score: int
    reason: str
    matched_terms: tuple[str, ...]
    negative_terms: tuple[str, ...] = ()


@functools.lru_cache(maxsize=2048)
def _compiled_term_pattern(needle: str) -> re.Pattern:
    pattern = re.escape(needle).replace(r"\ ", r"\s+")
    return re.compile(rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", re.IGNORECASE)


def _term_in_text(term: str, hay: str) -> bool:
    """Match configured keywords without letting short Latin tokens hit inside words.

    Examples: PPO must match "PPO compound" but not "support"; AO-168 must
    not accidentally match a longer alphanumeric token. CJK/Hangul phrases
    keep substring semantics because word-boundary rules are not reliable there.
    """
    needle = " ".join(str(term or "").lower().split())
    if not needle:
        return False
    if not needle.isascii():
        return needle in hay
    # Fast C-level substring check when hay is already lowercased/space-normalized.
    if " " not in needle:
        if needle not in hay and needle not in hay.lower():
            return False
    elif "\n" not in hay and "\t" not in hay and "  " not in hay:
        if needle not in hay and needle not in hay.lower():
            return False
    return _compiled_term_pattern(needle).search(hay) is not None


def _exact_term_context_ok(product: dict, term: str, hay: str) -> bool:
    code = str(product.get("product_code") or "").strip().upper()
    contexts = AMBIGUOUS_EXACT_CONTEXT.get(code)
    if not contexts or str(term or "").strip().upper() != code:
        return True
    needle = " ".join(str(term or "").lower().split())
    if not needle:
        return False
    pattern = re.escape(needle).replace(r"\ ", r"\s+")
    for hit in re.finditer(
        rf"(?<![a-z0-9]){pattern}(?![a-z0-9])", hay, re.IGNORECASE
    ):
        start = max(0, hit.start() - AMBIGUOUS_EXACT_CONTEXT_RADIUS)
        end = min(len(hay), hit.end() + AMBIGUOUS_EXACT_CONTEXT_RADIUS)
        local = hay[start:end]
        if any(_term_in_text(ctx, local) for ctx in contexts):
            return True
    return False


def match_product(product: dict, text: str | None) -> ProductMatch | None:
    hay = " ".join(str(text or "").lower().split())
    if not hay:
        return None
    negatives = tuple(t for t in _json_list(product, "negative_keywords_json") if _term_in_text(t, hay))
    if negatives:
        return ProductMatch(
            product["product_code"], "negative", 0,
            "命中排除词：" + ", ".join(negatives), (), negatives,
        )

    exact = tuple(
        t for t in _json_list(product, "exact_keywords_json")
        if _term_in_text(t, hay) and _exact_term_context_ok(product, t, hay)
    )
    if exact:
        return ProductMatch(
            product["product_code"], "strong", 40,
            "发现目标产品/精确同义词：" + ", ".join(exact), exact,
        )
    generic = tuple(t for t in _json_list(product, "generic_keywords_json") if _term_in_text(t, hay))
    if generic:
        return ProductMatch(
            product["product_code"], "medium", 25,
            "发现同类添加剂：" + ", ".join(generic), generic,
        )
    buyer = tuple(t for t in _json_list(product, "buyer_type_keywords_json") if _term_in_text(t, hay))
    if buyer:
        return ProductMatch(
            product["product_code"], "medium", 20,
            "符合目标客户类型：" + ", ".join(buyer), buyer,
        )
    apps = tuple(t for t in _json_list(product, "application_keywords_json") if _term_in_text(t, hay))
    if apps:
        return ProductMatch(
            product["product_code"], "medium", 15,
            "发现对应应用/生产场景：" + ", ".join(apps), apps,
        )
    weak = tuple(t for t in WEAK_TERMS if _term_in_text(t, hay))
    if weak:
        return ProductMatch(
            product["product_code"], "weak", 5,
            "仅发现泛行业信号：" + ", ".join(weak), weak,
        )
    return None


def simple_score(*, exact=False, category=False, distributor=False,
                 compounder=False, has_contact=False, negative=False,
                 weak_only=False, qualified_threshold: int = 60) -> dict:
    """MVP score: transparent fixed weights, never an AI-generated number."""
    reasons: list[dict] = []
    if exact:
        reasons.append({"signal": "exact_product", "score": 40})
    if category:
        reasons.append({"signal": "same_additive_category", "score": 25})
    if distributor:
        reasons.append({"signal": "polymer_additives_distributor", "score": 20})
    if compounder:
        reasons.append({"signal": "compound_masterbatch", "score": 15})
    if has_contact:
        reasons.append({"signal": "valid_contact", "score": 10})
    score = sum(x["score"] for x in reasons)
    if negative:
        return {"total_score": 0, "status": "rejected", "reasons": reasons, "negative": True}
    if weak_only:
        return {"total_score": min(score, 59), "status": "discovered", "reasons": reasons, "negative": False}
    return {
        "total_score": score,
        "status": "qualified" if score >= max(40, min(int(qualified_threshold), 90)) else "discovered",
        "reasons": reasons,
        "negative": False,
    }
