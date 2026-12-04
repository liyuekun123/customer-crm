"""Evidence-based customer country and IANA timezone inference.

Resolves a customer's working timezone from all available CRM evidence so cold
outreach scheduling and human approval never dead-end on a blank country/tz:

1. Explicit `tz` or `country` field on the customer record (including primary
   commercial timezone for multi-timezone markets when city is unspecified).
2. Explicit country/city/phone clues in `profile_md`, `notes`, or `region`
   (e.g., official website legal address scraped during CRM research).
3. International calling codes in contact phone numbers (`(+34)`, `+82`, etc.).
4. Company domain / email ccTLD, regional email providers, or unambiguous
   legal entity suffixes (`S.p.A.`, `S.A.U.`, `GmbH`, `Sp. z o.o.`, etc.).
5. Reasonable commercial-hours fallback (`Europe/Berlin`) when `allow_fallback`
   is True and zero geographic clues exist anywhere.

Never overwrites an already-confirmed country or timezone, and never bypasses
country exclusion rules.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

import services as SV


DEFAULT_FALLBACK_TZ = "Europe/Berlin"

# Primary commercial / capital timezone for multi-timezone non-excluded markets
# when the customer record has a country but no city-level IANA timezone yet.
MULTI_TZ_PRIMARY: dict[str, str] = {
    "美国": "America/New_York",
    "加拿大": "America/Toronto",
    "巴西": "America/Sao_Paulo",
    "澳大利亚": "Australia/Sydney",
    "墨西哥": "America/Mexico_City",
    "西班牙": "Europe/Madrid",
    "葡萄牙": "Europe/Lisbon",
    "印度尼西亚": "Asia/Jakarta",
    "哈萨克斯坦": "Asia/Almaty",
    "智利": "America/Santiago",
    "厄瓜多尔": "America/Guayaquil",
    "刚果": "Africa/Kinshasa",
    "刚果民主共和国": "Africa/Kinshasa",
    "蒙古": "Asia/Ulaanbaatar",
}

# Unambiguous international dialing prefixes -> (normalized Chinese country, IANA tz)
# Checked longest-prefix-first; intentionally excludes ambiguous +1 / +7.
CALLING_CODE_GEO: tuple[tuple[str, str, str], ...] = (
    ("886", "中国台湾", "Asia/Taipei"),
    ("880", "孟加拉国", "Asia/Dhaka"),
    ("852", "中国香港", "Asia/Hong_Kong"),
    ("971", "阿联酋", "Asia/Dubai"),
    ("966", "沙特阿拉伯", "Asia/Riyadh"),
    ("962", "约旦", "Asia/Amman"),
    ("961", "黎巴嫩", "Asia/Beirut"),
    ("968", "阿曼", "Asia/Muscat"),
    ("965", "科威特", "Asia/Kuwait"),
    ("974", "卡塔尔", "Asia/Qatar"),
    ("973", "巴林", "Asia/Bahrain"),
    ("972", "以色列", "Asia/Jerusalem"),
    ("420", "捷克", "Europe/Prague"),
    ("421", "斯洛伐克", "Europe/Bratislava"),
    ("351", "葡萄牙", "Europe/Lisbon"),
    ("353", "爱尔兰", "Europe/Dublin"),
    ("358", "芬兰", "Europe/Helsinki"),
    ("359", "保加利亚", "Europe/Sofia"),
    ("380", "乌克兰", "Europe/Kyiv"),
    ("381", "塞尔维亚", "Europe/Belgrade"),
    ("385", "克罗地亚", "Europe/Zagreb"),
    ("386", "斯洛文尼亚", "Europe/Ljubljana"),
    ("212", "摩洛哥", "Africa/Casablanca"),
    ("213", "阿尔及利亚", "Africa/Algiers"),
    ("216", "突尼斯", "Africa/Tunis"),
    ("234", "尼日利亚", "Africa/Lagos"),
    ("254", "肯尼亚", "Africa/Nairobi"),
    ("593", "厄瓜多尔", "America/Guayaquil"),
    ("598", "乌拉圭", "America/Montevideo"),
    ("506", "哥斯达黎加", "America/Costa_Rica"),
    ("507", "巴拿马", "America/Panama"),
    ("998", "乌兹别克斯坦", "Asia/Tashkent"),
    ("94", "斯里兰卡", "Asia/Colombo"),
    ("92", "巴基斯坦", "Asia/Karachi"),
    ("91", "印度", "Asia/Kolkata"),
    ("90", "土耳其", "Europe/Istanbul"),
    ("84", "越南", "Asia/Ho_Chi_Minh"),
    ("82", "韩国", "Asia/Seoul"),
    ("81", "日本", "Asia/Tokyo"),
    ("66", "泰国", "Asia/Bangkok"),
    ("65", "新加坡", "Asia/Singapore"),
    ("64", "新西兰", "Pacific/Auckland"),
    ("63", "菲律宾", "Asia/Manila"),
    ("62", "印度尼西亚", "Asia/Jakarta"),
    ("61", "澳大利亚", "Australia/Sydney"),
    ("60", "马来西亚", "Asia/Kuala_Lumpur"),
    ("58", "委内瑞拉", "America/Caracas"),
    ("57", "哥伦比亚", "America/Bogota"),
    ("56", "智利", "America/Santiago"),
    ("55", "巴西", "America/Sao_Paulo"),
    ("54", "阿根廷", "America/Argentina/Buenos_Aires"),
    ("52", "墨西哥", "America/Mexico_City"),
    ("51", "秘鲁", "America/Lima"),
    ("49", "德国", "Europe/Berlin"),
    ("48", "波兰", "Europe/Warsaw"),
    ("47", "挪威", "Europe/Oslo"),
    ("46", "瑞典", "Europe/Stockholm"),
    ("45", "丹麦", "Europe/Copenhagen"),
    ("44", "英国", "Europe/London"),
    ("43", "奥地利", "Europe/Vienna"),
    ("41", "瑞士", "Europe/Zurich"),
    ("40", "罗马尼亚", "Europe/Bucharest"),
    ("39", "意大利", "Europe/Rome"),
    ("36", "匈牙利", "Europe/Budapest"),
    ("34", "西班牙", "Europe/Madrid"),
    ("33", "法国", "Europe/Paris"),
    ("32", "比利时", "Europe/Brussels"),
    ("31", "荷兰", "Europe/Amsterdam"),
    ("30", "希腊", "Europe/Athens"),
    ("27", "南非", "Africa/Johannesburg"),
    ("20", "埃及", "Africa/Cairo"),
)

# Unambiguous ccTLD -> (country, tz). Excludes globalised ccTLDs (.co, .io, .ai, .me, .tv).
CCTLD_GEO: dict[str, tuple[str, str]] = {
    ".es": ("西班牙", "Europe/Madrid"),
    ".de": ("德国", "Europe/Berlin"),
    ".it": ("意大利", "Europe/Rome"),
    ".fr": ("法国", "Europe/Paris"),
    ".pl": ("波兰", "Europe/Warsaw"),
    ".tr": ("土耳其", "Europe/Istanbul"),
    ".com.tr": ("土耳其", "Europe/Istanbul"),
    ".in": ("印度", "Asia/Kolkata"),
    ".co.in": ("印度", "Asia/Kolkata"),
    ".kr": ("韩国", "Asia/Seoul"),
    ".co.kr": ("韩国", "Asia/Seoul"),
    ".jp": ("日本", "Asia/Tokyo"),
    ".co.jp": ("日本", "Asia/Tokyo"),
    ".vn": ("越南", "Asia/Ho_Chi_Minh"),
    ".com.vn": ("越南", "Asia/Ho_Chi_Minh"),
    ".th": ("泰国", "Asia/Bangkok"),
    ".co.th": ("泰国", "Asia/Bangkok"),
    ".id": ("印度尼西亚", "Asia/Jakarta"),
    ".co.id": ("印度尼西亚", "Asia/Jakarta"),
    ".my": ("马来西亚", "Asia/Kuala_Lumpur"),
    ".com.my": ("马来西亚", "Asia/Kuala_Lumpur"),
    ".sg": ("新加坡", "Asia/Singapore"),
    ".com.sg": ("新加坡", "Asia/Singapore"),
    ".br": ("巴西", "America/Sao_Paulo"),
    ".com.br": ("巴西", "America/Sao_Paulo"),
    ".mx": ("墨西哥", "America/Mexico_City"),
    ".com.mx": ("墨西哥", "America/Mexico_City"),
    ".pe": ("秘鲁", "America/Lima"),
    ".com.pe": ("秘鲁", "America/Lima"),
    ".com.co": ("哥伦比亚", "America/Bogota"),
    ".ar": ("阿根廷", "America/Argentina/Buenos_Aires"),
    ".com.ar": ("阿根廷", "America/Argentina/Buenos_Aires"),
    ".cl": ("智利", "America/Santiago"),
    ".uk": ("英国", "Europe/London"),
    ".co.uk": ("英国", "Europe/London"),
    ".nl": ("荷兰", "Europe/Amsterdam"),
    ".be": ("比利时", "Europe/Brussels"),
    ".se": ("瑞典", "Europe/Stockholm"),
    ".dk": ("丹麦", "Europe/Copenhagen"),
    ".no": ("挪威", "Europe/Oslo"),
    ".fi": ("芬兰", "Europe/Helsinki"),
    ".cz": ("捷克", "Europe/Prague"),
    ".sk": ("斯洛伐克", "Europe/Bratislava"),
    ".pt": ("葡萄牙", "Europe/Lisbon"),
    ".at": ("奥地利", "Europe/Vienna"),
    ".ch": ("瑞士", "Europe/Zurich"),
    ".ro": ("罗马尼亚", "Europe/Bucharest"),
    ".hu": ("匈牙利", "Europe/Budapest"),
    ".gr": ("希腊", "Europe/Athens"),
    ".ua": ("乌克兰", "Europe/Kyiv"),
    ".au": ("澳大利亚", "Australia/Sydney"),
    ".com.au": ("澳大利亚", "Australia/Sydney"),
    ".nz": ("新西兰", "Pacific/Auckland"),
    ".ca": ("加拿大", "America/Toronto"),
    ".za": ("南非", "Africa/Johannesburg"),
    ".co.za": ("南非", "Africa/Johannesburg"),
    ".ae": ("阿联酋", "Asia/Dubai"),
    ".sa": ("沙特阿拉伯", "Asia/Riyadh"),
    ".eg": ("埃及", "Africa/Cairo"),
    ".pk": ("巴基斯坦", "Asia/Karachi"),
    ".bd": ("孟加拉国", "Asia/Dhaka"),
    ".tw": ("中国台湾", "Asia/Taipei"),
    ".com.tw": ("中国台湾", "Asia/Taipei"),
    ".hk": ("中国香港", "Asia/Hong_Kong"),
    ".ma": ("摩洛哥", "Africa/Casablanca"),
    ".dz": ("阿尔及利亚", "Africa/Algiers"),
    ".tn": ("突尼斯", "Africa/Tunis"),
}

REGIONAL_EMAIL_DOMAIN_GEO: dict[str, tuple[str, str]] = {
    "naver.com": ("韩国", "Asia/Seoul"),
    "daum.net": ("韩国", "Asia/Seoul"),
    "hanmail.net": ("韩国", "Asia/Seoul"),
    "nate.com": ("韩国", "Asia/Seoul"),
    "kakao.com": ("韩国", "Asia/Seoul"),
    "rediffmail.com": ("印度", "Asia/Kolkata"),
    "wp.pl": ("波兰", "Europe/Warsaw"),
    "o2.pl": ("波兰", "Europe/Warsaw"),
    "onet.pl": ("波兰", "Europe/Warsaw"),
    "interia.pl": ("波兰", "Europe/Warsaw"),
    "libero.it": ("意大利", "Europe/Rome"),
    "virgilio.it": ("意大利", "Europe/Rome"),
    "tiscali.it": ("意大利", "Europe/Rome"),
    "web.de": ("德国", "Europe/Berlin"),
    "gmx.de": ("德国", "Europe/Berlin"),
    "t-online.de": ("德国", "Europe/Berlin"),
    "orange.fr": ("法国", "Europe/Paris"),
    "wanadoo.fr": ("法国", "Europe/Paris"),
    "laposte.net": ("法国", "Europe/Paris"),
    "uol.com.br": ("巴西", "America/Sao_Paulo"),
    "terra.com.br": ("巴西", "America/Sao_Paulo"),
    "bol.com.br": ("巴西", "America/Sao_Paulo"),
}

# Explicit address / country mentions in profile_md / scraped legal pages.
# Require delimiter/word boundary around English names to prevent false hits.
TEXT_COUNTRY_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = tuple(
    (re.compile(pat, re.I), country, tz)
    for pat, country, tz in (
        (r"(?:[-–—,]\s*|\b(?:in|of|address|headquarters|location|country)\s*[:：]?\s*)(?:spain|españa)\b|\bcastell[oó]n\b|\bvalencia,\s*spain\b|\bmadrid,\s*spain\b|\bbarcelona,\s*spain\b", "西班牙", "Europe/Madrid"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:germany|deutschland)\b", "德国", "Europe/Berlin"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:italy|italia)\b", "意大利", "Europe/Rome"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)france\b", "法国", "Europe/Paris"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:poland|polska)\b", "波兰", "Europe/Warsaw"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:turkey|türkiye|turkiye)\b", "土耳其", "Europe/Istanbul"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:united kingdom|great britain|england)\b", "英国", "Europe/London"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)netherlands\b", "荷兰", "Europe/Amsterdam"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)belgium\b", "比利时", "Europe/Brussels"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)sweden\b", "瑞典", "Europe/Stockholm"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)denmark\b", "丹麦", "Europe/Copenhagen"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)switzerland\b", "瑞士", "Europe/Zurich"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)austria\b", "奥地利", "Europe/Vienna"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)portugal\b", "葡萄牙", "Europe/Lisbon"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:czech republic|czechia)\b", "捷克", "Europe/Prague"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)romania\b", "罗马尼亚", "Europe/Bucharest"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)hungary\b", "匈牙利", "Europe/Budapest"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)greece\b", "希腊", "Europe/Athens"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)india\b", "印度", "Asia/Kolkata"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:south korea|republic of korea|seoul,\s*korea)\b", "韩国", "Asia/Seoul"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)japan\b", "日本", "Asia/Tokyo"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:vietnam|viet nam)\b", "越南", "Asia/Ho_Chi_Minh"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)thailand\b", "泰国", "Asia/Bangkok"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)indonesia\b", "印度尼西亚", "Asia/Jakarta"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)malaysia\b", "马来西亚", "Asia/Kuala_Lumpur"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)singapore\b", "新加坡", "Asia/Singapore"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)philippines\b", "菲律宾", "Asia/Manila"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)pakistan\b", "巴基斯坦", "Asia/Karachi"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)bangladesh\b", "孟加拉国", "Asia/Dhaka"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:united arab emirates|dubai,\s*u\.?a\.?e\.?|abu dhabi)\b", "阿联酋", "Asia/Dubai"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)saudi arabia\b", "沙特阿拉伯", "Asia/Riyadh"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)egypt\b", "埃及", "Africa/Cairo"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)south africa\b", "南非", "Africa/Johannesburg"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)morocco\b", "摩洛哥", "Africa/Casablanca"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)algeria\b", "阿尔及利亚", "Africa/Algiers"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:brazil|brasil)\b", "巴西", "America/Sao_Paulo"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:mexico|méxico)\b", "墨西哥", "America/Mexico_City"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:peru|perú)\b", "秘鲁", "America/Lima"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)colombia\b", "哥伦比亚", "America/Bogota"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)argentina\b", "阿根廷", "America/Argentina/Buenos_Aires"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)chile\b", "智利", "America/Santiago"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)(?:united states|u\.s\.a\.?)\b", "美国", "America/New_York"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)canada\b", "加拿大", "America/Toronto"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)australia\b", "澳大利亚", "Australia/Sydney"),
        (r"(?:[-–—,]\s*|\b(?:in|country)\s*[:：]?\s*)taiwan\b", "中国台湾", "Asia/Taipei"),
    )
)

ENTITY_SUFFIX_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = tuple(
    (re.compile(pat, re.I), country, tz)
    for pat, country, tz in (
        (r"\bs\.p\.a\.?\b|\bs\.r\.l\.?\b", "意大利", "Europe/Rome"),
        (r"\bs\.a\.u\.?\b|\bs\.l\.u\.?\b", "西班牙", "Europe/Madrid"),
        (r"\bgmbh\b", "德国", "Europe/Berlin"),
        (r"\bsp\.\s*z\s*o\.o\.?\b", "波兰", "Europe/Warsaw"),
        (r"\bsan\.?\s*ve\s*tic\.?|\ba\.ş\.?\b|\bkimya\b", "土耳其", "Europe/Istanbul"),
        (r"\bs\.a\.?\s+de\s+c\.v\.?\b", "墨西哥", "America/Mexico_City"),
        (r"\bb\.v\.?\b", "荷兰", "Europe/Amsterdam"),
        (r"\bsdn\.?\s*bhd\.?\b", "马来西亚", "Asia/Kuala_Lumpur"),
        (r"\bpte\.?\s*ltd\.?\b", "新加坡", "Asia/Singapore"),
        (r"^pt\.?\s+", "印度尼西亚", "Asia/Jakarta"),
    )
)

# Matches explicit international phone prefixes like (+34) 964..., +82-10..., +49 30..., +82010...
_INTL_PHONE_RE = re.compile(r"(?:\(\s*\+(\d{2,3})\s*\)|\+(\d{2,3})(?=[\s\-().]|\d{7,12}\b))")


def _extract_calling_code_geo(text: str) -> tuple[str, str] | None:
    raw = str(text or "")
    if "+" not in raw:
        return None
    for match in _INTL_PHONE_RE.finditer(raw):
        digits = (match.group(1) or match.group(2) or "").strip()
        if not digits:
            continue
        # Only match exact prefix of the captured calling-code group (avoid matching
        # random local 10-digit numbers like +7219225262 where "+72" is not a country code).
        for code, country, tz in CALLING_CODE_GEO:
            if digits == code or (match.group(2) and digits.startswith(code) and len(digits) == 3 and code in ("82", "91", "90", "84", "81", "66", "65", "62", "61", "60", "55", "52", "51", "49", "48", "44", "39", "34", "33", "31", "27", "20")):
                # If no separator after +CC, require at least 9 digits total after '+' (e.g. +8201077051994)
                if match.group(1):
                    return country, tz
                tail = raw[match.start() + 1:]
                only_digits = re.match(r"[\d\s\-().]{8,20}", tail)
                if only_digits:
                    compact = re.sub(r"\D", "", only_digits.group(0))
                    if 9 <= len(compact) <= 15 and compact.startswith(code):
                        return country, tz
    return None


def _extract_domain_geo(domains_or_emails: Sequence[str]) -> tuple[str, str] | None:
    hosts: list[str] = []
    for item in domains_or_emails:
        val = str(item or "").strip().lower()
        if not val:
            continue
        if "@" in val:
            val = val.rsplit("@", 1)[1]
        val = re.sub(r"^https?://", "", val).split("/", 1)[0].strip(".")
        if val:
            hosts.append(val)
    for host in hosts:
        if host in REGIONAL_EMAIL_DOMAIN_GEO:
            return REGIONAL_EMAIL_DOMAIN_GEO[host]
        if "indonesia" in host:
            return "印度尼西亚", "Asia/Jakarta"
        if "malaysia" in host:
            return "马来西亚", "Asia/Kuala_Lumpur"
        if "vietnam" in host:
            return "越南", "Asia/Ho_Chi_Minh"
        if "thailand" in host:
            return "泰国", "Asia/Bangkok"
        if "brasil" in host or "brazil" in host:
            return "巴西", "America/Sao_Paulo"
        if "mexico" in host:
            return "墨西哥", "America/Mexico_City"
    for host in hosts:
        # Check longer compound suffixes first (.com.br before .br)
        for suffix in sorted(CCTLD_GEO.keys(), key=len, reverse=True):
            if host.endswith(suffix):
                return CCTLD_GEO[suffix]
    return None


def infer_customer_geo(
    customer: Mapping[str, Any] | None,
    *,
    contacts: Sequence[Mapping[str, Any]] | None = None,
    to_addr: str | None = None,
    allow_fallback: bool = True,
) -> dict[str, Any] | None:
    """Infer `(country, tz)` from explicit fields, profile/phone/domain clues, or fallback."""
    cust = dict(customer) if customer else {}
    raw_country = str(cust.get("country") or "").strip() or None
    raw_tz = str(cust.get("tz") or "").strip() or None

    # 1. Explicit tz / single-tz country already supported by services.tz_for
    direct = SV.tz_for(raw_country, raw_tz)
    if direct:
        return {"country": raw_country, "tz": direct, "source": "customer_field", "inferred": False}

    # 1b. Known multi-timezone non-excluded country without explicit city tz
    if raw_country:
        try:
            from importers import common as _C
            norm = _C.normalize_country(raw_country) or raw_country
        except Exception:
            norm = raw_country
        primary = MULTI_TZ_PRIMARY.get(norm) or MULTI_TZ_PRIMARY.get(raw_country)
        if primary:
            return {"country": norm, "tz": primary, "source": "country_primary_tz", "inferred": True}

    # 2. Explicit address / country mentions in scraped official profile_md / region / notes
    text_blobs = [
        str(cust.get("region") or ""),
        str(cust.get("profile_md") or ""),
        str(cust.get("notes") or ""),
    ]
    combined_text = "\n".join(b for b in text_blobs if b.strip())
    for pat, country, tz in TEXT_COUNTRY_PATTERNS:
        if pat.search(combined_text):
            return {"country": country, "tz": tz, "source": "profile_text_evidence", "inferred": True}

    # 3. International calling code from contact phones or profile_md
    phone_sources: list[str] = []
    for c in contacts or ():
        p = str(dict(c).get("phone") or "").strip()
        if p:
            phone_sources.append(p)
    if combined_text:
        phone_sources.append(combined_text)
    for src in phone_sources:
        hit = _extract_calling_code_geo(src)
        if hit:
            return {"country": hit[0], "tz": hit[1], "source": "phone_calling_code", "inferred": True}

    # 4. Domain / email ccTLD & regional webmail providers
    dom_candidates: list[str] = []
    if cust.get("domain"):
        dom_candidates.append(str(cust["domain"]))
    if to_addr:
        dom_candidates.append(str(to_addr))
    for c in contacts or ():
        e = str(dict(c).get("email") or "").strip()
        if e:
            dom_candidates.append(e)
    dom_hit = _extract_domain_geo(dom_candidates)
    if dom_hit:
        return {"country": dom_hit[0], "tz": dom_hit[1], "source": "domain_or_email_tld", "inferred": True}

    # 5. Unambiguous legal entity suffix in company name or profile legal line
    name_blob = f"{cust.get('name') or ''}\n{combined_text[:1500]}"
    for pat, country, tz in ENTITY_SUFFIX_PATTERNS:
        if pat.search(name_blob):
            return {"country": country, "tz": tz, "source": "company_legal_suffix", "inferred": True}

    # 6. Reasonable default fallback when zero geographic clues exist
    if allow_fallback:
        return {
            "country": raw_country,
            "tz": DEFAULT_FALLBACK_TZ,
            "source": "fallback_default_europe_berlin",
            "inferred": True,
        }
    return None


def resolve_for_customer(
    conn,
    customer_id: str | None,
    *,
    to_addr: str | None = None,
    repository=None,
    allow_fallback: bool = True,
) -> dict[str, Any] | None:
    """Resolve `(country, tz)` for a customer_id safely on SQLite or PostgreSQL."""
    cust_basic = None
    if repository is not None and customer_id:
        try:
            row = repository.country(customer_id)
            if row is not None:
                cust_basic = {"country": row["country"], "tz": row["tz"]}
        except Exception:
            cust_basic = None
    if cust_basic is not None:
        direct = SV.tz_for(cust_basic.get("country"), cust_basic.get("tz"))
        if direct:
            return {
                "country": cust_basic.get("country"),
                "tz": direct,
                "source": "customer_field",
                "inferred": False,
            }

    full_cust: dict[str, Any] = dict(cust_basic or {})
    contacts: list[dict[str, Any]] = []
    if conn is not None and customer_id and not getattr(repository, "_p3_role", False):
        try:
            row = conn.execute(
                "SELECT id, name, domain, country, region, tz, notes, profile_md FROM customers WHERE id=?",
                (customer_id,),
            ).fetchone()
            if row is not None:
                full_cust = dict(row)
            c_rows = conn.execute(
                "SELECT email, phone FROM contacts WHERE customer_id=?",
                (customer_id,),
            ).fetchall()
            contacts = [dict(r) for r in c_rows]
        except Exception:
            pass

    return infer_customer_geo(
        full_cust,
        contacts=contacts,
        to_addr=to_addr,
        allow_fallback=allow_fallback,
    )
