"""DS-09-07 Polyvia child-source adapter discovered through EuPC."""
from __future__ import annotations
import prospect_source_lifecycle_v3 as LIFE

import html
import re
import urllib.parse

import requests

import prospect_discovery_service as DS
import prospect_source_identity_resolver as R
import prospect_website_research as PWR

ENTRY = "https://www.polyvia.fr/fr/entreprises-plasturgie"
BASE = "https://www.polyvia.fr"
MAX_SCAN = 1600
RESOLUTION_LIMIT = 15
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/130 Safari/537.36"

POSITIVE_CATEGORY = {"plasturgiste": 6, "recyclage": 3, "intégré": 2, "utilisateur": 1}
NEGATIVE_CATEGORY = {
    "fabricant de machines | mouliste", "services", "institutionnel",
    "bureau d'étude", "matières plastiques", "métallurgie",
}
NEGATIVE_NAME = ("consult", "machine", "mould", "moule", "outillage", "service", "institut", "cluster")
BLOCKED_DOMAINS = (
    "polyvia.fr", "polyvia-solutions.fr", "groupe-ispa.fr", "emploi-plasturgie.org",
    "les-emballages-plastiques.fr", "hs-scripts.com", "axept.io", "matomo.cloud",
    "google", "facebook", "linkedin", "youtube", "instagram",
)


def _clean(value) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))).strip()


def _fetch(url: str, fetcher=None) -> str:
    if fetcher:
        raw = fetcher(url)
        if hasattr(raw, "read"):
            raw = raw.read()
        return raw.decode("utf-8", "ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
    response = requests.get(url, headers={"User-Agent": UA}, timeout=30)
    response.raise_for_status()
    return response.text


def extract_listing(page: str, limit: int = MAX_SCAN) -> list[dict]:
    chunks = re.split(r'(?=<div class="views-row">)', str(page or ""))
    out = []
    for chunk in chunks:
        cat = re.search(
            r'<span[^>]*class="info-text font-weight-semi-bold"[^>]*>\s*(.*?)\s*</span>',
            chunk, re.S | re.I,
        )
        name = re.search(
            r'field--name-name[\s\S]*?<div class="field__item">(.*?)</div>',
            chunk, re.S | re.I,
        )
        link = re.search(
            r'<a[^>]+class="link stretched-link"[^>]+href="([^"]+)"',
            chunk, re.I,
        )
        if not (name and link):
            continue
        href = urllib.parse.urljoin(BASE, html.unescape(link.group(1)))
        row = {
            "company_name": _clean(name.group(1)),
            "category": _clean(cat.group(1)) if cat else "",
            "profile_url": href,
            "source_url": ENTRY,
            "source_type": "association",
        }
        row["source_context_text"] = row["category"]
        out.append(row)
        if len(out) >= limit:
            break
    return out


def listing_score(row: dict) -> int:
    name = str(row.get("company_name") or "").casefold()
    category = str(row.get("category") or "").casefold()
    if any(term in name for term in NEGATIVE_NAME):
        return -20
    if category in NEGATIVE_CATEGORY:
        return -15
    return POSITIVE_CATEGORY.get(category, 0)


def parse_profile(page: str) -> dict:
    text = _clean(page)
    domains = []
    for token in re.findall(
        r'\b(?:www\.)?[a-z0-9][a-z0-9.-]+\.(?:com|fr|net|eu|org|biz|io|co|group|solutions)\b',
        text, re.I,
    ):
        domain = token.casefold().removeprefix("www.")
        if any(blocked in domain for blocked in BLOCKED_DOMAINS):
            continue
        if domain not in domains:
            domains.append(domain)
    phone = None
    m = re.search(r'(?<!\d)(?:0|\+33)[1-9](?:[ .-]?\d{2}){4}(?!\d)', text)
    if m:
        phone = m.group(0)
    return {
        "website": ("https://" + domains[0]) if domains else None,
        "phone": phone,
        "profile_text": text[:12000],
    }


def directory_buyer_role(identity: dict) -> dict:
    category = str(identity.get("category") or "").casefold()
    if category == "plasturgiste":
        return {
            "fit": "target_buyer",
            "reason": "Polyvia explicitly classifies the company as Plasturgiste; purchase remains unverified",
            "signals": ["polyvia_plasturgiste"],
        }
    return {"fit": "unknown", "reason": "Polyvia category alone is not enough for Buyer ICP", "signals": []}


def verified_site_buyer_role(resolution: dict, research_fn=None) -> dict:
    if resolution.get("status") != "verified":
        return {"fit": "unknown", "reason": "official site unresolved", "signals": []}
    website = (resolution.get("resolution") or {}).get("website")
    if not website:
        return {"fit": "unknown", "reason": "official site missing", "signals": []}
    research = (research_fn or PWR.research_website)(website, [], max_pages=3)
    text = research.get("combined_text") or ""
    lower = text.casefold()
    machinery = (
        "fabricant de machines", "machines pour", "machine de", "mouliste",
        "outillage", "équipements pour", "equipements pour",
    )
    if any(x in lower for x in machinery):
        return {
            "fit": "unknown",
            "reason": "verified official site primarily describes plastics machinery/tooling",
            "signals": ["official_site_machinery_nonbuyer"],
            "negative_nonbuyer": True,
        }
    role = DS.classify_buyer_fit(text, research.get("company_type"), [])
    if role.get("fit") in {"target_buyer","distributor_buyer","mixed_peer_buyer","supplier_peer"}:
        return role
    downstream = (
        "injection plastique", "injection des plastiques", "extrusion", "thermoform",
        "rotomoul", "transformation plastique", "transformation des plastiques",
        "pièces plastiques", "pieces plastiques", "emballage plastique",
        "films plastiques", "tubes plastiques", "profilés plastiques", "profiles plastiques",
        "recyclage plastique", "plastique recyclé", "plastique recycle",
    )
    if "plast" in lower and any(x in lower for x in downstream):
        return {
            "fit": "target_buyer",
            "reason": "verified official site shows downstream plastics processing/application activity; purchase remains unverified",
            "signals": ["polyvia_verified_downstream_processor"],
        }
    return role


def recover_source(item: dict, identity_limit: int = RESOLUTION_LIMIT, fetcher=None,
                   search_fn=None, research_fn=None,scan_cursor=None) -> dict:
    try:
        listing = extract_listing(_fetch(str(item.get("entry_url") or ENTRY), fetcher), MAX_SCAN)
        fetch_status = "direct_static_html"
    except Exception as exc:
        return {
            "status":"fetch_failed","fetch_status":"fetch_failed","error":f"{type(exc).__name__}: {exc}",
            "scanned_count":0,"eligible_count":0,"selected_count":0,"verified_count":0,
            "buyer_ready_count":0,"pilot_ready":False,"identities":[],"resolutions":[],
            "filter":"polyvia_category_profile_identity_gate",
        }

    eligible = [x for x in listing if listing_score(x) >= 0]
    eligible.sort(key=lambda x: (listing_score(x), x["company_name"]), reverse=True)
    selected, next_cursor = LIFE.scan_window(eligible,max(1,min(int(identity_limit or 1),RESOLUTION_LIMIT)),scan_cursor)
    identities = []
    resolutions = []
    for row in selected:
        identity = dict(row)
        try:
            profile = parse_profile(_fetch(row["profile_url"], fetcher))
        except Exception:
            profile = {"website":None,"phone":None,"profile_text":""}
        identity.update(profile)
        identity["source_context_text"] = " ".join(
            x for x in (identity.get("category"), identity.get("profile_text")) if x
        )[:5000]
        identities.append(identity)
        if not identity.get("website"):
            resolutions.append({
                "status":"source_identity_only","identity":identity,
                "diagnostics":{"reason":"polyvia_profile_website_missing_no_search_guess"},
            })
            continue
        direct = dict(identity)
        direct["profile_url"] = identity["website"]
        resolutions.append(R.resolve_official_site(
            direct, country="France", search_fn=search_fn, research_fn=research_fn,
        ))

    verified = [x for x in resolutions if x.get("status") == "verified"]
    buyer_ready = []
    for row in verified:
        directory_role = directory_buyer_role(row.get("identity") or {})
        try:
            site_role = verified_site_buyer_role(row, research_fn)
        except Exception:
            site_role = {"fit":"unknown","reason":"website buyer research failed","signals":[]}
        role = site_role
        if (
            site_role.get("fit") == "unknown"
            and not site_role.get("negative_nonbuyer")
            and directory_role.get("fit") == "target_buyer"
        ):
            role = directory_role
        row["site_buyer_role"] = role
        if role.get("fit") in {"target_buyer","distributor_buyer","mixed_peer_buyer"}:
            buyer_ready.append(row)

    return {"scan_cursor":next_cursor,
        "status":"recovery_compatible" if len(verified) >= 2 else (
            "identity_extracted_but_unresolved" if identities else fetch_status
        ),
        "fetch_status":fetch_status,
        "scanned_count":len(listing),
        "eligible_count":len(eligible),
        "selected_count":len(selected),
        "verified_count":len(verified),
        "buyer_ready_count":len(buyer_ready),
        "pilot_ready":len(verified) >= 2 and len(buyer_ready) >= 1,
        "identities":identities,
        "resolutions":resolutions,
        "filter":"polyvia_category_profile_identity_gate",
    }
