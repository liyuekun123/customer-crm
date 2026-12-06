"""Conservative candidate-name sanity gate shared by Agent and sales funnel.

An SEO heading, site navigation or a generic product category is not a company
identity. Detection only requires identity repair; never rejects a candidate.
"""
from __future__ import annotations

import re
import prospect_discovery_service as DISCOVERY

NAV={"search","news","contact","welcome","home","about","menu","phone"}
BAD_EXACT={
    "antioxidants","irganox 1010","ao-168","home","about","about us","contact","products",
    "strona główna","strona glowna","accueil","startseite","inicio","página inicial","pagina inicial",
    "ana sayfa","trang chủ","trang chu","主页","首页","a world of trust",
}
BAD_PHRASES=(
    "manufacturer in","supplier in","manufacturers and suppliers",
    "antioxidant masterbatch manufacturer","additive masterbatch manufacturing",
    "specialty chemical manufacturer","global supplier of",
    "born and brought up","hindered phenolic antioxidant",
    "distribuzione materie plastiche in italia",
    "search news contact welcome",
    "our products range","offer our product","why sripol",
    "recykling i przetwórstwo tworzyw sztucznych",
    "specialty rubber compounding partner",
    "compounding & calendering manufacturer",
    "chemical distributor uk",
    "specialist polyurethane suppliers",
)


EMAIL_RE = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", re.I)
TRAILING_SEO_NOISE_RE = re.compile(
    r"(?:\bsearch\s+for\b|\bsearch\b|\bskip\s+to\s+content\b|\bhome\s*page\b|\bwelcome\s+to\b|\bhotline\b)\s*$",
    re.I,
)
TRAILING_DANGLING_WORD_RE = re.compile(r"\b(?:has|have|is|are|was|were|with|the|our|your)\s*$", re.I)
POSTAL_CLUTTER_RE = re.compile(r"\b(?:viale|via|strada|strasse|straße|street|avenue|road|blvd)\b.{0,30}\b\d{4,6}\b", re.I)
LEGAL_SUFFIX_RE = re.compile(r"\b(?:s\.?r\.?l\.?|gmbh|ltd\.?|inc\.?|llc|sp\.?\s*z|b\.?v\.?|s\.?a\.?|pte\.?|sdn\.?|bhd\.?|co\.?|corp\.?|jsc|a\.?s\.?|s\.?p\.?a\.?)\b", re.I)
DUPLICATED_PHRASE_RE = re.compile(r"\b([a-z0-9]{4,}(?:\s+[a-z0-9]{3,}){0,3})\s+\1\b", re.I)


def needs_repair(name,domain=None):
    raw = str(name or "")
    if "\ufeff" in raw or "\u200b" in raw:
        return True
    original=" ".join(raw.split()).strip()
    low=original.casefold()
    if not original or len(original)>90 or low in BAD_EXACT:return True
    if EMAIL_RE.search(original):return True
    if TRAILING_SEO_NOISE_RE.search(original):return True
    if POSTAL_CLUTTER_RE.search(original):return True
    if any(x in low for x in BAD_PHRASES):return True
    if len(set(re.findall(r"[a-z]+",low)) & NAV)>=3:return True
    if low.startswith(("home -","search news ","about -","company ","industry ")):return True
    if low.endswith((" phone"," tel."," phone.")):return True
    words = original.split()
    if len(words) >= 4 and TRAILING_DANGLING_WORD_RE.search(original):
        return True
    if original.count(",") >= 2 and not LEGAL_SUFFIX_RE.search(original):
        return True
    if DUPLICATED_PHRASE_RE.search(original):
        return True
    if len(words) >= 3 and words[0].casefold() == words[-1].casefold() and len(words[0]) >= 4:
        return True
    return bool(DISCOVERY.company_identity_quality(original,domain).get("suspicious"))
