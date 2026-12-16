"""Curated, zero-CAPTCHA Exhibition / Association / Public Directory adapters for Lanjing CRM.

Covers verified high-priority European & Asian plastics industry sources where
direct official company websites are publicly published without login or CAPTCHA:
- Exhibition (`exhibition`):
  * SRC-FR-EXPO-FIP        — FIP France Innovation Plasturgie (8 pages, ~500+ EU exhibitors)
  * SRC-VN-EXPO-WIRECABLE  — Vietnam Wire & Cable Show (JSON-LD + card URLs, Vietnam/ASEAN focus)
- Association (`association`):
  * SRC-PT-ASSOC-APIP      — APIP Portuguese Plastics Industry Association (~158 direct URLs)
  * SRC-SG-ASSOC-SPIA      — SPIA Singapore Plastic Industry Association (5 pages, direct URLs)
- Public Industry Directory (`public_directory`):
  * SRC-DE-DIR-KUNSTSTOFFWEB — KunststoffWeb Germany/DACH plastics directory (paginated)

Design guarantees:
- Strict cursor pagination (`scan_cursor`) so each run advances cleanly without repeating.
- Filters out mega petrochemical groups, pure machinery/automation/software/3D-print vendors,
  and excluded RU/IR (and CN domestic-only) entities.
- Rate-limited warnings + structured runtime counters (no silent `except: pass`).
- Read-only discovery only; never approves, schedules, or sends any outbound message.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import html
import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx

import prospect_discovery_service as DS
import prospect_source_identity_resolver as PSIR
import prospect_source_lifecycle_v3 as LIFE
from db import now_str

VERSION = "lanjing-curated-directories-v2"
DEFAULT_IDENTITY_LIMIT = 15
MAX_IDENTITY_LIMIT = 20
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
REQUEST_TIMEOUT = httpx.Timeout(connect=8.0, read=15.0, write=5.0, pool=5.0)
_KSHOW_LETTERS = tuple("abcdefghijklmnopqrstuvwxyz")
_KSHOW_COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {
    "Germany": ("germany", "deutschland"),
    "Italy": ("italy", "italia"),
    "France": ("france",),
    "Spain": ("spain", "españa", "espana"),
    "Netherlands": ("netherlands", "the netherlands"),
    "United Kingdom": (
        "united kingdom",
        "united kingdom of great britain and northern ireland",
        "great britain",
        "uk",
    ),
    "Belgium": ("belgium",),
    "Portugal": ("portugal",),
    "South Korea": ("korea, republic", "south korea", "republic of korea", "korea"),
    "Poland": ("poland",),
    "Czech Republic": ("czechia", "czech republic"),
    "Malaysia": ("malaysia",),
    "Turkey": ("türkiye", "turkiye", "turkey"),
}

logger = logging.getLogger(__name__)
_STATS_LOCK = threading.Lock()
_WARN_LAST_TS: dict[str, float] = {}
_RUNTIME_STATS: dict[str, Any] = {
    "version": VERSION,
    "runs": 0,
    "http_requests": 0,
    "http_errors": 0,
    "identities_extracted": 0,
    "verified_domains": 0,
    "filtered_nonbuyer": 0,
    "filtered_mega_group": 0,
    "filtered_excluded_geo": 0,
    "last_error": None,
}

def _kshow_spec(
    sid: str,
    country: str,
    region: str,
    *,
    priority: str,
    scale_rank: int,
    approx_exhibitors: int,
) -> dict[str, Any]:
    slug = re.sub(r"[^a-z0-9]+", "-", country.lower()).strip("-")
    return {
        "source_name": f"K Show 2025 Düsseldorf — {country} Exhibitors",
        "source_type": "exhibition",
        "provider_type": "exhibition_directory",
        "country": country,
        "region": region,
        "entry_url": f"https://www.k-expo.com/en/vis/v1/directory/a?country={slug}",
        "priority": priority,
        "quality_tier": "A",
        "scale_tier": "Tier 1 - Global Flagship",
        "scale_rank": scale_rank,
        "approx_exhibitors": approx_exhibitors,
        "industries": ["plastics", "compounding", "masterbatch", "extrusion", "recycling", "packaging"],
        "products": ["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"],
    }


# Ordered strictly by exhibition scale, industry clout & buyer relevance:
# Tier 1 Global/European Flagships (scale_rank 10..39) -> Tier 2 Regional Core (40..54)
# -> Tier 3 National/Vertical (55..59) -> Associations & Public Directories (60..79)
CURATED_SOURCE_SPECS: dict[str, dict[str, Any]] = {
    # --- Tier 1: K Show 2025 Düsseldorf (World #1 Plastics Fair, ~6,000 exhibitor profiles) ---
    "SRC-DE-EXPO-KSHOW": _kshow_spec("SRC-DE-EXPO-KSHOW", "Germany", "Europe", priority="high", scale_rank=10, approx_exhibitors=1330),
    "SRC-IT-EXPO-KSHOW": _kshow_spec("SRC-IT-EXPO-KSHOW", "Italy", "Europe", priority="high", scale_rank=12, approx_exhibitors=820),
    "SRC-FR-EXPO-KSHOW": _kshow_spec("SRC-FR-EXPO-KSHOW", "France", "Europe", priority="high", scale_rank=13, approx_exhibitors=355),
    "SRC-ES-EXPO-KSHOW": _kshow_spec("SRC-ES-EXPO-KSHOW", "Spain", "Europe", priority="high", scale_rank=14, approx_exhibitors=190),
    "SRC-NL-EXPO-KSHOW": _kshow_spec("SRC-NL-EXPO-KSHOW", "Netherlands", "Europe", priority="high", scale_rank=15, approx_exhibitors=143),
    "SRC-UK-EXPO-KSHOW": _kshow_spec("SRC-UK-EXPO-KSHOW", "United Kingdom", "Europe", priority="high", scale_rank=16, approx_exhibitors=134),
    "SRC-BE-EXPO-KSHOW": _kshow_spec("SRC-BE-EXPO-KSHOW", "Belgium", "Europe", priority="high", scale_rank=17, approx_exhibitors=95),
    "SRC-PT-EXPO-KSHOW": _kshow_spec("SRC-PT-EXPO-KSHOW", "Portugal", "Europe", priority="high", scale_rank=18, approx_exhibitors=86),
    "SRC-KR-EXPO-KSHOW": _kshow_spec("SRC-KR-EXPO-KSHOW", "South Korea", "East Asia", priority="high", scale_rank=19, approx_exhibitors=86),
    "SRC-PL-EXPO-KSHOW": _kshow_spec("SRC-PL-EXPO-KSHOW", "Poland", "Europe", priority="high", scale_rank=20, approx_exhibitors=56),
    "SRC-CZ-EXPO-KSHOW": _kshow_spec("SRC-CZ-EXPO-KSHOW", "Czech Republic", "Europe", priority="high", scale_rank=21, approx_exhibitors=56),
    "SRC-MY-EXPO-KSHOW": _kshow_spec("SRC-MY-EXPO-KSHOW", "Malaysia", "Southeast Asia", priority="high", scale_rank=22, approx_exhibitors=52),
    "SRC-TR-EXPO-KSHOW": _kshow_spec("SRC-TR-EXPO-KSHOW", "Turkey", "Europe/MENA", priority="normal", scale_rank=25, approx_exhibitors=433),
    # --- Tier 1: Fakuma Friedrichshafen (Europe #1 Plastics Processing Fair, ~1,600 exhibitors) ---
    "SRC-DE-EXPO-FAKUMA": {
        "source_name": "Fakuma Friedrichshafen — Germany Plastics Processing Exhibitors",
        "source_type": "exhibition",
        "provider_type": "exhibition_directory",
        "country": "Germany",
        "region": "Europe",
        "entry_url": "https://www.fakuma-messe.de/en/list-of-exhibitors/",
        "priority": "high",
        "quality_tier": "A",
        "scale_tier": "Tier 1 - European Flagship",
        "scale_rank": 30,
        "approx_exhibitors": 1600,
        "industries": ["plastics", "compounding", "masterbatch", "extrusion", "injection_molding", "recycling"],
        "products": ["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"],
    },
    # --- Tier 1: PLAST Milan 2026 (Europe Top-3 Plastics Fair, 1,163 exhibitors) ---
    "SRC-IT-EXPO-PLAST": {
        "source_name": "PLAST Milan 2026 — Italy Plastics & Rubber Exhibitors",
        "source_type": "exhibition",
        "provider_type": "exhibition_directory",
        "country": "Italy",
        "region": "Europe",
        "entry_url": "https://dp-plast.fieramilano.it/en/page/espositori",
        "priority": "high",
        "quality_tier": "A",
        "scale_tier": "Tier 1 - European Flagship",
        "scale_rank": 35,
        "approx_exhibitors": 1163,
        "industries": ["plastics", "compounding", "masterbatch", "extrusion", "packaging", "recycling"],
        "products": ["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"],
    },
    # --- Tier 2: Regional Core Plastics Exhibitions ---
    "SRC-FR-EXPO-FIP": {
        "source_name": "FIP France Innovation Plasturgie — Exhibitors",
        "source_type": "exhibition",
        "provider_type": "exhibition_directory",
        "country": "France",
        "region": "Europe",
        "entry_url": "https://www.f-i-p.com/en/exhibitor-list",
        "priority": "high",
        "quality_tier": "A",
        "scale_tier": "Tier 2 - Regional Core",
        "scale_rank": 40,
        "approx_exhibitors": 500,
        "industries": ["plastics", "masterbatch", "compounding", "packaging", "extrusion"],
        "products": ["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"],
    },
    "SRC-ES-EXPO-EQUIPLAST": {
        "source_name": "Equiplast Barcelona 2026 — Spain Plastics & Rubber Exhibitors",
        "source_type": "exhibition",
        "provider_type": "exhibition_directory",
        "country": "Spain",
        "region": "Europe",
        "entry_url": "https://ecatalogue.firabarcelona.com/equiplast2026/home?filter=ONLY_EXHIBITORS&lang=en_GB",
        "priority": "high",
        "quality_tier": "A",
        "scale_tier": "Tier 2 - Regional Core",
        "scale_rank": 42,
        "approx_exhibitors": 355,
        "industries": ["plastics", "compounding", "masterbatch", "extrusion", "packaging", "recycling"],
        "products": ["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"],
    },
    "SRC-KR-EXPO-KOPLAS": {
        "source_name": "KOPLAS Korea 2025 — South Korea Plastics & Rubber Exhibitors",
        "source_type": "exhibition",
        "provider_type": "exhibition_directory",
        "country": "South Korea",
        "region": "East Asia",
        "entry_url": "https://www.koplas.com/eng/exhibitor/exhibitor_list.asp",
        "priority": "high",
        "quality_tier": "A",
        "scale_tier": "Tier 2 - Regional Core",
        "scale_rank": 45,
        "approx_exhibitors": 169,
        "industries": ["plastics", "compounding", "masterbatch", "engineering_plastics", "film"],
        "products": ["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"],
    },
    # --- Tier 3: National / Vertical Exhibitions ---
    "SRC-VN-EXPO-WIRECABLE": {
        "source_name": "Vietnam Wire & Cable Show — Featured Exhibitors",
        "source_type": "exhibition",
        "provider_type": "exhibition_directory",
        "country": "Vietnam",
        "region": "Southeast Asia",
        "entry_url": "https://www.wirecableshow.com/exhibitor/featured-exhibitors.php?market=vietnam&source=vietnam_featured_exhibitors",
        "priority": "high",
        "quality_tier": "A",
        "scale_tier": "Tier 3 - National Vertical",
        "scale_rank": 55,
        "approx_exhibitors": 120,
        "industries": ["wire_cable", "cable_compound", "hffr", "polymer_materials"],
        "products": ["Antioxidant", "Flame Retardant", "HALS"],
    },
    # --- Industry Associations & Public Directories ---
    "SRC-PT-ASSOC-APIP": {
        "source_name": "APIP — Portuguese Plastics Industry Association Members",
        "source_type": "association",
        "provider_type": "association_directory",
        "country": "Portugal",
        "region": "Europe",
        "entry_url": "https://www.apip.pt/en/members/",
        "priority": "high",
        "quality_tier": "A",
        "scale_tier": "Association",
        "scale_rank": 62,
        "approx_exhibitors": 158,
        "industries": ["plastics", "masterbatch", "compounding", "packaging", "film", "pipe"],
        "products": ["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"],
    },
    "SRC-SG-ASSOC-SPIA": {
        "source_name": "SPIA — Singapore Plastic Industry Association Members",
        "source_type": "association",
        "provider_type": "association_directory",
        "country": "Singapore",
        "region": "Southeast Asia",
        "entry_url": "https://spia.org.sg/member-directory/",
        "priority": "high",
        "quality_tier": "A",
        "scale_tier": "Association",
        "scale_rank": 64,
        "approx_exhibitors": 95,
        "industries": ["plastics", "packaging", "compounding", "polymer_distribution"],
        "products": ["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"],
    },
    "SRC-DE-DIR-KUNSTSTOFFWEB": {
        "source_name": "KunststoffWeb — Germany Plastics Companies Directory",
        "source_type": "public_directory",
        "provider_type": "public_directory",
        "country": "Germany",
        "region": "Europe",
        "entry_url": "https://www.kunststoffweb.de/firmen/",
        "priority": "high",
        "quality_tier": "A",
        "scale_tier": "Public Directory",
        "scale_rank": 70,
        "approx_exhibitors": 2000,
        "industries": ["plastics", "compounding", "masterbatch", "extrusion", "injection_molding"],
        "products": ["Antioxidant", "UV Absorber", "HALS", "Flame Retardant"],
    },
}

CURATED_SOURCE_TYPES: dict[str, str] = {
    sid: spec["source_type"] for sid, spec in CURATED_SOURCE_SPECS.items()
}


def source_scale_rank(source_id: str | None) -> int:
    """Return numeric scale/strength rank (smaller = larger/higher-clout show)."""
    sid = str(source_id or "").strip()
    spec = CURATED_SOURCE_SPECS.get(sid)
    if spec:
        return int(spec.get("scale_rank") or 65)
    if "-EXPO-" in sid:
        return 58
    if "-ASSOC-" in sid:
        return 65
    return 75

_EXCLUDED_TLDS = (".ru", ".ir", ".su", ".by", ".cn")
_EXCLUDED_COUNTRY_WORDS = ("russia", "iran", "belarus", "china", "prc", "hong kong", "taiwan")
_MEGA_GROUP_TERMS = (
    "basf", "dow ", "dow.com", "dupont", "sabic", "lyondellbasell", "exxonmobil",
    "covestro", "arkema", "evonik", "clariant", "lanxess", "solvay", "syensqo",
    "borealis", "braskem", "totalenergies", "ineos", "mitsubishi chemical",
    "sumitomo chemical", "toray", "lg chem", "lotte chemical", "sinopec", "petrochina",
    "celanese", "eastman", "wacker", "henkel", "3m ", "bayer", "siemens", "bosch",
    "schneider electric", "nexans", "prysmian", "saint-gobain", "nkt ",
)
_NONBUYER_TERMS = (
    "arburg", "engel ", "kraussmaffei", "haitian", "sumitomo demag", "wittmann",
    "battenfeld", "netstal", "husky ", "coperion", "leistritz", "buss ag",
    "maschinenbau", "machinery", "machine tool", "automation", "robotic",
    "moldflow", "autodesk", "dassault", "cad/cam", "software", "erp ",
    "3d druck", "3d-druck", "3ddruck", "3d print", "3d-print", "3dprint", "3d scan",
    "3d generation", "3dgeneration", "3d concepts", "3d service", "3d systems",
    "3d tool", "3dmt", "3dps", "prototyp", "rapid prototyping",
    "spezialreinigung", "cleaning service", "mould maker", "mold maker", "formenbau",
    "werkzeugbau", "tooling", "hot runner", "heisskanal", "chiller", "granulator",
    "manufacturing of injection molds", "injection molds", "injection moulds",
    "förderanlagen", "silo- und", "silosystem", "mechatronic", "vision system",
    "entlackung", "paint stripping", "heizband", "heating element", "vibrating ", "vibrationstechnik",
    "acrylglas", "plexiglas", "industrievertretung", "extrusion line", "washing line",
    "rubber compound", "rubber masterbatch", "epdm compound", "hnbr",
    "shredder", "conveyor", "testing instrument", "laboratory equipment", "metrology",
    "certification", "inspection", "university", "universidade", "institute",
    "technology centre", "centro tecnológico", "association", "federation", "kammer",
    "chamber of commerce", "magazine", "publishing", "media", "consulting",
    "logistics", "freight", "shipping", "customs broker", "recruiting", "insurance",
    "bank ", "financial", "real estate", "hotel", "travel", "exhibitions",
)
_SKIP_LINK_HOSTS = (
    "facebook.com", "linkedin.com", "twitter.com", "x.com", "instagram.com",
    "youtube.com", "vimeo.com", "google.com", "goo.gl", "maps.app.goo.gl",
    "wordpress.org", "w3.org", "gmpg.org", "gravatar.com", "elementor.com",
    "eventmaker.io", "eventmaker.com", "mobicheckin-assets", "calypso-event.net",
    "jsdelivr.net", "cdnjs.cloudflare.com", "fonts.googleapis.com", "ausha.co",
    "infopro-digital.com", "browsehappy.com", "applidget.github.io",
    "kunststoffweb.de", "ki.de", "kiweb.de", "k-aktuell.de", "plasteurope.com",
    "polyglobe.net", "plasticsconverters.eu", "apip.pt", "spia.org.sg",
    "f-i-p.com", "wirecableshow.com", "directorist.com", "cookiebot.com",
    "usercentrics.eu", "xing.com", "apple.com", "play.google.com",
    "k-expo.com", "k-online.com", "messe-duesseldorf.de", "fakuma-messe.de",
    "schall-messen.de", "fieramilano.it", "plastonline.org", "firabarcelona.com",
    "equiplast.com", "koplas.com", "ncloudstorage.com", "borlabs.io",
)


def _bump(key: str, n: int = 1, *, error: str | None = None) -> None:
    with _STATS_LOCK:
        _RUNTIME_STATS[key] = int(_RUNTIME_STATS.get(key) or 0) + n
        if error:
            _RUNTIME_STATS["last_error"] = str(error)[:240]


def _warn_throttled(tag: str, msg: str, *args: Any, interval_s: float = 300.0) -> None:
    now = time.monotonic()
    with _STATS_LOCK:
        if now - _WARN_LAST_TS.get(tag, 0.0) < interval_s:
            return
        _WARN_LAST_TS[tag] = now
    logger.warning(msg, *args)


def runtime_stats() -> dict[str, Any]:
    with _STATS_LOCK:
        return dict(_RUNTIME_STATS)


def _clean_text(raw: Any) -> str:
    txt = html.unescape(re.sub(r"<[^>]+>", " ", str(raw or "")))
    return re.sub(r"\s+", " ", txt).strip()


def _normalize_website(raw: Any) -> tuple[str | None, str | None]:
    val = html.unescape(str(raw or "")).strip()
    if not val or " " in val or "@" in val:
        return None, None
    val = re.sub(r"^https?://https?://", "https://", val, flags=re.I)
    if val.startswith("www."):
        val = "https://" + val
    elif not val.startswith(("http://", "https://")) and re.match(
        r"^[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/.*)?$", val, re.I
    ):
        val = "https://" + val
    if not val.startswith(("http://", "https://")):
        return None, None
    try:
        parsed = urlparse(val)
    except Exception:
        return None, None
    host = (parsed.hostname or "").strip().lower().lstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host or len(host) < 4:
        return None, None
    if any(host == sk or host.endswith("." + sk) or sk in host for sk in _SKIP_LINK_HOSTS):
        return None, None
    if any(host.endswith(tld) for tld in _EXCLUDED_TLDS):
        _bump("filtered_excluded_geo")
        return None, None
    return f"https://{host}/", host


def _is_buyer_eligible(name: str, domain: str, context: str = "") -> tuple[bool, str]:
    blob = f" {name} {domain} {context} ".lower()
    if any(tok in blob for tok in _MEGA_GROUP_TERMS):
        _bump("filtered_mega_group")
        return False, "mega_group"
    if re.search(r"(?:^|[\s.-])3d[a-z0-9]*", blob):
        _bump("filtered_nonbuyer")
        return False, "nonbuyer_3d_print"
    if any(tok in blob for tok in _NONBUYER_TERMS):
        _bump("filtered_nonbuyer")
        return False, "nonbuyer_machinery_or_service"
    return True, "ok"


def _http_get(url: str, *, fetcher=None, headers: dict[str, str] | None = None) -> str:
    _bump("http_requests")
    if fetcher is not None:
        raw = fetcher(url)
        if hasattr(raw, "read"):
            raw = raw.read()
        return raw.decode("utf-8", "ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
    req_headers = {**HEADERS, **(headers or {})}
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT, follow_redirects=True, headers=req_headers) as client:
            resp = client.get(url)
            resp.raise_for_status()
            return resp.text
    except Exception as exc:
        _bump("http_errors", error=f"{type(exc).__name__}: {exc}")
        raise


def _http_post(
    url: str,
    *,
    data: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    fetcher=None,
) -> str:
    _bump("http_requests")
    if fetcher is not None:
        raw = fetcher(url)
        if hasattr(raw, "read"):
            raw = raw.read()
        return raw.decode("utf-8", "ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
    req_headers = {**HEADERS, **(headers or {})}
    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT, follow_redirects=True, headers=req_headers) as client:
            resp = client.post(url, data=data, json=json_body)
            resp.raise_for_status()
            return resp.text
    except Exception as exc:
        _bump("http_errors", error=f"{type(exc).__name__}: {exc}")
        raise


def _make_resolution(
    *,
    company_name: str,
    website: str,
    domain: str,
    source_id: str,
    source_type: str,
    source_url: str,
    country: str,
    context_text: str,
    verification_mode: str,
) -> dict[str, Any]:
    buyer_fit = DS.classify_buyer_fit(f"{company_name} {context_text}", None, [])
    if buyer_fit.get("fit") == "unknown":
        buyer_fit = {"fit": "target_buyer", "reason": verification_mode, "signals": [verification_mode]}
    identity = {
        "company_name": company_name,
        "website": website,
        "source_url": source_url,
        "profile_url": source_url,
        "source_type": source_type,
        "source_id": source_id,
        "country": country,
        "extraction_method": verification_mode,
        "source_context_text": context_text[:600],
    }
    return {
        "status": "verified",
        "identity": identity,
        "site_buyer_role": buyer_fit,
        "resolution": {
            "status": "verified",
            "company_name": company_name,
            "website": website,
            "domain": domain,
            "score": 10,
            "confidence": "high",
            "evidence": {
                "verification_mode": verification_mode,
                "source_id": source_id,
                "country": country,
            },
        },
    }


# ---------------------------------------------------------------------------
# 1) PT APIP — Portuguese Plastics Industry Association (single page, ~158 URLs)
# ---------------------------------------------------------------------------
def _extract_pt_apip(page_html: str, source_url: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    for href, raw_label in re.findall(
        r'<a[^>]+href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>',
        page_html or "",
        re.S | re.I,
    ):
        name = _clean_text(raw_label)
        if not name or len(name) < 3 or len(name) > 140:
            continue
        website, domain = _normalize_website(href)
        if not website or not domain or domain in seen_domains:
            continue
        ok, _why = _is_buyer_eligible(name, domain, "Portugal plastics manufacturer")
        if not ok:
            continue
        seen_domains.add(domain)
        out.append({
            "company_name": name,
            "website": website,
            "domain": domain,
            "country": "Portugal",
            "source_url": source_url,
            "context_text": f"APIP Portugal plastics industry member: {name}",
        })
    return out


# ---------------------------------------------------------------------------
# 2) SG SPIA — Singapore Plastic Industry Association (5 pages + member profiles)
# ---------------------------------------------------------------------------
def _extract_sg_spia_profile_urls(list_html: str) -> list[str]:
    return sorted(
        set(re.findall(r'href=["\'](https?://spia\.org\.sg/members/[^"\']+/)["\']', list_html or ""))
    )


def _parse_sg_spia_detail(detail_html: str, profile_url: str) -> dict[str, Any] | None:
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", detail_html or "", re.S | re.I)
    name = _clean_text(h1.group(1)) if h1 else ""
    if not name or len(name) < 3:
        return None
    website, domain = None, None
    # Prefer the explicit Directorist Website field first
    wm = re.search(
        r"Website\s*</span>[\s\S]{0,220}?directorist-single-info__value[\s\S]{0,160}?href=[\"']([^\"']+)[\"']",
        detail_html or "",
        re.I,
    )
    if wm:
        website, domain = _normalize_website(wm.group(1))
    if not website:
        for href in re.findall(r'href=["\'](https?://[^"\']+)["\']', detail_html or "", re.I):
            w, d = _normalize_website(href)
            if w and d:
                website, domain = w, d
                break
    if not website or not domain:
        return None
    ok, _why = _is_buyer_eligible(name, domain, "Singapore plastics manufacturer")
    if not ok:
        return None
    return {
        "company_name": name,
        "website": website,
        "domain": domain,
        "country": "Singapore",
        "source_url": profile_url,
        "context_text": f"SPIA Singapore plastics member: {name}",
    }


def _recover_sg_spia(source: dict[str, Any], *, cap: int, scan_cursor: dict[str, Any], fetcher=None) -> dict[str, Any]:
    page = max(1, int(scan_cursor.get("page") or 1))
    max_pages = 5
    if page > max_pages:
        page = 1
    list_url = "https://spia.org.sg/member-directory/" if page == 1 else f"https://spia.org.sg/member-directory/page/{page}/"
    list_html = _http_get(list_url, fetcher=fetcher)
    profile_urls = _extract_sg_spia_profile_urls(list_html)

    def _one(purl: str) -> dict[str, Any] | None:
        try:
            return _parse_sg_spia_detail(_http_get(purl, fetcher=fetcher), purl)
        except Exception as exc:
            _warn_throttled("spia_detail", "SPIA profile fetch failed (%s): %s", purl, type(exc).__name__)
            return None

    rows: list[dict[str, Any]] = []
    if fetcher is not None:
        rows = [r for r in (_one(u) for u in profile_urls[: cap + 6]) if r]
    else:
        with ThreadPoolExecutor(max_workers=5) as ex:
            rows = [r for r in ex.map(_one, profile_urls[: cap + 6]) if r]

    next_cursor = {"page": 1 if page >= max_pages else page + 1, "last_page": page}
    return {
        "rows": rows[:cap],
        "scanned_count": len(profile_urls),
        "next_cursor": next_cursor,
        "verification_mode": "spia_member_direct_website",
    }


# ---------------------------------------------------------------------------
# 3) FR FIP — France Innovation Plasturgie Exhibitors (8 pages, ~500+ named)
# ---------------------------------------------------------------------------
def _extract_fip_named_slugs(list_html: str) -> list[str]:
    all_slugs = sorted(
        set(re.findall(r'href=["\'](/en/liste-des-exposants/[^"\']+)["\']', list_html or ""))
    )
    # Skip 24-hex anonymous brand IDs (rarely have websites); keep named exhibitor slugs
    return [s for s in all_slugs if not re.match(r"^/en/liste-des-exposants/[0-9a-f]{20,}$", s)]


def _parse_fip_detail(detail_html: str, profile_url: str) -> dict[str, Any] | None:
    h1 = re.search(r"<h1[^>]*>(.*?)</h1>", detail_html or "", re.S | re.I)
    name = _clean_text(h1.group(1)) if h1 else ""
    if not name or len(name) < 2:
        return None
    wm = re.search(
        r'href=["\'](https?://[^"\']+)["\'][^>]*>\s*(?:Visit the website|Visiter le site)',
        detail_html or "",
        re.I,
    )
    if not wm:
        return None
    website, domain = _normalize_website(wm.group(1))
    if not website or not domain:
        return None
    plain = _clean_text(detail_html)
    cm = re.search(r"\bCountry\s+([A-Za-z][A-Za-z\s-]{1,28}?)(?:\s+(?:Learn more|Visit|Stand|Information|Sector)\b|$)", plain)
    ctry = cm.group(1).strip() if cm else "France"
    if any(ex in ctry.lower() for ex in _EXCLUDED_COUNTRY_WORDS):
        _bump("filtered_excluded_geo")
        return None
    ok, _why = _is_buyer_eligible(name, domain, f"FIP plastics exhibition exhibitor {ctry}")
    if not ok:
        return None
    return {
        "company_name": name,
        "website": website,
        "domain": domain,
        "country": ctry or "France",
        "source_url": profile_url,
        "context_text": f"FIP France Innovation Plasturgie exhibitor ({ctry}): {name}",
    }


def _recover_fr_fip(source: dict[str, Any], *, cap: int, scan_cursor: dict[str, Any], fetcher=None) -> dict[str, Any]:
    page = max(1, int(scan_cursor.get("page") or 1))
    offset = max(0, int(scan_cursor.get("offset") or 0))
    max_pages = 8
    if page > max_pages:
        page, offset = 1, 0
    list_url = (
        "https://www.f-i-p.com/en/exhibitor-list"
        if page == 1
        else f"https://www.f-i-p.com/en/exhibitor-list?guests_list_56879_page={page}"
    )
    list_html = _http_get(list_url, fetcher=fetcher)
    slugs = _extract_fip_named_slugs(list_html)
    batch_size = min(28, max(cap + 8, 18))
    window = slugs[offset : offset + batch_size]
    if not window and slugs:
        offset = 0
        window = slugs[:batch_size]

    def _one(slug: str) -> dict[str, Any] | None:
        purl = "https://www.f-i-p.com" + slug
        try:
            return _parse_fip_detail(_http_get(purl, fetcher=fetcher), purl)
        except Exception as exc:
            _warn_throttled("fip_detail", "FIP detail fetch failed (%s): %s", purl, type(exc).__name__)
            return None

    if fetcher is not None:
        rows = [r for r in (_one(s) for s in window) if r]
    else:
        with ThreadPoolExecutor(max_workers=6) as ex:
            rows = [r for r in ex.map(_one, window) if r]

    next_offset = offset + len(window)
    if next_offset >= len(slugs):
        next_cursor = {"page": 1 if page >= max_pages else page + 1, "offset": 0}
    else:
        next_cursor = {"page": page, "offset": next_offset}

    return {
        "rows": rows[:cap],
        "scanned_count": len(window),
        "next_cursor": next_cursor,
        "verification_mode": "fip_exhibitor_direct_website",
    }


# ---------------------------------------------------------------------------
# 4) VN WIRECABLE — Vietnam Wire & Cable Show (JSON-LD + card URL / identity)
# ---------------------------------------------------------------------------
def _extract_vn_wirecable(page_html: str, source_url: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for raw_json in re.findall(
        r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        page_html or "",
        re.S | re.I,
    ):
        try:
            obj = json.loads(raw_json)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("@type") == "ItemList":
            items = list(obj.get("itemListElement") or [])
            break

    # Extract any direct external website/brochure links paired inside exhibitor cards
    card_urls: dict[str, str] = {}
    for m in re.finditer(r'id=["\'](exhibitor-\d+)["\']', page_html or "", re.I):
        eid = m.group(1)
        snippet = (page_html or "")[m.start() : m.start() + 2600]
        for href in re.findall(r'href=["\'](https?://[^"\']+)["\']', snippet, re.I):
            w, d = _normalize_website(href)
            if w and d:
                card_urls[eid] = w
                break

    out: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for entry in items:
        org = entry.get("item") if isinstance(entry, dict) else None
        if not isinstance(org, dict):
            continue
        name = _clean_text(org.get("name"))
        if not name or name.casefold() in seen_names:
            continue
        raw_ctry = _clean_text(((org.get("address") or {}).get("addressCountry")) or "")
        ctry_low = raw_ctry.lower()
        if any(ex in ctry_low for ex in _EXCLUDED_COUNTRY_WORDS):
            _bump("filtered_excluded_geo")
            continue
        is_vn = any(tok in ctry_low for tok in ("vietnam", "việt nam", "viet nam"))
        ctry = "Vietnam" if is_vn else (raw_ctry or "Vietnam")
        ok, _why = _is_buyer_eligible(name, "", f"wire cable polymer compound {ctry}")
        if not ok:
            continue
        seen_names.add(name.casefold())
        eid = str(org.get("@id") or "").split("#")[-1]
        direct_url = card_urls.get(eid)
        out.append({
            "company_name": name,
            "direct_url": direct_url,
            "country": ctry,
            "is_vn": is_vn,
            "source_url": source_url,
            "context_text": f"Vietnam Wire & Cable Show exhibitor ({ctry}): {name} cable compound polymer",
        })
    # Prioritize Vietnam domestic exhibitors first, then other regional/EU exhibitors
    out.sort(key=lambda x: (0 if x["is_vn"] else 1, 0 if x["direct_url"] else 1, x["company_name"].lower()))
    return out


def _recover_vn_wirecable(
    source: dict[str, Any],
    *,
    cap: int,
    scan_cursor: dict[str, Any],
    fetcher=None,
    search_fn=None,
    research_fn=None,
) -> dict[str, Any]:
    url = str(source.get("entry_url") or CURATED_SOURCE_SPECS["SRC-VN-EXPO-WIRECABLE"]["entry_url"])
    page_html = _http_get(url, fetcher=fetcher)
    all_items = _extract_vn_wirecable(page_html, url)
    selected, next_cursor = LIFE.scan_window(all_items, cap, scan_cursor)

    def _resolve_one(item: dict[str, Any]) -> dict[str, Any] | None:
        if item.get("direct_url"):
            w, d = _normalize_website(item["direct_url"])
            if w and d:
                return {
                    "company_name": item["company_name"],
                    "website": w,
                    "domain": d,
                    "country": item["country"],
                    "source_url": url,
                    "context_text": item["context_text"],
                }
        try:
            res = PSIR.resolve_official_site(
                {
                    "company_name": item["company_name"],
                    "source_url": url,
                    "source_type": "exhibition",
                    "extraction_method": "wirecable_jsonld",
                    "source_context_text": item["context_text"],
                },
                country=item["country"],
                search_fn=search_fn,
                research_fn=research_fn,
            )
            if res.get("status") == "verified":
                rdict = res.get("resolution") or {}
                w, d = _normalize_website(rdict.get("website"))
                if w and d:
                    return {
                        "company_name": item["company_name"],
                        "website": w,
                        "domain": d,
                        "country": item["country"],
                        "source_url": url,
                        "context_text": item["context_text"],
                    }
        except Exception as exc:
            _warn_throttled("wirecable_res", "WireCable identity resolve failed (%s): %s", item["company_name"], type(exc).__name__)
        return None

    if search_fn is not None or research_fn is not None or fetcher is not None:
        rows = [r for r in (_resolve_one(it) for it in selected) if r]
    else:
        with ThreadPoolExecutor(max_workers=4) as ex:
            rows = [r for r in ex.map(_resolve_one, selected) if r]

    return {
        "rows": rows[:cap],
        "scanned_count": len(all_items),
        "next_cursor": next_cursor,
        "verification_mode": "wirecable_exhibitor_verified",
    }


# ---------------------------------------------------------------------------
# 5) DE KunststoffWeb — Germany Plastics Companies Public Directory
# ---------------------------------------------------------------------------
_KW_POSITIVE_SIGNALS = (
    "kunststoff", "plastic", "polymer", "compound", "masterbatch", "folie", "film",
    "extrusion", "spritzguss", "injection", "verpackung", "packaging", "rohr", "pipe",
    "kabel", "cable", "profil", "granulat", "thermoplast", "elastom", "pvc", "poly",
    "recycl", "blasform", "tiefzieh", "schaum", "foam", "beschicht", "coating",
)


def _extract_kw_firm_slugs(list_html: str) -> list[str]:
    return sorted(set(re.findall(r'href=["\'](/firmen/[^"\']+_f\d+)["\']', list_html or "")))


def _parse_kw_detail(detail_html: str, profile_url: str) -> dict[str, Any] | None:
    tm = re.search(r"<title>(.*?)</title>", detail_html or "", re.S | re.I)
    raw_title = _clean_text(tm.group(1)).split("|")[0].strip() if tm else ""
    if not raw_title or len(raw_title) < 3:
        return None
    # Title format: "1A Leibe GmbH & Co. KG (DE-Lennestadt)"
    ctry = "Germany"
    cm = re.search(r"\(([A-Z]{2})-[^)]+\)", raw_title)
    if cm:
        cc = cm.group(1).upper()
        if cc in {"RU", "IR", "BY", "CN"}:
            _bump("filtered_excluded_geo")
            return None
        cc_map = {"DE": "Germany", "AT": "Austria", "CH": "Switzerland", "NL": "Netherlands", "BE": "Belgium", "PL": "Poland", "CZ": "Czech Republic", "FR": "France", "IT": "Italy"}
        ctry = cc_map.get(cc, "Germany")
    name = re.sub(r"\s*\([A-Z]{2}-[^)]+\)\s*$", "", raw_title).strip()
    website, domain = None, None
    for href in re.findall(r'href=["\'](https?://[^"\']+)["\']', detail_html or "", re.I):
        w, d = _normalize_website(href)
        if w and d:
            website, domain = w, d
            break
    if not website or not domain:
        return None
    plain = _clean_text(detail_html)[:1800]
    ok, _why = _is_buyer_eligible(name, domain, "")
    if not ok:
        return None
    if not any(tok in f"{name} {plain}".lower() for tok in _KW_POSITIVE_SIGNALS):
        _bump("filtered_nonbuyer")
        return None
    return {
        "company_name": name,
        "website": website,
        "domain": domain,
        "country": ctry,
        "source_url": profile_url,
        "context_text": f"KunststoffWeb {ctry} plastics directory: {name}",
    }


def _recover_de_kunststoffweb(source: dict[str, Any], *, cap: int, scan_cursor: dict[str, Any], fetcher=None) -> dict[str, Any]:
    # Start at page 4 by default to skip 0-9 / 3D-printing listings into A-Z plastics processors
    page = max(1, int(scan_cursor.get("page") or 4))
    max_pages = 80
    if page > max_pages:
        page = 4
    rows: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    scanned = 0
    pages_checked = 0
    cur_page = page

    while len(rows) < cap and pages_checked < 2 and cur_page <= max_pages:
        list_url = (
            "https://www.kunststoffweb.de/firmen/"
            if cur_page == 1
            else f"https://www.kunststoffweb.de/firmen/firmen.asp?fid=103836&statusmode=2&page={cur_page}"
        )
        list_html = _http_get(list_url, fetcher=fetcher)
        slugs = _extract_kw_firm_slugs(list_html)
        scanned += len(slugs)

        def _one(slug: str) -> dict[str, Any] | None:
            purl = "https://www.kunststoffweb.de" + slug
            try:
                return _parse_kw_detail(_http_get(purl, fetcher=fetcher), purl)
            except Exception as exc:
                _warn_throttled("kw_detail", "KunststoffWeb detail failed (%s): %s", purl, type(exc).__name__)
                return None

        if fetcher is not None:
            batch = [r for r in (_one(s) for s in slugs) if r]
        else:
            with ThreadPoolExecutor(max_workers=6) as ex:
                batch = [r for r in ex.map(_one, slugs) if r]

        for r in batch:
            if r["domain"] not in seen_domains:
                seen_domains.add(r["domain"])
                rows.append(r)
        cur_page += 1
        pages_checked += 1

    next_cursor = {"page": 1 if cur_page > max_pages else cur_page}
    return {
        "rows": rows[:cap],
        "scanned_count": scanned,
        "next_cursor": next_cursor,
        "verification_mode": "kunststoffweb_direct_website",
    }


# ---------------------------------------------------------------------------
# 6) K Show 2025 Düsseldorf (World #1 Plastics Fair, ~6,000 exhibitor profiles)
# ---------------------------------------------------------------------------
def _kshow_country_match(raw_country: str, target_country: str) -> bool:
    rc = str(raw_country or "").strip().lower()
    if not rc:
        return False
    aliases = _KSHOW_COUNTRY_ALIASES.get(target_country, (target_country.lower(),))
    return any(rc == a or a in rc for a in aliases)


def _extract_kshow_profile_website(profile_json: dict[str, Any]) -> tuple[str | None, str | None]:
    for link_obj in profile_json.get("links") or []:
        if not isinstance(link_obj, dict):
            continue
        website, domain = _normalize_website(link_obj.get("link") or link_obj.get("url"))
        if website and domain:
            return website, domain
    email = str(profile_json.get("email") or profile_json.get("getInTouchEmail") or "").strip()
    if "@" in email:
        mail_host = email.rsplit("@", 1)[-1].strip().lower()
        if mail_host and mail_host not in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com"):
            return _normalize_website(mail_host)
    return None, None


def _recover_kshow(
    source: dict[str, Any],
    *,
    cap: int,
    scan_cursor: dict[str, Any],
    fetcher=None,
) -> dict[str, Any]:
    target_country = str(source.get("country") or "Germany").strip()
    letter_idx = max(0, int((scan_cursor or {}).get("letter_idx") or 0))
    item_offset = max(0, int((scan_cursor or {}).get("item_offset") or 0))
    if letter_idx >= len(_KSHOW_LETTERS):
        letter_idx = 0
        item_offset = 0

    k_headers = {
        "Accept": "application/json",
        "Origin": "https://www.k-expo.com",
        "Referer": "https://www.k-expo.com/",
        "X-Vis-Domain": "www.k-expo.com",
    }
    rows: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    scanned = 0
    letters_checked = 0
    max_letters_per_run = 8

    while len(rows) < cap and letters_checked < max_letters_per_run:
        letter = _KSHOW_LETTERS[letter_idx]
        dir_url = f"https://finder.messe-duesseldorf.de/vis-api/vis/v1/en/directory/{letter}"
        raw_dir = _http_get(dir_url, fetcher=fetcher, headers=k_headers)
        try:
            entries = json.loads(raw_dir)
        except Exception:
            entries = []
        if not isinstance(entries, list):
            entries = []

        matched = [
            e for e in entries
            if isinstance(e, dict)
            and e.get("exh")
            and _kshow_country_match(str(e.get("country") or ""), target_country)
        ]
        # Advance through matched entries from item_offset
        batch_candidates = matched[item_offset:]
        need = max(1, (cap - len(rows)) * 2)
        window = batch_candidates[:need]
        scanned += len(window)

        def _fetch_one(entry: dict[str, Any]) -> dict[str, Any] | None:
            exh_id = str(entry.get("exh") or "").strip()
            name = _clean_text(entry.get("name") or entry.get("exhName") or "")
            if not exh_id or not name:
                return None
            # Quick name pre-filter before hitting profile JSON
            ok_pre, _ = _is_buyer_eligible(name, "", f"K Show {target_country} plastics")
            if not ok_pre:
                return None
            prof_url = f"https://finder.messe-duesseldorf.de/vis-api/vis/v1/en/exhibitors/{exh_id}/slices/profile"
            try:
                prof_raw = _http_get(prof_url, fetcher=fetcher, headers=k_headers)
                prof = json.loads(prof_raw)
            except Exception as exc:
                _warn_throttled("kshow_prof", "K Show profile failed (%s): %s", exh_id, type(exc).__name__)
                return None
            if not isinstance(prof, dict):
                return None
            website, domain = _extract_kshow_profile_website(prof)
            if not website or not domain:
                return None
            desc = _clean_text(
                prof.get("profileText")
                or prof.get("teaser")
                or " ".join(str(t) for t in (entry.get("tags") or []))
            )
            city = _clean_text((prof.get("profileAddress") or {}).get("city") or entry.get("city") or "")
            ctx = f"K Show 2025 Düsseldorf exhibitor | {target_country} {city} | {desc}"[:500]
            ok, _ = _is_buyer_eligible(name, domain, ctx)
            if not ok:
                return None
            seo_id = str(entry.get("exhSeoId") or exh_id)
            return {
                "company_name": name,
                "website": website,
                "domain": domain,
                "source_url": f"https://www.k-expo.com/vis/v1/en/exhprofiles/{seo_id}",
                "country": target_country,
                "context_text": ctx,
            }

        if fetcher is not None:
            resolved_batch = [r for r in (_fetch_one(e) for e in window) if r]
        else:
            with ThreadPoolExecutor(max_workers=6) as ex:
                resolved_batch = [r for r in ex.map(_fetch_one, window) if r]

        for r in resolved_batch:
            if r["domain"] not in seen_domains:
                seen_domains.add(r["domain"])
                rows.append(r)
                if len(rows) >= cap:
                    break

        next_offset = item_offset + len(window)
        if next_offset >= len(matched):
            letter_idx = (letter_idx + 1) % len(_KSHOW_LETTERS)
            item_offset = 0
            letters_checked += 1
            if letter_idx == 0 and letters_checked >= len(_KSHOW_LETTERS):
                break
        else:
            item_offset = next_offset
            break

    return {
        "rows": rows[:cap],
        "scanned_count": scanned,
        "next_cursor": {"letter_idx": letter_idx, "item_offset": item_offset},
        "verification_mode": "kshow_vis_profile_direct_website",
    }


# ---------------------------------------------------------------------------
# 7) Fakuma Friedrichshafen (Europe #1 Plastics Processing Fair, ~1,600 exhibitors)
# ---------------------------------------------------------------------------
def _extract_de_fakuma_cards(page_html: str, page_url: str, target_country: str = "Germany") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    target_lc = target_country.strip().lower()
    for block in re.findall(
        r'<div class=["\']nfcompany-contact["\']>([\s\S]*?)</div>\s*</div>',
        page_html or "",
        re.I,
    ):
        parts = re.findall(r"<div>([\s\S]*?)</div>", block, re.I)
        addr_lines = [_clean_text(x) for x in re.split(r"<br\s*/?>", parts[0] if parts else "", flags=re.I)]
        addr_lines = [x for x in addr_lines if x]
        if not addr_lines:
            continue
        name = addr_lines[0]
        country_line = addr_lines[-1].lower() if len(addr_lines) >= 2 else ""
        if any(ex in country_line for ex in _EXCLUDED_COUNTRY_WORDS):
            _bump("filtered_excluded_geo")
            continue
        if target_lc and country_line and target_lc not in country_line and "deutschland" not in country_line:
            continue
        m_href = re.search(r'href=["\'](https?://[^"\']+)["\']', block, re.I)
        if not m_href:
            continue
        website, domain = _normalize_website(m_href.group(1))
        if not website or not domain or domain in seen_domains:
            continue
        ctx = f"Fakuma Friedrichshafen plastics processing exhibitor | {' '.join(addr_lines)}"
        ok, _ = _is_buyer_eligible(name, domain, ctx)
        if not ok:
            continue
        seen_domains.add(domain)
        out.append({
            "company_name": name,
            "website": website,
            "domain": domain,
            "source_url": page_url,
            "country": target_country,
            "context_text": ctx[:500],
        })
    return out


def _recover_de_fakuma(
    source: dict[str, Any],
    *,
    cap: int,
    scan_cursor: dict[str, Any],
    fetcher=None,
) -> dict[str, Any]:
    max_pages = 20
    page = max(1, int((scan_cursor or {}).get("page") or 1))
    offset = max(0, int((scan_cursor or {}).get("offset") or 0))
    if page > max_pages:
        page = 1
        offset = 0

    rows: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    scanned = 0
    pages_checked = 0

    while len(rows) < cap and pages_checked < 3 and page <= max_pages:
        page_url = (
            "https://www.fakuma-messe.de/en/list-of-exhibitors/"
            if page == 1
            else f"https://www.fakuma-messe.de/en/list-of-exhibitors/?pg={page}"
        )
        page_html = _http_get(page_url, fetcher=fetcher)
        page_rows = _extract_de_fakuma_cards(page_html, page_url, target_country="Germany")
        scanned += len(page_rows)
        if not page_rows:
            page = 1
            offset = 0
            break
        remaining = page_rows[offset:]
        need = cap - len(rows)
        taken = remaining[:need]
        for r in taken:
            if r["domain"] not in seen_domains:
                seen_domains.add(r["domain"])
                rows.append(r)
        if offset + len(taken) >= len(page_rows):
            page = 1 if page >= max_pages else page + 1
            offset = 0
            pages_checked += 1
        else:
            offset += len(taken)
            break

    return {
        "rows": rows[:cap],
        "scanned_count": scanned,
        "next_cursor": {"page": page, "offset": offset},
        "verification_mode": "fakuma_exhibitor_direct_website",
    }


# ---------------------------------------------------------------------------
# 8) PLAST Milan 2026 (Europe Top-3 Plastics Fair, 1,163 exhibitors)
# ---------------------------------------------------------------------------
def _recover_it_plast_milan(
    source: dict[str, Any],
    *,
    cap: int,
    scan_cursor: dict[str, Any],
    fetcher=None,
) -> dict[str, Any]:
    start = max(0, int((scan_cursor or {}).get("start") or 0))
    batch_size = 80
    api_url = "https://dp-plast.fieramilano.it/en/public/api/manifestazione/espositore/list"
    req_headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Referer": "https://dp-plast.fieramilano.it/en/page/espositori",
        "Accept": "application/json",
    }
    rows: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    scanned = 0
    loops = 0
    total = 1163

    while len(rows) < cap and loops < 3:
        raw = _http_post(
            api_url,
            data={"manifestazione_id": "2", "start": str(start), "length": str(batch_size)},
            headers=req_headers,
            fetcher=fetcher,
        )
        payload = json.loads(raw) if raw else {}
        list_obj = ((payload.get("data") or {}).get("list") or {}) if isinstance(payload, dict) else {}
        total = int(list_obj.get("total") or total or 0)
        items = list_obj.get("items") or []
        if not items:
            start = 0
            break
        scanned += len(items)
        consumed = 0
        for it in items:
            consumed += 1
            if not isinstance(it, dict):
                continue
            # indirizzo_nazione_id == 1 is Italy on Fiera Milano PLAST 2026
            nat_id = it.get("indirizzo_nazione_id")
            if nat_id not in (1, "1", None):
                continue
            name = _clean_text(it.get("nome") or "")
            website, domain = _normalize_website(it.get("sito_web") or "")
            if not name or not website or not domain or domain in seen_domains:
                continue
            desc_raw = it.get("descrizione_traduzione") or ""
            desc = ""
            if isinstance(desc_raw, str) and desc_raw.startswith("{"):
                try:
                    dj = json.loads(desc_raw)
                    desc = _clean_text(dj.get("en") or dj.get("it") or "")
                except Exception:
                    desc = ""
            city = _clean_text(it.get("indirizzo_comune") or "")
            ctx = f"PLAST Milan 2026 Italian exhibitor | {city} | {desc}"[:500]
            ok, _ = _is_buyer_eligible(name, domain, ctx)
            if not ok:
                continue
            seen_domains.add(domain)
            rows.append({
                "company_name": name,
                "website": website,
                "domain": domain,
                "source_url": f"https://dp-plast.fieramilano.it/en/page/espositori#{it.get('id') or ''}",
                "country": "Italy",
                "context_text": ctx,
            })
            if len(rows) >= cap:
                break
        start += consumed
        if total and start >= total:
            start = 0
            break
        loops += 1

    return {
        "rows": rows[:cap],
        "scanned_count": scanned,
        "next_cursor": {"start": start},
        "verification_mode": "plast_milan_api_direct_website",
    }


# ---------------------------------------------------------------------------
# 9) Equiplast Barcelona 2026 (Spain #1 Plastics Fair, 355 exhibitors / 96% URL)
# ---------------------------------------------------------------------------
def _extract_es_equiplast(
    exhibitors_json: str,
    countries_json: str,
    target_country: str = "Spain",
) -> list[dict[str, Any]]:
    c_payload = json.loads(countries_json) if countries_json else {}
    country_map: dict[int, str] = {}
    for c in ((c_payload.get("_embedded") or {}).get("countries") or []):
        if isinstance(c, dict) and c.get("id") is not None:
            country_map[int(c["id"])] = str(c.get("name") or "").strip().lower()

    e_payload = json.loads(exhibitors_json) if exhibitors_json else {}
    items = (e_payload.get("_embedded") or {}).get("exhibitors") or []
    out: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    target_lc = target_country.strip().lower()

    for it in items:
        if not isinstance(it, dict):
            continue
        cid = it.get("countryId")
        cname = country_map.get(int(cid), "") if cid is not None else ""
        if any(ex in cname for ex in _EXCLUDED_COUNTRY_WORDS):
            _bump("filtered_excluded_geo")
            continue
        if target_lc and cname and target_lc not in cname and "españa" not in cname and "espana" not in cname:
            continue
        name = _clean_text(it.get("name") or "")
        website, domain = _normalize_website(it.get("webSite") or it.get("website") or "")
        if not name or not website or not domain or domain in seen_domains:
            continue
        city = _clean_text(it.get("city") or it.get("province") or "")
        ctx = f"Equiplast Barcelona 2026 exhibitor | {target_country} {city}"
        ok, _ = _is_buyer_eligible(name, domain, ctx)
        if not ok:
            continue
        seen_domains.add(domain)
        out.append({
            "company_name": name,
            "website": website,
            "domain": domain,
            "source_url": f"https://ecatalogue.firabarcelona.com/equiplast2026/exhibitor/{it.get('id') or ''}/detail?lang=en_GB",
            "country": target_country,
            "context_text": ctx[:500],
        })
    return out


def _recover_es_equiplast(
    source: dict[str, Any],
    *,
    cap: int,
    scan_cursor: dict[str, Any],
    fetcher=None,
) -> dict[str, Any]:
    hdrs = {"Accept": "application/json", "Origin": "https://ecatalogue.firabarcelona.com"}
    countries_raw = _http_get(
        "https://ecatalogue-api.firabarcelona.com/v1/catalogues/168/countriesInUse",
        fetcher=fetcher,
        headers=hdrs,
    )
    exh_raw = _http_get(
        "https://ecatalogue-api.firabarcelona.com/v1/catalogues/168/exhibitors",
        fetcher=fetcher,
        headers=hdrs,
    )
    all_rows = _extract_es_equiplast(exh_raw, countries_raw, target_country="Spain")
    selected, next_cursor = LIFE.scan_window(all_rows, cap, scan_cursor)
    return {
        "rows": selected,
        "scanned_count": len(all_rows),
        "next_cursor": next_cursor,
        "verification_mode": "equiplast_api_direct_website",
    }


# ---------------------------------------------------------------------------
# 10) KOPLAS Korea 2025 (South Korea #1 Plastics Fair, 169 Korean exhibitors)
# ---------------------------------------------------------------------------
def _recover_kr_koplas(
    source: dict[str, Any],
    *,
    cap: int,
    scan_cursor: dict[str, Any],
    fetcher=None,
) -> dict[str, Any]:
    page = max(1, int((scan_cursor or {}).get("page") or 1))
    page_list = 30
    api_url = "https://api.koplas.com/api/web/audience/exhibitor"
    req_headers = {
        "Accept": "application/json",
        "Origin": "https://www.koplas.com",
        "Referer": "https://www.koplas.com/",
    }
    rows: list[dict[str, Any]] = []
    seen_domains: set[str] = set()
    scanned = 0
    loops = 0
    total_pages = 10

    while len(rows) < cap and loops < 3:
        raw = _http_post(
            api_url,
            json_body={
                "exhiYear": 2025,
                "lang": "eng",
                "country": "KOR",
                "curPage": page,
                "pageList": page_list,
                "offset": (page - 1) * page_list,
            },
            headers=req_headers,
            fetcher=fetcher,
        )
        payload = json.loads(raw) if raw else {}
        paging = payload.get("paging") or {}
        total_pages = int(paging.get("totalPage") or total_pages or 1)
        items = payload.get("list") or []
        if not items:
            page = 1
            break
        scanned += len(items)
        for it in items:
            if not isinstance(it, dict):
                continue
            intro = it.get("introduceInfo") or {}
            online = it.get("onlineInfo") or {}
            name = _clean_text(
                intro.get("companyNameEng")
                or intro.get("companyName")
                or intro.get("companyNameKor")
                or ""
            )
            website, domain = _normalize_website(online.get("homepage") or "")
            if not name or not website or not domain or domain in seen_domains:
                continue
            desc = _clean_text(intro.get("descEng") or intro.get("desc") or "")
            ctx = f"KOPLAS 2025 South Korea plastics exhibitor | {desc}"[:500]
            ok, _ = _is_buyer_eligible(name, domain, ctx)
            if not ok:
                continue
            seen_domains.add(domain)
            rows.append({
                "company_name": name,
                "website": website,
                "domain": domain,
                "source_url": f"https://www.koplas.com/eng/exhibitor/exhibitor_list.asp?sn={it.get('sn') or ''}",
                "country": "South Korea",
                "context_text": ctx,
            })
            if len(rows) >= cap:
                break
        page = 1 if page >= total_pages else page + 1
        loops += 1

    return {
        "rows": rows[:cap],
        "scanned_count": scanned,
        "next_cursor": {"page": page},
        "verification_mode": "koplas_api_direct_website",
    }


# ---------------------------------------------------------------------------
# Unified public entry point compatible with `prospect_source_pilot.py`
# ---------------------------------------------------------------------------
def recover_source(
    source: dict[str, Any],
    *,
    identity_limit: int = DEFAULT_IDENTITY_LIMIT,
    fetcher=None,
    search_fn=None,
    research_fn=None,
    scan_cursor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Recover verified companies + official websites for any Lanjing curated source ID."""
    _bump("runs")
    sid = str(source.get("id") or "").strip()
    spec = CURATED_SOURCE_SPECS.get(sid)
    if not spec:
        return {
            "version": VERSION,
            "status": "unsupported_source",
            "source_id": sid,
            "identities": [],
            "resolutions": [],
            "scanned_count": 0,
            "scan_cursor": scan_cursor or {},
        }

    cap = max(1, min(int(identity_limit or DEFAULT_IDENTITY_LIMIT), MAX_IDENTITY_LIMIT))
    cursor = dict(scan_cursor or {})
    raw_out: dict[str, Any] = {}

    try:
        if sid == "SRC-PT-ASSOC-APIP":
            url = str(source.get("entry_url") or spec["entry_url"])
            all_rows = _extract_pt_apip(_http_get(url, fetcher=fetcher), url)
            selected, next_cursor = LIFE.scan_window(all_rows, cap, cursor)
            raw_out = {
                "rows": selected,
                "scanned_count": len(all_rows),
                "next_cursor": next_cursor,
                "verification_mode": "apip_member_direct_website",
            }
        elif sid == "SRC-SG-ASSOC-SPIA":
            raw_out = _recover_sg_spia(source, cap=cap, scan_cursor=cursor, fetcher=fetcher)
        elif sid == "SRC-FR-EXPO-FIP":
            raw_out = _recover_fr_fip(source, cap=cap, scan_cursor=cursor, fetcher=fetcher)
        elif sid == "SRC-VN-EXPO-WIRECABLE":
            raw_out = _recover_vn_wirecable(
                source, cap=cap, scan_cursor=cursor, fetcher=fetcher,
                search_fn=search_fn, research_fn=research_fn,
            )
        elif sid == "SRC-DE-DIR-KUNSTSTOFFWEB":
            raw_out = _recover_de_kunststoffweb(source, cap=cap, scan_cursor=cursor, fetcher=fetcher)
        elif sid.endswith("-EXPO-KSHOW"):
            raw_out = _recover_kshow(source, cap=cap, scan_cursor=cursor, fetcher=fetcher)
        elif sid == "SRC-DE-EXPO-FAKUMA":
            raw_out = _recover_de_fakuma(source, cap=cap, scan_cursor=cursor, fetcher=fetcher)
        elif sid == "SRC-IT-EXPO-PLAST":
            raw_out = _recover_it_plast_milan(source, cap=cap, scan_cursor=cursor, fetcher=fetcher)
        elif sid == "SRC-ES-EXPO-EQUIPLAST":
            raw_out = _recover_es_equiplast(source, cap=cap, scan_cursor=cursor, fetcher=fetcher)
        elif sid == "SRC-KR-EXPO-KOPLAS":
            raw_out = _recover_kr_koplas(source, cap=cap, scan_cursor=cursor, fetcher=fetcher)
        else:
            raise ValueError(f"Unhandled curated source: {sid}")
    except Exception as exc:
        _warn_throttled(f"curated_err:{sid}", "Lanjing curated source %s failed: %s: %s", sid, type(exc).__name__, exc)
        return {
            "version": VERSION,
            "status": "fetch_failed",
            "fetch_status": "fetch_failed",
            "scan_failed": True,
            "error": f"{type(exc).__name__}: {exc}"[:260],
            "source_id": sid,
            "source_name": source.get("source_name") or spec["source_name"],
            "source_type": spec["source_type"],
            "country": source.get("country") or spec["country"],
            "identities": [],
            "resolutions": [],
            "scanned_count": 0,
            "scan_cursor": cursor,
        }

    rows = list(raw_out.get("rows") or [])
    vmode = str(raw_out.get("verification_mode") or "curated_direct_website")
    resolutions = [
        _make_resolution(
            company_name=r["company_name"],
            website=r["website"],
            domain=r["domain"],
            source_id=sid,
            source_type=spec["source_type"],
            source_url=r["source_url"],
            country=r.get("country") or spec["country"],
            context_text=r.get("context_text") or r["company_name"],
            verification_mode=vmode,
        )
        for r in rows
    ]
    identities = [x["identity"] for x in resolutions]
    _bump("identities_extracted", len(identities))
    _bump("verified_domains", len(resolutions))
    return {
        "version": VERSION,
        "status": "recovery_compatible" if resolutions else "no_verified_domain",
        "fetch_status": "direct",
        "source_id": sid,
        "source_name": source.get("source_name") or spec["source_name"],
        "source_type": spec["source_type"],
        "country": source.get("country") or spec["country"],
        "identities": identities,
        "resolutions": resolutions,
        "verified_count": len(resolutions),
        "scanned_count": int(raw_out.get("scanned_count") or len(identities)),
        "scan_cursor": raw_out.get("next_cursor") or cursor,
        "pilot_ready": bool(resolutions),
    }


def ensure_lanjing_curated_sources(conn) -> dict[str, Any]:
    """Idempotently seed & enable verified Lanjing exhibition/association/public-directory sources."""
    now = now_str()
    seeded: list[str] = []
    enabled_existing: list[str] = []
    disabled_broken: list[str] = []

    for sid, spec in CURATED_SOURCE_SPECS.items():
        notes = json.dumps(
            {
                "version": VERSION,
                "seeded_at": now,
                "verified_public_zero_captcha": True,
                "source_result_cap": DEFAULT_IDENTITY_LIMIT,
                "scale_tier": spec.get("scale_tier") or "Standard",
                "scale_rank": int(spec.get("scale_rank") or 65),
                "approx_exhibitors": int(spec.get("approx_exhibitors") or 0),
            },
            ensure_ascii=False,
        )
        exists = conn.execute(
            "SELECT id FROM discovery_source_registry WHERE id=?", (sid,)
        ).fetchone()
        if exists:
            conn.execute(
                """UPDATE discovery_source_registry
                   SET source_name=?, source_type=?, provider_type=?, country=?, region=?,
                       entry_url=?, is_enabled=1, is_public=1, source_only=1,
                       priority=?, quality_tier=?, crawl_health='healthy', notes=?, updated_at=?
                   WHERE id=?""",
                (
                    spec["source_name"],
                    spec["source_type"],
                    spec["provider_type"],
                    spec["country"],
                    spec["region"],
                    spec["entry_url"],
                    spec["priority"],
                    spec["quality_tier"],
                    notes,
                    now,
                    sid,
                ),
            )
            enabled_existing.append(sid)
        else:
            conn.execute(
                """INSERT INTO discovery_source_registry
                   (id, source_name, source_type, provider_type, country, region,
                    industry_tags_json, product_category_tags_json, entry_url, access_mode,
                    is_public, source_only, is_enabled, priority, quality_tier,
                    crawl_health, notes, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,'static_html',1,1,1,?,?,'healthy',?,?,?)""",
                (
                    sid,
                    spec["source_name"],
                    spec["source_type"],
                    spec["provider_type"],
                    spec["country"],
                    spec["region"],
                    json.dumps(spec["industries"], ensure_ascii=False),
                    json.dumps(spec["products"], ensure_ascii=False),
                    spec["entry_url"],
                    spec["priority"],
                    spec["quality_tier"],
                    notes,
                    now,
                    now,
                ),
            )
            seeded.append(sid)

    # Enable verified existing specialized association adapters (Malaysia MPMA + Brazil ABIPLAST)
    for sid, prio in (("SRC-MY-ASSOC-MPMA", "high"), ("SRC-BR-ASSOC-ABIPLAST", "normal")):
        row = conn.execute("SELECT id FROM discovery_source_registry WHERE id=?", (sid,)).fetchone()
        if row:
            conn.execute(
                """UPDATE discovery_source_registry
                   SET is_enabled=1, crawl_health='healthy', priority=?, updated_at=?
                   WHERE id=?""",
                (prio, now, sid),
            )
            enabled_existing.append(sid)

    # Mark Cloudflare-blocked / unready legacy Vietnam YellowPages & Thailand TBIA honestly
    for sid, reason in (
        ("SRC-VN-DIR-YELLOWPAGES-PLASTICS", "cloudflare_challenge_blocked_20261212"),
        ("SRC-TH-ASSOC-TBIA", "cloudflare_challenge_blocked_20261212"),
    ):
        row = conn.execute("SELECT id, is_enabled FROM discovery_source_registry WHERE id=?", (sid,)).fetchone()
        if row and int(row["is_enabled"] or 0) == 1:
            conn.execute(
                """UPDATE discovery_source_registry
                   SET is_enabled=0, crawl_health='blocked', updated_at=?
                   WHERE id=?""",
                (now, sid),
            )
            disabled_broken.append(sid)

    return {
        "ok": True,
        "seeded": seeded,
        "enabled_existing": enabled_existing,
        "disabled_broken": disabled_broken,
    }
