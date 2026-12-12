"""DS-09-06 ABIPLAST public associates-directory compatibility adapter."""
from __future__ import annotations
import prospect_source_lifecycle_v3 as LIFE

import json
import re
import time

import requests

import prospect_discovery_service as DS
import prospect_purchase_application_evidence as HQ
import prospect_source_identity_resolver as R
import prospect_website_research as PWR

ENTRY = "https://restrito.abiplast.org.br/associados"
MAX_SCAN = 180
RESOLUTION_LIMIT = 15
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
)
MANUFACTURING_PROCESSES = (
    "extrus", "inje", "sopro", "termoform", "rotomold", "calandr",
    "lamina", "granula", "moldagem", "pigmenta", "compress",
)
NONCOMPANY_TERMS = (
    "associação", "associacao", "sindicato", "instituto", "federação", "federacao",
)


def _decode_js(raw: str) -> str:
    try:
        return json.loads('"' + str(raw or "").replace('"', '\"') + '"')
    except Exception:
        try:
            return bytes(str(raw or ""), "utf-8").decode("unicode_escape")
        except Exception:
            return str(raw or "")


def _quoted_list(raw: str) -> list[str]:
    out = []
    for item in re.findall(r'"((?:\\.|[^"\\])*)"', str(raw or "")):
        value = _decode_js(item).strip()
        if value:
            out.append(value)
    return out


def fetch_directory(fetcher=None) -> str:
    if fetcher:
        raw = fetcher(ENTRY)
        if hasattr(raw, "read"):
            raw = raw.read()
        return raw.decode("utf-8", "ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
    last = None
    for attempt in range(3):
        try:
            response = requests.get(
                ENTRY,
                headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"},
                timeout=20,
            )
            response.raise_for_status()
            return response.text
        except Exception as exc:
            last = exc
            if attempt < 2:
                time.sleep(0.4 * (attempt + 1))
    raise last


def extract_companies(html: str, limit: int = MAX_SCAN) -> list[dict]:
    text = str(html or "")
    start = text.find("companies: [")
    if start < 0:
        return []
    end_match = re.search(r"\n\s{20}segments:\s*\[", text[start:])
    end = start + end_match.start() if end_match else len(text)
    block = text[start:end]
    chunks = re.findall(r'\{\s*name:\s*"((?:\\.|[^"\\])*)"([\s\S]*?)\}\s*,?', block)
    out = []
    for raw_name, body in chunks:
        def scalar(field):
            m = re.search(rf'\b{re.escape(field)}:\s*"((?:\\.|[^"\\])*)"', body)
            return _decode_js(m.group(1)).strip() if m else ""

        def array(field):
            m = re.search(rf"\b{re.escape(field)}:\s*\[([\s\S]*?)\]", body)
            return _quoted_list(m.group(1)) if m else []

        name = _decode_js(raw_name).strip()
        if not name:
            continue
        process = array("process")
        segments = array("segments")
        products = array("products")
        resins = array("resins")
        row = {
            "company_name": name,
            "phone": scalar("phone") or None,
            "email": scalar("email") or None,
            "website": scalar("website") or None,
            "catalog": scalar("catalog") or None,
            "city": scalar("city") or None,
            "state": scalar("state") or None,
            "process": process,
            "segments": segments,
            "products": products,
            "resins": resins,
            "source_url": ENTRY,
            "source_type": "association",
        }
        row["source_context_text"] = " ".join(process + segments + products + resins)
        out.append(row)
        if len(out) >= limit:
            break
    return out


def buyer_score(row: dict) -> int:
    name = str(row.get("company_name") or "").casefold()
    if any(term in name for term in NONCOMPANY_TERMS):
        return -20
    process = [str(x).casefold() for x in row.get("process") or []]
    products = [str(x).strip() for x in row.get("products") or [] if str(x).strip()]
    resins = [str(x).strip() for x in row.get("resins") or [] if str(x).strip()]
    segments = [str(x).strip() for x in row.get("segments") or [] if str(x).strip()]
    manufacturing = any(any(term in p for term in MANUFACTURING_PROCESSES) for p in process)
    score = 4 if manufacturing else 0
    score += 3 if resins else 0
    score += 2 if products else 0
    score += 1 if segments else 0
    score += 1 if row.get("website") else 0
    score += 1 if row.get("email") else 0
    if not manufacturing and not products and not resins:
        score -= 10
    return score


def directory_buyer_role(identity: dict) -> dict:
    score = buyer_score(identity)
    if score < 7:
        return {"fit": "unknown", "reason": "ABIPLAST structured evidence below downstream Buyer ICP gate", "signals": []}
    processes = [x for x in identity.get("process") or [] if x]
    resins = [x for x in identity.get("resins") or [] if x]
    products = [x for x in identity.get("products") or [] if x]
    return {
        "fit": "target_buyer",
        "reason": "ABIPLAST directory lists downstream plastics processing plus resin/product evidence; purchase remains unverified",
        "signals": (["abiplast_structured_processor"] + processes[:2] + resins[:3] + products[:2])[:8],
    }


def verified_site_buyer_role(resolution: dict, research_fn=None) -> dict:
    if resolution.get("status") != "verified":
        return {"fit": "unknown", "reason": "official site unresolved", "signals": []}
    website = (resolution.get("resolution") or {}).get("website")
    if not website:
        return {"fit": "unknown", "reason": "official site missing", "signals": []}
    research = (research_fn or PWR.research_website)(website, [], max_pages=3)
    text = research.get("combined_text") or ""
    lower = text.casefold()
    machinery_signals = (
        "máquinas", "maquinas", "extrusoras", "equipamentos",
        "roscas e cilindros", "machinery", "equipment manufacturer",
        "machines for plastic", "plastic machinery",
    )
    if any(signal in lower for signal in machinery_signals):
        return {
            "fit": "unknown",
            "reason": "verified official site primarily describes plastics machinery/equipment, not a polymer-additives buyer",
            "signals": ["official_site_machinery_nonbuyer"],
            "negative_nonbuyer": True,
        }
    role = DS.classify_buyer_fit(text, research.get("company_type"), [])
    if role.get("fit") in {"supplier_peer", "target_buyer", "distributor_buyer", "mixed_peer_buyer"}:
        return role
    app = HQ.classify_application_text(text)
    if app.get("strength") == "strong":
        return {
            "fit": "target_buyer",
            "reason": "verified official site has strong downstream polymer application evidence; purchase remains unverified",
            "signals": ["hq03_application_ready"] + list(app.get("resins") or []) + list(app.get("applications") or []),
        }
    return role


def recover_source(item: dict, identity_limit: int = RESOLUTION_LIMIT, fetcher=None,
                   search_fn=None, research_fn=None,scan_cursor=None) -> dict:
    try:
        identities = extract_companies(fetch_directory(fetcher), MAX_SCAN)
        fetch_status = "direct_embedded_dataset"
    except Exception as exc:
        return {
            "status": "fetch_failed", "fetch_status": "fetch_failed", "error": f"{type(exc).__name__}: {exc}",
            "scanned_count": 0, "eligible_count": 0, "selected_count": 0,
            "verified_count": 0, "buyer_ready_count": 0, "pilot_ready": False,
            "identities": [], "resolutions": [], "filter": "abiplast_process_resin_product_prefilter",
        }
    ranked = [x for x in identities if buyer_score(x) > 0]
    ranked.sort(
        key=lambda x: (
            buyer_score(x),
            1 if x.get("website") else 0,
            1 if x.get("email") else 0,
            str(x.get("company_name") or ""),
        ),
        reverse=True,
    )
    selected, next_cursor = LIFE.scan_window(ranked,max(1,min(int(identity_limit or 1),RESOLUTION_LIMIT)),scan_cursor)
    resolutions = []
    for identity in selected:
        website = str(identity.get("website") or "").strip()
        if not website:
            resolutions.append({
                "status": "source_identity_only", "identity": identity,
                "diagnostics": {"reason": "abiplast_website_missing_no_search_guess"},
            })
            continue
        direct = dict(identity)
        direct["profile_url"] = website
        resolutions.append(R.resolve_official_site(
            direct, country="Brazil", search_fn=search_fn, research_fn=research_fn,
        ))
    verified = [x for x in resolutions if x.get("status") == "verified"]
    buyer_ready = []
    for row in verified:
        identity = row.get("identity") or {}
        directory_role = directory_buyer_role(identity)
        try:
            site_role = verified_site_buyer_role(row, research_fn)
        except Exception:
            site_role = {"fit": "unknown", "reason": "website buyer research failed", "signals": []}
        role = site_role
        if (
            site_role.get("fit") == "unknown"
            and not site_role.get("negative_nonbuyer")
            and directory_role.get("fit") == "target_buyer"
        ):
            role = directory_role
        row["site_buyer_role"] = role
        if role.get("fit") in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}:
            buyer_ready.append(row)
    return {"scan_cursor":next_cursor,
        "status": "recovery_compatible" if len(verified) >= 2 else (
            "identity_extracted_but_unresolved" if identities else fetch_status
        ),
        "fetch_status": fetch_status,
        "scanned_count": len(identities),
        "eligible_count": len(ranked),
        "selected_count": len(selected),
        "verified_count": len(verified),
        "buyer_ready_count": len(buyer_ready),
        "pilot_ready": len(verified) >= 2 and len(buyer_ready) >= 1,
        "identities": selected,
        "resolutions": resolutions,
        "filter": "abiplast_process_resin_product_prefilter",
    }
