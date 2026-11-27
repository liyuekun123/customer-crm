"""Low-cost Buyer ICP prefilter for DS-04 source pilots.

The prefilter only uses source/profile/search metadata already gathered before
the normal website-research stage. It is deliberately conservative: only
high-confidence negatives are rejected; ambiguous companies pass as
uncertain_pass so the existing Discovery funnel remains authoritative.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import prospect_discovery_service as PDS

_COUNTRY_ALIASES = {
    "india": {"india", "indian"},
    "vietnam": {"vietnam", "viet nam", "vietnamese"},
    "thailand": {"thailand", "thai"},
    "china": {"china", "chinese", "prc"},
    "south korea": {"south korea", "korea", "korean"},
    "germany": {"germany", "german"},
    "italy": {"italy", "italian"},
    "japan": {"japan", "japanese"},
}
_GEO_NAME_HINTS = {
    "china": "china",
    "hangzhou": "china",
    "jiangsu": "china",
    "zhejiang": "china",
    "tianjin": "china",
    "shanghai": "china",
    "guangdong": "china",
    "shenzhen": "china",
    "korea": "south korea",
}
_TLD_COUNTRY = {
    ".com.cn": "china",
    ".co.kr": "south korea",
    ".co.th": "thailand",
    ".in": "india",
    ".vn": "vietnam",
    ".th": "thailand",
    ".cn": "china",
    ".de": "germany",
    ".kr": "south korea",
    ".jp": "japan",
}

_POSITIVE_MATERIAL_SIGNALS = (
    "masterbatch", "master batch", "compound", "compounding",
    "polymer", "plastics", "plastic ", "resin", "resins",
    "cable compounds", "wire compounds", "lszh", "halogen free",
    "packaging", "film extrusion", "plastic film", "molding", "moulding",
    "pipe extrusion", "plastic pipe", "engineering plastics",
)
_STRONG_NONBUYER_SIGNALS = (
    "healthtech", "digital health", "wearable sensor", "remote health",
    "hospital", "university", "research institute", "consulting service",
    "software platform", "media company",
)
_STRONG_UNRELATED_PRODUCT_SIGNALS = (
    "bioethanol", "bio-ethanol", "biofuel", "bio-fuel",
    "butt welding machine", "welding machines", "cold welding machines",
    "drawing machine", "manufacturing equipment", "cable machinery",
    "wire machinery", "optical fiber manufacturing equipment",
    "injection molding machine", "injection moulding machine",
    "plastic injection machine", "plastic machinery",
    "metal roofing", "roofing sheet", "steel building", "pre-engineered steel",
    "mica machining parts",
    "máy ép nhựa", "cung cấp máy ép nhựa", "dòng máy ép nhựa",
)


def _safe_json(raw):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _normalize_country(value: str | None) -> str:
    raw = " ".join(str(value or "").lower().replace("-", " ").split())
    for canonical, aliases in _COUNTRY_ALIASES.items():
        if raw in aliases:
            return canonical
        for alias in aliases:
            if re.search(r"(?<![a-z])" + re.escape(alias) + r"(?![a-z])", raw):
                return canonical
    return raw


def _host(url: str | None) -> str:
    host = (urlparse(str(url or "")).hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _description_metadata(result: dict) -> dict:
    payload = _safe_json(result.get("description"))
    verification = payload.get("verification")
    return verification if isinstance(verification, dict) else {}


def low_cost_text(result: dict) -> str:
    payload = _safe_json(result.get("description"))
    verification = payload.get("verification")
    verification = verification if isinstance(verification, dict) else {}
    identity = payload.get("source_identity")
    identity = identity if isinstance(identity, dict) else {}
    parts = [
        result.get("source_company_name"),
        result.get("title"),
        result.get("source_context_text"),
        identity.get("company_name"),
        verification.get("search_title"),
        verification.get("search_description"),
    ]
    return " ".join(" ".join(str(x or "").split()) for x in parts if x).strip()


def _explicit_country(result: dict, text: str) -> tuple[str | None, str, list[str]]:
    signals: list[str] = []
    clue = _normalize_country(result.get("source_country_clue"))
    if clue:
        signals.append(f"source_country:{clue}")
        return clue, "high", signals

    lower_text = " ".join(str(text or "").lower().split())
    for canonical, aliases in _COUNTRY_ALIASES.items():
        for alias in sorted(aliases, key=len, reverse=True):
            patterns = (
                rf"(?<![a-z]){re.escape(alias)}[- ]based(?![a-z])",
                rf"\bbased\s+in\s+{re.escape(alias)}\b",
                rf"\bheadquartered\s+in\s+{re.escape(alias)}\b",
                rf"\blocated\s+in\s+{re.escape(alias)}\b",
            )
            if any(re.search(pattern, lower_text) for pattern in patterns):
                signals.append(f"text_country:{alias}->{canonical}")
                return canonical, "high", signals

    company = " ".join(str(
        result.get("source_company_name") or result.get("title") or ""
    ).lower().split())
    for token, country in _GEO_NAME_HINTS.items():
        if token in company:
            signals.append(f"name_geo:{token}->{country}")
            return country, "high", signals

    host = _host(result.get("url"))
    for suffix, country in sorted(_TLD_COUNTRY.items(), key=lambda x: -len(x[0])):
        if host.endswith(suffix):
            signals.append(f"domain_country:{suffix}->{country}")
            return country, "medium", signals
    return None, "none", signals


def evaluate(result: dict, *, target_country: str, product_codes: list[str] | None = None) -> dict:
    text = low_cost_text(result)
    hay = " " + text.lower() + " "
    target = _normalize_country(target_country)
    signals: list[str] = []

    explicit_country, country_confidence, country_signals = _explicit_country(result, text)
    signals.extend(country_signals)
    if explicit_country and target and explicit_country != target and country_confidence == "high":
        return {
            "decision": "reject",
            "reason_code": "country_reject",
            "confidence": "high",
            "uncertain": False,
            "signals": signals[:8],
            "text_sample": text[:500],
        }

    ctype = PDS.classify_company_type(text)
    buyer_fit = PDS.classify_buyer_fit(text, ctype, [])
    if buyer_fit.get("fit") == "supplier_peer":
        return {
            "decision": "reject",
            "reason_code": "supplier_peer_reject",
            "confidence": "high",
            "uncertain": False,
            "signals": (signals + list(buyer_fit.get("signals") or []))[:8],
            "text_sample": text[:500],
        }

    nonbuyer_hits = [term for term in _STRONG_NONBUYER_SIGNALS if term in hay]
    if nonbuyer_hits:
        return {
            "decision": "reject",
            "reason_code": "nonbuyer_reject",
            "confidence": "high",
            "uncertain": False,
            "signals": (signals + nonbuyer_hits)[:8],
            "text_sample": text[:500],
        }

    positive_hits = [term for term in _POSITIVE_MATERIAL_SIGNALS if term in hay]
    host = _host(result.get("url"))
    host_positive = [
        token for token in (
            "masterbatch", "compound", "polymer", "plastic", "resin",
            "cable", "film", "pack", "extrusion",
        )
        if token in host
    ]
    positive_hits.extend(f"domain:{token}" for token in host_positive)
    unrelated_hits = [term for term in _STRONG_UNRELATED_PRODUCT_SIGNALS if term in hay]
    host_unrelated = [
        token for token in ("ethanol", "biofuel", "machinery", "machine", "steel")
        if token in host
    ]
    unrelated_hits.extend(f"domain:{token}" for token in host_unrelated)
    if unrelated_hits and not positive_hits:
        return {
            "decision": "reject",
            "reason_code": "product_signal_reject",
            "confidence": "high",
            "uncertain": False,
            "signals": (signals + unrelated_hits)[:8],
            "text_sample": text[:500],
        }

    if buyer_fit.get("fit") in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}:
        return {
            "decision": "pass",
            "reason_code": "buyer_icp_pass",
            "confidence": "medium",
            "uncertain": False,
            "signals": (signals + list(buyer_fit.get("signals") or []) + positive_hits)[:8],
            "text_sample": text[:500],
        }

    if positive_hits:
        return {
            "decision": "pass",
            "reason_code": "product_signal_pass",
            "confidence": "medium",
            "uncertain": False,
            "signals": (signals + positive_hits)[:8],
            "text_sample": text[:500],
        }

    return {
        "decision": "pass",
        "reason_code": "uncertain_pass",
        "confidence": "low",
        "uncertain": True,
        "signals": signals[:8],
        "text_sample": text[:500],
    }
