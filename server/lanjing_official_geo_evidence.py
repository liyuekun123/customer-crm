"""Conservative first-party OFFICE location evidence, not ccTLD geo guessing.

The caller must FIRST independently verify the exact company's homepage.
This parser operates only on that same verified first-party site's public
contact/address text. A marketing country list, generic TLD, MX result,
global office directory, or an unresolved multi-zone country is not enough.
"""
from __future__ import annotations

import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import urlsplit


# Country names are deliberately explicit; a country suffix alone cannot
# populate an authoritative field. Prefer the source's own language.
COUNTRIES = (
    ("美国", r"\b(?:United States(?: of America)?|USA|U\.S\.A\.)\b"),
    ("加拿大", r"\bCanada\b"),
    ("墨西哥", r"\b(?:Mexico|México)\b"),
    ("印度", r"\bIndia\b"),
    ("日本", r"\bJapan\b"),
    ("瑞典", r"\bSweden\b"),
    ("意大利", r"\bItaly\b"),
    ("阿联酋", r"\b(?:United Arab Emirates|UAE|U\.A\.E\.)\b"),
    ("土耳其", r"\b(?:Turkey|Türkiye|Turkiye)\b"),
    ("越南", r"\b(?:Vietnam|Viet Nam|Việt Nam)\b"),
    ("韩国", r"\b(?:South Korea|Republic of Korea)\b"),
    ("德国", r"\bGermany\b"),
    ("英国", r"\b(?:United Kingdom|UK|England)\b"),
    ("法国", r"\bFrance\b"),
    ("波兰", r"\bPoland\b"),
    ("荷兰", r"\b(?:Netherlands|Holland)\b"),
    ("泰国", r"\bThailand\b"),
    ("马来西亚", r"\bMalaysia\b"),
    ("印尼", r"\bIndonesia\b"),
    ("巴基斯坦", r"\bPakistan\b"),
    ("巴西", r"\bBrazil\b"),
    ("南非", r"\bSouth Africa\b"),
)
ONE_ZONE = {
    "印度":"Asia/Kolkata", "日本":"Asia/Tokyo",
    "瑞典":"Europe/Stockholm", "意大利":"Europe/Rome",
    "阿联酋":"Asia/Dubai", "土耳其":"Europe/Istanbul",
    "越南":"Asia/Ho_Chi_Minh", "韩国":"Asia/Seoul",
    "德国":"Europe/Berlin", "英国":"Europe/London",
    "法国":"Europe/Paris", "波兰":"Europe/Warsaw",
    "荷兰":"Europe/Amsterdam", "泰国":"Asia/Bangkok",
    "马来西亚":"Asia/Kuala_Lumpur", "印尼":None,  # multiple zones
    "巴基斯坦":"Asia/Karachi", "南非":"Africa/Johannesburg",
}
_ADDR = re.compile(
    r"(?i)(?:\b(?:registered\s+office|headquarters|head\s+office|"
    r"office\s+address|factory\s+address|contact\s+address|"
    r"postal\s+address|address|location|located\s+at)\b)"
    r"\s*(?:[:：\-]\s*|\s+)")
_US_STATES = {
    "New York":"America/New_York","Pennsylvania":"America/New_York",
    "North Carolina":"America/New_York","Georgia":"America/New_York",
    "Massachusetts":"America/New_York","New Jersey":"America/New_York",
    "California":"America/Los_Angeles","Washington":"America/Los_Angeles",
    "Oregon":"America/Los_Angeles","Texas":"America/Chicago",
    "Illinois":"America/Chicago","Wisconsin":"America/Chicago",
    "Minnesota":"America/Chicago","Louisiana":"America/Chicago",
    "Colorado":"America/Denver","Utah":"America/Denver",
    "Arizona":"America/Phoenix",
}
_US_CODES = {
    "NY":"America/New_York","PA":"America/New_York",
    "NC":"America/New_York","GA":"America/New_York",
    "MA":"America/New_York","NJ":"America/New_York",
    "CA":"America/Los_Angeles","WA":"America/Los_Angeles",
    "OR":"America/Los_Angeles","TX":"America/Chicago",
    "IL":"America/Chicago","WI":"America/Chicago",
    "MN":"America/Chicago","LA":"America/Chicago",
    "CO":"America/Denver","UT":"America/Denver",
    "AZ":"America/Phoenix",
}


def _zone(country: str, snippet: str) -> str | None:
    if country in ONE_ZONE:
        return ONE_ZONE[country]
    if country == "墨西哥":
        if re.search(r"(?i)\b(?:Toluca|Mexico City|Ciudad de México|"
                     r"CDMX|Monterrey|Guadalajara)\b",snippet):
            return "America/Mexico_City"
        if re.search(r"(?i)\b(?:Tijuana|Mexicali)\b",snippet):
            return "America/Tijuana"
        return None
    if country == "美国":
        candidates=set()
        for state,zone in _US_STATES.items():
            if re.search(r"(?i)\b"+re.escape(state)+r"\b",snippet):
                candidates.add(zone)
        for code,zone in _US_CODES.items():
            # Postal state abbreviations require postal punctuation/ZIP,
            # never an English substring such as "IN" in "INDUSTRY".
            if re.search(r"[,\s]"+code+r"\s+\d{5}(?:-\d{4})?\b",snippet):
                candidates.add(zone)
        return next(iter(candidates)) if len(candidates)==1 else None
    if country == "加拿大":
        if re.search(r"(?i)\b(?:Ontario|Quebec|Québec|Ottawa|Toronto|Montreal)\b",snippet):
            return "America/Toronto"
        if re.search(r"(?i)\b(?:British Columbia|Vancouver)\b",snippet):
            return "America/Vancouver"
    return None


def infer_verified_office_geo(verified_website: str, site: dict) -> dict | None:
    """Return evidence only for ONE explicit geographic office address.

    Pages have already been fetched by an independent safe first-party
    resolver. Multiple offices/countries or a state-less multi-zone country
    are deliberately left unresolved rather than guessed.
    """
    host=(urlsplit(verified_website).hostname or "").lower().removeprefix("www.")
    if not host:
        return None
    pages=site.get("pages") or []
    found=[]
    for page in pages[:8]:
        if not isinstance(page,dict):continue
        url=str(page.get("url") or "")
        if (urlsplit(url).scheme not in ("https","http")
                or (urlsplit(url).hostname or "").lower().removeprefix("www.")!=host):
            continue
        text=str(page.get("text") or "")[:20000]
        for mark in list(_ADDR.finditer(text))[:12]:
            snippet=text[mark.start():mark.start()+260].split("\n\n",1)[0]
            countries={country for country,pattern in COUNTRIES
                       if re.search(pattern,snippet,re.I)}
            if len(countries)!=1:continue
            country=next(iter(countries))
            zone=_zone(country,snippet)
            if zone:
                try:ZoneInfo(zone)
                except ZoneInfoNotFoundError:continue
            found.append({"country":country,"tz":zone,"source_url":url,
                          "excerpt":re.sub(r"\s+"," ",snippet)[:260],
                          "evidence_kind":"verified_first_party_office_address"})
    if not found:return None
    unique={(f["country"],f["tz"]) for f in found}
    # Never choose a random branch across multiple countries/timezones.
    if len(unique)!=1:return None
    first=found[0]
    return first
