"""Conservative candidate-name sanity gate shared by Agent and sales funnel.

An SEO heading, site navigation or a generic product category is not a company
identity. Detection only requires identity repair; never rejects a candidate.
"""
from __future__ import annotations

import re
import prospect_discovery_service as DISCOVERY

NAV={"search","news","contact","welcome","home","about","menu","phone"}
BAD_EXACT={"antioxidants","irganox 1010","ao-168","home","about","about us","contact","products"}
BAD_PHRASES=(
    "manufacturer in","supplier in","manufacturers and suppliers",
    "antioxidant masterbatch manufacturer","additive masterbatch manufacturing",
    "specialty chemical manufacturer","global supplier of",
    "born and brought up","hindered phenolic antioxidant",
    "distribuzione materie plastiche in italia",
    "search news contact welcome",
)


EMAIL_RE = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9.-]+\.[a-z]{2,}", re.I)
TRAILING_SEO_NOISE_RE = re.compile(
    r"(?:\bsearch\s+for\b|\bsearch\b|\bskip\s+to\s+content\b|\bhome\s*page\b|\bwelcome\s+to\b)\s*$",
    re.I,
)
POSTAL_CLUTTER_RE = re.compile(r"\b(?:viale|via|strada|strasse|straße|street|avenue|road|blvd)\b.{0,30}\b\d{4,6}\b", re.I)


def needs_repair(name,domain=None):
    original=" ".join(str(name or "").split()).strip()
    low=original.casefold()
    if not original or len(original)>90 or low in BAD_EXACT:return True
    if EMAIL_RE.search(original):return True
    if TRAILING_SEO_NOISE_RE.search(original):return True
    if POSTAL_CLUTTER_RE.search(original):return True
    if any(x in low for x in BAD_PHRASES):return True
    if len(set(re.findall(r"[a-z]+",low)) & NAV)>=3:return True
    if low.startswith(("home -","search news ","about -")):return True
    if low.endswith((" phone"," tel."," phone.")):return True
    return bool(DISCOVERY.company_identity_quality(original,domain).get("suspicious"))
