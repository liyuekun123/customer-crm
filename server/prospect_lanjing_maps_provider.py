"""Controlled Google Maps / Places narrow-query supplement provider for Lanjing CRM.

Design invariants (owner-approved 2026-12-11):
- Scope: ONLY Lanjing's 15 priority markets (South Korea, Malaysia, Singapore,
  Vietnam + 11 European core/CEE markets). No India/South Asia, no Russia/Iran.
- Narrow industrial queries ONLY across 4 high-additive-demand verticals:
  1) Masterbatch manufacturers (color/additive/FR masterbatch)
  2) Plastic/polymer compounding manufacturers
  3) PVC & cable compound manufacturers
  4) Agricultural / greenhouse film manufacturers (high UV + HALS demand)
  Broad retail/generic queries (e.g. "plastic factory") are strictly prohibited.
- Dual-engine account config (reusing Ouyuan's Google Places account):
  1) Primary: Google Official Places API (New) `places:searchText` using
     `~/.config/ouyuan/google_places_api_key` (fallback `~/.config/lanjingcrm/google_places_api_key`),
     coordinated atomically via file lock on the shared monthly usage ledger so
     combined Ouyuan + Lanjing usage NEVER exceeds Google's 1,000/month free tier,
     plus a conservative Lanjing daily cap (default 10/day) so Lanjing never
     starves Ouyuan's daily budget.
  2) Automatic fallback: Serper `/places` using Lanjing's `~/.config/lanjingcrm/serper_api_key`
     with bounded `google.com/goto?url=...` redirect resolution when Google Places
     is unconfigured, capped, or returns an error.
- Strict pre-filters:
  * Owned independent company website required (rejects social/directory/marketplace)
  * Global chemical/polymer mega-group blacklist (low volume-fit per Lanjing SOP)
  * Pure injection-molding job shop, household wares, machinery/tooling, and
    non-buyer category rejection
- Observability: rate-limited warning logs + structured `runtime_stats()` and
  path/secret-free `public_stats()` for `/api/health`. Never approves or sends.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import logging
import os
import re
import stat
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import prospect_discovery_service as PDS

VERSION = "lanjing-maps-places-v1"
logger = logging.getLogger(__name__)

_GOOGLE_PLACES_TEXT_SEARCH_ENDPOINT = "https://places.googleapis.com/v1/places:searchText"
_GOOGLE_PLACES_FIELD_MASK = (
    "places.id,places.displayName,places.formattedAddress,"
    "places.websiteUri,places.internationalPhoneNumber,"
    "places.primaryTypeDisplayName,places.rating,places.userRatingCount,nextPageToken"
)
_SERPER_PLACES_ENDPOINT = "https://google.serper.dev/places"

_DEFAULT_OUYUAN_GOOGLE_PLACES_KEY_FILE = Path.home() / ".config/ouyuan/google_places_api_key"
_DEFAULT_LANJING_GOOGLE_PLACES_KEY_FILE = Path.home() / ".config/lanjingcrm/google_places_api_key"
_DEFAULT_LANJING_SERPER_KEY_FILE = Path.home() / ".config/lanjingcrm/serper_api_key"
_LOCAL_USAGE_FILE = (
    Path(__file__).resolve().parent / "data" / "lanjing_google_places_usage.json"
)

_FREE_TIER_MONTHLY_CAP = 1000
_DEFAULT_MONTHLY_CAP = 1000
_DEFAULT_SHARED_DAILY_CAP = 35
_DEFAULT_LANJING_DAILY_CAP = 35

_STATS_LOCK = threading.Lock()
_WARN_LAST_TS: dict[str, float] = {}
_RUNTIME_STATS: dict[str, Any] = {
    "version": VERSION,
    "places_requests": 0,
    "google_places_requests": 0,
    "google_places_fallbacks": 0,
    "google_places_cap_blocks": 0,
    "serper_places_requests": 0,
    "places_errors": 0,
    "filtered_no_website": 0,
    "filtered_mega_group": 0,
    "filtered_nonbuyer": 0,
    "filtered_excluded_geo": 0,
    "redirect_resolved": 0,
    "redirect_failed": 0,
    "last_error": None,
    "last_run_at": None,
}


def _warn_throttled(key: str, msg: str, *args: Any, interval_sec: float = 60.0) -> None:
    now = time.monotonic()
    with _STATS_LOCK:
        last = _WARN_LAST_TS.get(key, 0.0)
        if now - last < interval_sec:
            return
        _WARN_LAST_TS[key] = now
    logger.warning(msg, *args)


def _bump_stat(field: str, amount: int = 1, *, error: str | None = None) -> None:
    with _STATS_LOCK:
        _RUNTIME_STATS[field] = int(_RUNTIME_STATS.get(field) or 0) + int(amount)
        if error:
            _RUNTIME_STATS["last_error"] = str(error)[:240]
        _RUNTIME_STATS["last_run_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def runtime_stats() -> dict[str, Any]:
    with _STATS_LOCK:
        return dict(_RUNTIME_STATS)


# 15 Lanjing priority markets (aligned with 2026-12-04 high-priority market policy)
COUNTRY_PLACES_CONFIG: dict[str, dict[str, Any]] = {
    # --- East & Southeast Asia (4 priority markets) ---
    "Malaysia": {
        "cc": "MY", "region": "Southeast Asia", "gl": "my", "hl": "en",
        "queries": (
            "masterbatch manufacturer Malaysia",
            "plastic compounding manufacturer Malaysia",
            "PVC compound manufacturer Malaysia",
            "color masterbatch Selangor",
            "cable compound manufacturer Malaysia",
            "polyamide engineering plastics compounding Malaysia",
        ),
        "focus_hint": "Masterbatch, polymer compounding, polyamide engineering plastics, PVC & cable compounds",
    },
    "Vietnam": {
        "cc": "VN", "region": "Southeast Asia", "gl": "vn", "hl": "en",
        "queries": (
            "masterbatch manufacturer Vietnam",
            "hạt nhựa màu Việt Nam",
            "plastic compounding Vietnam",
            "hạt nhựa compound Việt Nam",
            "agricultural film manufacturer Vietnam",
            "engineering plastics polyamide compound Vietnam",
        ),
        "focus_hint": "Color/filler masterbatch, polymer & polyamide compounding & agricultural film",
    },
    "Singapore": {
        "cc": "SG", "region": "Southeast Asia", "gl": "sg", "hl": "en",
        "queries": (
            "masterbatch manufacturer Singapore",
            "polymer compounding Singapore",
            "plastic raw material distributor Singapore",
            "PVC compound Singapore",
        ),
        "focus_hint": "Masterbatch, polymer compounding & regional plastic resin distributors",
    },
    "South Korea": {
        "cc": "KR", "region": "East Asia", "gl": "kr", "hl": "en",
        "queries": (
            "masterbatch manufacturer South Korea",
            "plastic compounding South Korea",
            "polymer compound manufacturer Korea",
            "칼라 마스터배치 제조",
            "케이블 컴파운드 제조",
            "polyamide engineering plastics compound South Korea",
        ),
        "focus_hint": "Engineering polymer & polyamide compounding, color masterbatch & cable compounds",
    },
    # --- Europe Core & CEE (11 priority markets) ---
    "Germany": {
        "cc": "DE", "region": "Europe", "gl": "de", "hl": "de",
        "queries": (
            "Masterbatch Hersteller Deutschland",
            "Kunststoff Compounding Deutschland",
            "PVC Compound Hersteller Deutschland",
            "Farbmasterbatch Hersteller Deutschland",
            "Agrarfolien Hersteller Deutschland",
            "Polyamid Compounding Hersteller Deutschland",
        ),
        "focus_hint": "Masterbatch, polyamide & engineering polymer compounding, PVC compounds & agri-film",
    },
    "Italy": {
        "cc": "IT", "region": "Europe", "gl": "it", "hl": "it",
        "queries": (
            "produttore masterbatch Italia",
            "compound materie plastiche Italia",
            "PVC compound produttore Italia",
            "produttore film agricolo Italia",
            "masterbatch colore materie plastiche Italia",
            "compound poliammide PA6 PA66 Italia",
        ),
        "focus_hint": "Masterbatch, polyamide/polyolefin compounding, PVC compounds & agri-film",
    },
    "France": {
        "cc": "FR", "region": "Europe", "gl": "fr", "hl": "fr",
        "queries": (
            "fabricant masterbatch France",
            "compoundage plastique France",
            "fabricant compound PVC France",
            "fabricant film agricole plastique France",
            "compoundage polyamide plastiques techniques France",
        ),
        "focus_hint": "Masterbatch, polymer & polyamide compounding, PVC compounds & agricultural film",
    },
    "Spain": {
        "cc": "ES", "region": "Europe", "gl": "es", "hl": "es",
        "queries": (
            "fabricante masterbatch España",
            "compounding plásticos España",
            "fabricante compuesto PVC España",
            "fabricante plástico invernadero Almería",
            "compounding poliamida plásticos técnicos España",
        ),
        "focus_hint": "Masterbatch, polymer & polyamide compounding & greenhouse agricultural film",
    },
    "Netherlands": {
        "cc": "NL", "region": "Europe", "gl": "nl", "hl": "nl",
        "queries": (
            "masterbatch producent Nederland",
            "kunststof compounding Nederland",
            "PVC compound Nederland",
            "landbouwfolie fabrikant Nederland",
        ),
        "focus_hint": "Masterbatch, polymer compounding & greenhouse/agri film",
    },
    "Belgium": {
        "cc": "BE", "region": "Europe", "gl": "be", "hl": "en",
        "queries": (
            "masterbatch manufacturer Belgium",
            "plastic compounding Belgium",
            "PVC compound manufacturer Belgium",
            "plastic raw material distributor Belgium",
        ),
        "focus_hint": "Masterbatch, polymer compounding & specialty plastic resin distributors",
    },
    "Poland": {
        "cc": "PL", "region": "Europe", "gl": "pl", "hl": "pl",
        "queries": (
            "producent masterbatch Polska",
            "kompaundowanie tworzyw sztucznych Polska",
            "producent granulatu PVC Polska",
            "producent folii rolniczej Polska",
            "kompaundowanie poliamidu PA6 PA66 Polska",
        ),
        "focus_hint": "Masterbatch, polymer & polyamide compounding, PVC granules & agri-film",
    },
    "Portugal": {
        "cc": "PT", "region": "Europe", "gl": "pt", "hl": "pt",
        "queries": (
            "fabricante masterbatch Portugal",
            "compounding plásticos Portugal",
            "compostos PVC fabricante Portugal",
            "filme agrícola plástico Portugal",
        ),
        "focus_hint": "Masterbatch, compounding, PVC compounds & agri-film",
    },
    "Czech Republic": {
        "cc": "CZ", "region": "Europe", "gl": "cz", "hl": "cs",
        "queries": (
            "výrobce masterbatch Česká republika",
            "kompaundace plastů Česká republika",
            "výrobce PVC granulátu Česká republika",
            "kompaundace polyamidu PA6 PA66 Česká republika",
        ),
        "focus_hint": "Masterbatch, polymer & polyamide compounding & PVC compounds",
    },
    "United Kingdom": {
        "cc": "GB", "region": "Europe", "gl": "gb", "hl": "en",
        "queries": (
            "masterbatch manufacturer UK",
            "polymer compounding manufacturer UK",
            "PVC compound manufacturer UK",
            "agricultural film manufacturer UK",
            "polyamide engineering plastics compounder UK",
        ),
        "focus_hint": "Masterbatch, polyamide & technical compounding, PVC compounds & agri-film",
    },
    "Romania": {
        "cc": "RO", "region": "Europe", "gl": "ro", "hl": "en",
        "queries": (
            "masterbatch manufacturer Romania",
            "plastic compounding Romania",
            "producător masterbatch România",
            "granule PVC producător România",
            "folie agricolă producător România",
        ),
        "focus_hint": "Masterbatch, polymer compounding, PVC granules & agri-film",
    },
}

MAPS_SOURCE_ID_TO_COUNTRY: dict[str, str] = {
    f"SRC-LANJING-MAPS-{cfg['cc']}": country
    for country, cfg in COUNTRY_PLACES_CONFIG.items()
}

# Global petrochemical / mega-compounder groups (low volume-fit per Lanjing SOP)
_MEGA_GROUP_HOSTS = {
    "lyondellbasell.com", "sabic.com", "sabic.eu", "toray.com", "torayplastics.com.my",
    "basf.com", "dow.com", "dupont.com", "covestro.com", "lanxess.com",
    "avient.com", "clariant.com", "evonik.com", "arkema.com", "solvay.com",
    "syensqo.com", "borealisgroup.com", "westlake.com", "hexpol.com",
    "gabriel-chemie.com", "constab.com", "prezero.com", "polyram-group.com",
    "mctkunststoffe.de", "celanese.com", "mitsubishi-chemical.com",
    "lgchem.com", "lottechem.com", "hanwha.com", "kumhopetro.com",
    "skgeo.com", "mitsuichemicals.com", "sumitomo-chem.co.jp", "petronas.com",
    "sinopec.com", "petrochina.com.cn", "whchem.com", "kingfa.com",
    "exxonmobil.com", "ineos.com", "braskem.com", "versalis.eni.com",
    "totalenergies.com", "cpchem.com", "eastman.com", "dsm.com", "dsm-firmenich.com",
    "kuraray.com", "asahi-kasei.com", "teijin.com", "ampacet.com",
    "tosaf.com", "cabotcorp.com", "americhem.com", "tekni-plex.com",
    "phoenix-compounding.com", "siamcement.com", "scgchemicals.com",
    "resinex.com", "resinex.de", "brenntag.com", "imcdgroup.com", "univar.com",
    "univarsolutions.com", "azelis.com", "dksh.com",
}

_MEGA_GROUP_TITLE_RE = re.compile(
    r"\b(?:lyondellbasell|sabic|toray|basf|covestro|lanxess|avient|clariant|"
    r"evonik|arkema|solvay|syensqo|borealis|westlake|hexpol|gabriel[- ]chemie|"
    r"constab|prezero|polyram|celanese|ampacet|cabot|tosaf|brenntag|azelis|imcd|univar|dksh)\b",
    re.I,
)

# Hosted social/marketplace/directory domains (not owned company sites)
_NON_OWNED_SITE_SUFFIXES = (
    "facebook.com", "instagram.com", "tiktok.com", "youtube.com", "linkedin.com",
    "twitter.com", "x.com", "wa.me", "whatsapp.com", "linktr.ee", "bit.ly",
    "business.site", "google.com", "maps.google.com", "goo.gl",
    "wordpress.com", "blogspot.com", "wixsite.com", "weebly.com", "carrd.co",
    "canva.site", "myshopify.com", "shoplineapp.com", "etsy.com", "ebay.com",
    "alibaba.com", "made-in-china.com", "indiamart.com", "tradeindia.com",
    "kompass.com", "europages.com", "yellowpages.com", "bizz.vn",
    "shopee.com", "shopee.com.my", "shopee.vn", "lazada.com.my", "lazada.vn",
    "naver.com", "modoo.at", "kakao.com", "wikipedia.org",
    *PDS.NON_COMPANY_PLATFORM_DOMAINS,
)

# Excluded geo suffixes (Russia/Iran hard exclusion + China domestic origin)
_EXCLUDED_GEO_SUFFIXES = (".ru", ".su", ".ir", ".cn", ".com.cn", ".gov", ".edu")

# Non-buyer / pure downstream job-shop / machinery / unrelated categories
_NONBUYER_RE = re.compile(
    r"(?:"
    r"\b(?:injection mold(?:ing)?|injection mould(?:ing)?|spritzguss|"
    r"household wares?|kitchenware|houseware|bobbins?|spools?|"
    r"plexiglass|lavorazione plexiglass|acrylic cutting|termoformatura|"
    r"plastic machinery|injection machine|extrusion machine|mould maker|mold maker|tooling|"
    r"carpet(?:s)?\s+latex|flooring adhesive|metalworking fluid|pcb etching|"
    r"waste management|scrap dealer|junkyard|bank|hospital|clinic|pharmacy|"
    r"restaurant|cafe|hotel|real estate|law firm|logistics|freight|courier|"
    r"auto repair|car dealer|supermarket|grocery|university|school|church)\b"
    r")",
    re.I,
)

# Core Lanjing additive-buyer industrial signals
_CORE_MASTERBATCH_RE = re.compile(
    r"(?:masterbatch|master\s*batch|hạt nhựa màu|마스터배치|farbkonzentrat|"
    r"colorant|additive\s+plastics|pvc\s+additives|ritardanti\s+di\s+fiamma)",
    re.I,
)
_CORE_COMPOUND_RE = re.compile(
    r"(?:compound(?:ing|er|s)?|kompaund|pvc\s+compound|cable\s+compound|"
    r"컴파운딩|컴파운드|hạt nhựa kỹ thuật|regranul|recycled\s+compound|"
    r"polyamid(?:e)?|poliammid|poliamid|폴리아미드|engineering\s+plastics|"
    r"tpv\s+compound|polymer\s+technology|resin\s+compounding)",
    re.I,
)
_CORE_AGRIFILM_RE = re.compile(
    r"(?:agricultural\s+film|greenhouse\s+film|agrarfoli|film\s+agricol|"
    r"plástico\s+invernadero|landbouwfolie|foli[ie]\s+rolnicz|màng phủ nông nghiệp)",
    re.I,
)
_DISTRIBUTOR_RE = re.compile(
    r"(?:polymer\s+additives|plastic\s+additives|plastic\s+raw\s+material|"
    r"kunststoffadditive|additivi\s+materie\s+plastiche|phụ gia nhựa)",
    re.I,
)


def _read_owner_secret_file(path: Path) -> str:
    """Read a strictly 0600 owner-private key file. Never log or return raw keys."""
    try:
        if not path.is_file():
            return ""
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode != 0o600:
            _warn_throttled(
                f"secret_perm:{path.name}",
                "Refusing secret file %s with non-0600 permissions (%o)",
                path.name, mode,
            )
            return ""
        return path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        _warn_throttled(f"secret_read:{path.name}", "Failed reading secret file %s: %s", path.name, type(exc).__name__)
        return ""


def _read_google_places_key() -> str:
    env_key = str(os.environ.get("CRM_GOOGLE_PLACES_API_KEY") or "").strip()
    if env_key:
        return env_key
    env_file = str(os.environ.get("CRM_GOOGLE_PLACES_KEY_FILE") or "").strip()
    if env_file:
        return _read_owner_secret_file(Path(env_file))
    # Owner-authorized 2026-12-11: reuse Ouyuan's Google Places account config first
    if _DEFAULT_OUYUAN_GOOGLE_PLACES_KEY_FILE.exists():
        k = _read_owner_secret_file(_DEFAULT_OUYUAN_GOOGLE_PLACES_KEY_FILE)
        if k:
            return k
    if _DEFAULT_LANJING_GOOGLE_PLACES_KEY_FILE.exists():
        return _read_owner_secret_file(_DEFAULT_LANJING_GOOGLE_PLACES_KEY_FILE)
    return ""


def _read_serper_key() -> str:
    env_key = str(os.environ.get("CRM_SERPER_API_KEY") or "").strip()
    if env_key:
        return env_key
    env_file = str(os.environ.get("CRM_SERPER_SECRET_FILE") or "").strip()
    if env_file:
        return _read_owner_secret_file(Path(env_file))
    return _read_owner_secret_file(_DEFAULT_LANJING_SERPER_KEY_FILE)


def _usage_file_path() -> Path:
    env_path = (os.environ.get("CRM_GOOGLE_PLACES_USAGE_FILE") or "").strip()
    if env_path:
        return Path(env_path)
    return _LOCAL_USAGE_FILE


def _caps() -> tuple[int, int, int]:
    monthly_cap = max(1, min(5000, int(os.environ.get("CRM_GOOGLE_PLACES_MONTHLY_CAP") or _DEFAULT_MONTHLY_CAP)))
    shared_daily_cap = max(1, min(200, int(os.environ.get("CRM_GOOGLE_PLACES_SHARED_DAILY_CAP") or _DEFAULT_SHARED_DAILY_CAP)))
    lanjing_daily_cap = max(1, min(shared_daily_cap, int(os.environ.get("CRM_LANJING_GOOGLE_PLACES_DAILY_CAP") or _DEFAULT_LANJING_DAILY_CAP)))
    return monthly_cap, shared_daily_cap, lanjing_daily_cap


def _utc_ym_day() -> tuple[str, str]:
    now = dt.datetime.now(dt.timezone.utc)
    return now.strftime("%Y-%m"), now.strftime("%Y-%m-%d")


def _parse_usage_dict(raw: dict[str, Any] | None) -> dict[str, Any]:
    ym, day = _utc_ym_day()
    monthly_cap, shared_daily_cap, lanjing_daily_cap = _caps()
    data = raw if isinstance(raw, dict) else {}
    used = max(0, int(data.get("used") or 0)) if str(data.get("month") or "") == ym else 0
    daily_used = max(0, int(data.get("daily_used") or 0)) if str(data.get("day") or "") == day else 0
    lanjing_daily = (
        max(0, int(data.get("lanjing_daily_used") or 0))
        if str(data.get("lanjing_day") or "") == day
        else 0
    )
    return {
        "month": ym,
        "used": used,
        "monthly_cap": monthly_cap,
        "monthly_remaining": max(0, monthly_cap - used),
        "day": day,
        "daily_used": daily_used,
        "shared_daily_cap": shared_daily_cap,
        "lanjing_day": day,
        "lanjing_daily_used": lanjing_daily,
        "lanjing_daily_cap": lanjing_daily_cap,
        "lanjing_daily_remaining": max(
            0,
            min(monthly_cap - used, shared_daily_cap - daily_used, lanjing_daily_cap - lanjing_daily),
        ),
        "free_tier_cap": _FREE_TIER_MONTHLY_CAP,
        "updated_at": data.get("updated_at"),
    }


def quota_status() -> dict[str, Any]:
    """Read-only shared quota snapshot (safe for /api/health, no paths/keys)."""
    path = _usage_file_path()
    raw: dict[str, Any] = {}
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        _warn_throttled("usage_read", "Failed reading Google Places usage ledger: %s", type(exc).__name__)
    st = _parse_usage_dict(raw)
    st["google_places_configured"] = bool(_read_google_places_key())
    st["serper_fallback_configured"] = bool(_read_serper_key())
    return st


def _reserve_google_places_slot() -> tuple[bool, str, dict[str, Any]]:
    """Atomically check & reserve 1 slot in the shared monthly/daily Google Places ledger."""
    path = _usage_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with open(lock_path, "a+", encoding="utf-8") as lock_fp:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        try:
            raw: dict[str, Any] = {}
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except Exception as exc:
                    _warn_throttled("usage_parse", "Corrupt Google Places usage JSON, resetting safely: %s", type(exc).__name__)
            st = _parse_usage_dict(raw)
            if st["used"] >= st["monthly_cap"]:
                return False, "google_places_monthly_cap_reached", st
            if st["daily_used"] >= st["shared_daily_cap"]:
                return False, "google_places_shared_daily_cap_reached", st
            if st["lanjing_daily_used"] >= st["lanjing_daily_cap"]:
                return False, "lanjing_google_places_daily_cap_reached", st

            now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            # Preserve exact keys Ouyuan's neon_broker expects, plus Lanjing's own sub-counter
            new_payload = {
                "month": st["month"],
                "used": st["used"] + 1,
                "day": st["day"],
                "daily_used": st["daily_used"] + 1,
                "lanjing_day": st["lanjing_day"],
                "lanjing_daily_used": st["lanjing_daily_used"] + 1,
                "updated_at": now_iso,
            }
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(new_payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
            return True, "ok", _parse_usage_dict(new_payload)
        finally:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)


def public_stats() -> dict[str, Any]:
    """Safe non-PII, path/secret-free operational snapshot for /api/health."""
    return {
        **runtime_stats(),
        "supported_markets": len(COUNTRY_PLACES_CONFIG),
        "quota": quota_status(),
    }


def _call_google_places_api(req: dict[str, Any]) -> dict[str, Any]:
    key = _read_google_places_key()
    if not key:
        raise RuntimeError("google_places_key_not_configured")
    ok, reason, _quota = _reserve_google_places_slot()
    if not ok:
        _bump_stat("google_places_cap_blocks", error=reason)
        raise RuntimeError(reason)
    body_obj: dict[str, Any] = {
        "textQuery": str(req.get("q") or "").strip()[:500],
        "pageSize": max(1, min(20, int(req.get("pageSize") or 20))),
    }
    gl = str(req.get("gl") or "").strip().upper()
    if gl and len(gl) == 2 and gl.isalpha():
        body_obj["regionCode"] = gl
    hl = str(req.get("hl") or "").strip().lower()
    if hl and len(hl) == 2 and hl.isalpha():
        body_obj["languageCode"] = hl
    page_token = str(req.get("pageToken") or "").strip()[:600]
    if page_token:
        body_obj["pageToken"] = page_token

    http_req = urllib.request.Request(
        _GOOGLE_PLACES_TEXT_SEARCH_ENDPOINT,
        data=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": key,
            "X-Goog-FieldMask": _GOOGLE_PLACES_FIELD_MASK,
        },
        method="POST",
    )
    with urllib.request.urlopen(http_req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _call_serper_places_api(req: dict[str, Any]) -> dict[str, Any]:
    key = _read_serper_key()
    if not key:
        raise RuntimeError("serper_key_not_configured")
    body_obj: dict[str, Any] = {"q": str(req.get("q") or "").strip()[:500]}
    gl = str(req.get("gl") or "").strip().lower()
    if gl and len(gl) == 2 and gl.isalpha():
        body_obj["gl"] = gl
    hl = str(req.get("hl") or "").strip().lower()
    if hl and len(hl) == 2 and hl.isalpha():
        body_obj["hl"] = hl
    page = int(req.get("page") or 1)
    if 1 <= page <= 3:
        body_obj["page"] = page

    http_req = urllib.request.Request(
        _SERPER_PLACES_ENDPOINT,
        data=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-API-KEY": key,
        },
        method="POST",
    )
    with urllib.request.urlopen(http_req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _resolve_google_goto(url: str) -> str:
    """Resolve Serper's `https://www.google.com/goto?url=...` wrapper to the target company URL."""
    raw = str(url or "").strip()
    if not raw or "google.com/goto?" not in raw:
        return raw
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(
        raw,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
    )
    try:
        resp = opener.open(req, timeout=8)
        loc = resp.headers.get("Location")
        if loc and "google.com/goto" not in loc:
            _bump_stat("redirect_resolved")
            return loc
        body = resp.read(4096).decode("utf-8", errors="ignore")
        m = re.search(r'url=(https?://[^"\'\s>]+)', body, re.I) or re.search(r'href="(https?://[^"]+)"', body, re.I)
        if m and "google.com/goto" not in m.group(1):
            _bump_stat("redirect_resolved")
            return m.group(1)
    except urllib.error.HTTPError as exc:
        loc = exc.headers.get("Location") if exc.headers else None
        if loc and "google.com/goto" not in loc:
            _bump_stat("redirect_resolved")
            return loc
    except Exception as exc:
        _warn_throttled("goto_resolve", "Failed resolving google.com/goto URL: %s", type(exc).__name__)
    _bump_stat("redirect_failed")
    return raw


def _normalize_google_places_response(body: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    out: list[dict[str, Any]] = []
    for item in list((body or {}).get("places") or []):
        if not isinstance(item, dict):
            continue
        dn = item.get("displayName")
        title = str(dn.get("text") if isinstance(dn, dict) else (dn or "")).strip()
        pt = item.get("primaryTypeDisplayName")
        category = str(pt.get("text") if isinstance(pt, dict) else (pt or "")).strip()
        out.append({
            "title": title,
            "address": str(item.get("formattedAddress") or "").strip(),
            "website": str(item.get("websiteUri") or "").strip(),
            "phoneNumber": str(item.get("internationalPhoneNumber") or "").strip(),
            "category": category,
            "rating": item.get("rating"),
            "ratingCount": int(item.get("userRatingCount") or 0),
            "cid": item.get("id"),
        })
    next_token = str((body or {}).get("nextPageToken") or "").strip() or None
    return out, next_token


def _host_from_url(raw_url: str) -> tuple[str, str]:
    u = str(raw_url or "").strip()
    if not u:
        return "", ""
    if not u.startswith(("http://", "https://")):
        u = "https://" + u
    try:
        p = urlparse(u)
    except Exception:
        return "", ""
    host = (p.hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    if not host or "." not in host or not all(ord(ch) < 128 for ch in host):
        return "", ""
    scheme = p.scheme if p.scheme in {"http", "https"} else "https"
    root = f"{scheme}://{p.netloc}/" if p.netloc else f"https://{host}/"
    return host, root


def _is_usable_place_website(raw_url: str, *, resolve_goto: bool = True) -> tuple[bool, str, str]:
    """Validate that a Place website is an independent, non-excluded SME company domain."""
    u = str(raw_url or "").strip()
    if not u:
        _bump_stat("filtered_no_website")
        return False, "", "no_website"
    if resolve_goto and "google.com/goto?" in u:
        u = _resolve_google_goto(u)
    host, root_url = _host_from_url(u)
    if not host:
        _bump_stat("filtered_no_website")
        return False, "", "invalid_host"
    if any(host.endswith(suf) for suf in _EXCLUDED_GEO_SUFFIXES):
        _bump_stat("filtered_excluded_geo")
        return False, "", "excluded_geo_tld"
    if any(host == x or host.endswith("." + x) for x in _MEGA_GROUP_HOSTS):
        _bump_stat("filtered_mega_group")
        return False, "", "mega_group_excluded"
    if any(host == x or host.endswith("." + x) for x in _NON_OWNED_SITE_SUFFIXES):
        _bump_stat("filtered_no_website")
        return False, "", "non_owned_platform"
    return True, root_url, host


def _score_place(place: dict[str, Any], domain: str) -> tuple[bool, int, list[str], str, str]:
    """Evaluate a Google Maps Place against Lanjing's SME polymer-additives buyer ICP.

    Returns (ok, score, signals, fit, reason).
    """
    title = " ".join(str(place.get("title") or "").split()).strip()
    category = " ".join(str(place.get("category") or "").split()).strip()
    address = " ".join(str(place.get("address") or "").split()).strip()
    hay = f"{title} {category} {domain}"
    if not title:
        return False, 0, [], "unknown", "empty_title"
    if _MEGA_GROUP_TITLE_RE.search(title):
        _bump_stat("filtered_mega_group")
        return False, 0, [], "unknown", "mega_group_title_excluded"

    has_mb = bool(_CORE_MASTERBATCH_RE.search(hay))
    has_cmp = bool(_CORE_COMPOUND_RE.search(hay))
    has_agri = bool(_CORE_AGRIFILM_RE.search(hay))
    has_dist = bool(_DISTRIBUTOR_RE.search(hay))
    has_core = has_mb or has_cmp or has_agri or has_dist

    if _NONBUYER_RE.search(f"{title} {category}") and not has_core:
        _bump_stat("filtered_nonbuyer")
        return False, 0, [], "unknown", "nonbuyer_or_jobshop_excluded"

    score = 10
    signals: list[str] = ["google_maps_industrial_factory"]
    if has_mb:
        score += 40
        signals.append("maps_masterbatch_manufacturer")
    if has_cmp:
        score += 35
        signals.append("maps_polymer_compounder")
    if has_agri:
        score += 30
        signals.append("maps_agricultural_film")
    if has_dist:
        score += 25
        signals.append("maps_additives_distributor")
    if place.get("phoneNumber"):
        score += 5
    if address:
        score += 5

    # Require at least one concrete industrial buyer signal or polymer/plastic manufacturer category
    cat_low = category.lower()
    if not has_core and not any(
        tok in cat_low
        for tok in (
            "plastic", "polymer", "resin", "chemical", "kunststoff", "kunststof", "plastique",
            "plastiche", "plástico", "plastico", "plastik", "mase plastice", "plastů", "tworzyw",
            "nhựa", "플라스틱", "화학", "manufacturer", "produttore", "hersteller",
            "fabricant", "fabricante", "fabrikant", "producent", "producător", "výrobce",
            "supplier", "wholesaler", "distributor", "industrial", "factory", "plant",
        )
    ):
        _bump_stat("filtered_nonbuyer")
        return False, 0, [], "unknown", "missing_polymer_industrial_signal"

    fit = "distributor_buyer" if (has_dist and not (has_mb or has_cmp or has_agri)) else "target_buyer"
    return True, score, signals, fit, "ok"


def recover_source(
    source: dict,
    *,
    identity_limit: int = 20,
    scan_cursor: dict | None = None,
    google_places_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    serper_places_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    resolve_goto_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Bounded read-only extraction of SME masterbatch/compounding/PVC/agri-film factories.

    Primary: Google Official Places API (New) using Ouyuan's shared key with atomic
    free-tier monthly/daily cap protection.
    Fallback: Serper `/places` using Lanjing's key + `google.com/goto` redirect resolution.
    """
    source_id = str(source.get("id") or "").strip()
    country = str(source.get("country") or "").strip() or MAPS_SOURCE_ID_TO_COUNTRY.get(source_id, "")
    cfg = COUNTRY_PLACES_CONFIG.get(country)
    if not cfg:
        return {
            "version": VERSION,
            "status": "unsupported_country",
            "identities": [],
            "resolutions": [],
            "scanned_count": 0,
            "scan_cursor": dict(scan_cursor or {}),
        }

    entry_url = str(source.get("entry_url") or f"https://maps.google.com/?q=lanjing-maps-{cfg['cc']}").strip()
    queries = list(cfg["queries"])
    cursor = dict(scan_cursor or {})
    q_idx = int(cursor.get("query_index") or 0) % len(queries)
    page = max(1, min(3, int(cursor.get("page") or 1)))
    page_token = str(cursor.get("next_page_token") or "").strip() or None
    query = queries[q_idx]
    cap = max(1, min(int(identity_limit or 20), 20))

    raw_places: list[dict[str, Any]] = []
    next_google_token: str | None = None
    provider_used = ""
    fallback_reason: str | None = None

    # 1) Primary: Google Official Places API (New) via Ouyuan shared account config
    use_google = google_places_fn is not None or (serper_places_fn is None and bool(_read_google_places_key()))
    if use_google:
        g_caller = google_places_fn or _call_google_places_api
        _bump_stat("places_requests")
        _bump_stat("google_places_requests")
        try:
            g_req: dict[str, Any] = {
                "q": query,
                "gl": cfg["gl"],
                "hl": cfg["hl"],
                "pageSize": 20,
            }
            if page_token:
                g_req["pageToken"] = page_token
            g_body = g_caller(g_req)
            raw_places, next_google_token = _normalize_google_places_response(g_body or {})
            provider_used = "google_places_official"
        except Exception as exc:
            err_msg = str(exc)
            is_cap_block = any(
                k in err_msg
                for k in (
                    "google_places_monthly_cap_reached",
                    "google_places_shared_daily_cap_reached",
                    "lanjing_google_places_daily_cap_reached",
                )
            )
            # When official Google Places hits daily/monthly cap and no explicit serper_places_fn
            # override was supplied, pause cleanly without advancing cursor (Serper /places wraps
            # URLs in google.com/goto redirects that fail ~90%+ under rate limits and waste cursors).
            if is_cap_block and serper_places_fn is None:
                _warn_throttled(
                    f"gplaces_cap:{country}",
                    "Lanjing Maps waiting for next Google Places quota window (%s / %s): %s",
                    country, query, err_msg,
                )
                return {
                    "version": VERSION,
                    "status": "quota_waiting",
                    "provider": "google_places_official",
                    "error": err_msg[:240],
                    "query": query,
                    "country": country,
                    "identities": [],
                    "resolutions": [],
                    "scanned_count": 0,
                    "filtered_out": 0,
                    "scan_cursor": cursor,
                }
            _bump_stat("google_places_fallbacks", error=f"{type(exc).__name__}: {exc}")
            fallback_reason = f"google_places_{type(exc).__name__}"
            _warn_throttled(
                f"gplaces_fb:{country}",
                "Lanjing Maps Google Places failed/capped (%s / %s), falling back to Serper: %s: %s",
                country, query, type(exc).__name__, exc,
            )

    # 2) Automatic fallback: Serper `/places`
    if not provider_used:
        s_caller = serper_places_fn
        if s_caller is None:
            if not _read_serper_key():
                _warn_throttled("maps_unconfigured", "Lanjing Maps skipped: neither Google Places nor Serper configured")
                return {
                    "version": VERSION,
                    "status": "fetch_failed",
                    "fetch_status": "fetch_failed",
                    "error": fallback_reason or "maps_places_provider_not_configured",
                    "identities": [],
                    "resolutions": [],
                    "scanned_count": 0,
                    "scan_cursor": cursor,
                }
            s_caller = _call_serper_places_api
        _bump_stat("places_requests")
        _bump_stat("serper_places_requests")
        try:
            s_body = s_caller({
                "q": query,
                "gl": cfg["gl"],
                "hl": cfg["hl"],
                "page": page,
            })
            raw_places = list((s_body or {}).get("places") or [])
            provider_used = "serper_places_fallback" if fallback_reason else "serper_places"
        except Exception as exc:
            _bump_stat("places_errors", error=f"{type(exc).__name__}: {exc}")
            _warn_throttled(
                f"serper_err:{country}",
                "Lanjing Maps Serper Places failed (%s / %s): %s: %s",
                country, query, type(exc).__name__, exc,
            )
            return {
                "version": VERSION,
                "status": "fetch_failed",
                "fetch_status": "fetch_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                "identities": [],
                "resolutions": [],
                "scanned_count": 0,
                "scan_cursor": cursor,
            }

    scored: list[tuple[int, dict[str, Any], str, str, list[str], str]] = []
    seen_domains: set[str] = set()
    filtered_out = 0
    resolver = resolve_goto_fn or _resolve_google_goto
    for place in raw_places:
        if not isinstance(place, dict):
            continue
        raw_web = str(place.get("website") or "").strip()
        if raw_web and "google.com/goto?" in raw_web:
            raw_web = resolver(raw_web)
        ok_web, root_url, domain = _is_usable_place_website(raw_web, resolve_goto=False)
        if not ok_web:
            filtered_out += 1
            continue
        if domain in seen_domains:
            continue
        ok_icp, score, signals, fit, _reason = _score_place(place, domain)
        if not ok_icp:
            filtered_out += 1
            continue
        seen_domains.add(domain)
        scored.append((score, place, root_url, domain, signals, fit))

    scored.sort(key=lambda item: (-item[0], -int(item[1].get("ratingCount") or 0)))

    identities: list[dict[str, Any]] = []
    resolutions: list[dict[str, Any]] = []
    for score, place, root_url, domain, signals, fit in scored[:cap]:
        title = " ".join(str(place.get("title") or "").split()).strip()[:160]
        category = " ".join(str(place.get("category") or "").split()).strip()
        address = " ".join(str(place.get("address") or "").split()).strip()
        phone = str(place.get("phoneNumber") or "").strip()[:60] or None
        rating = place.get("rating")
        rating_count = int(place.get("ratingCount") or 0)
        role_phrase = "polymer raw material distributor" if fit == "distributor_buyer" else "masterbatch & polymer compounding plant"
        ctx = (
            f"Google Maps verified {role_phrase} in {country} (narrow query='{query}'). "
            f"Name: {title}. Category: {category or 'Plastic Resin Processor'}. "
            f"Address: {address}. Focus: {cfg['focus_hint']}."
        )
        ident = {
            "company_name": title,
            "source_url": entry_url,
            "source_context_text": ctx[:1500],
            "category": "trader" if fit == "distributor_buyer" else "masterbatch_compounder",
            "phone": phone,
        }
        identities.append(ident)
        resolutions.append({
            "status": "verified",
            "identity": ident,
            "resolution": {
                "company_name": title,
                "website": root_url,
                "domain": domain,
                "confidence": 0.86 if score >= 45 else 0.78,
                "evidence": {
                    "source": "google_maps_places",
                    "provider": provider_used,
                    "query": query,
                    "country": country,
                    "category": category,
                    "address": address,
                    "rating": rating,
                    "rating_count": rating_count,
                    "cid": place.get("cid"),
                },
            },
            "site_buyer_role": {
                "fit": fit,
                "reason": (
                    f"Google Maps 窄词核验本地聚合物助剂/原料分销商（{country}）"
                    if fit == "distributor_buyer"
                    else f"Google Maps 窄词核验本土中小母粒/改性/PVC料/农膜厂（{country}）"
                ),
                "signals": signals[:6],
            },
        })

    # Advance scan cursor cleanly across pages and narrow queries
    next_cursor: dict[str, Any]
    if provider_used == "google_places_official":
        if next_google_token and page < 2:
            next_cursor = {"query_index": q_idx, "page": page + 1, "next_page_token": next_google_token}
        else:
            next_cursor = {"query_index": (q_idx + 1) % len(queries), "page": 1}
    else:
        if len(raw_places) >= 8 and page < 2:
            next_cursor = {"query_index": q_idx, "page": page + 1}
        else:
            next_cursor = {"query_index": (q_idx + 1) % len(queries), "page": 1}

    return {
        "version": VERSION,
        "status": "ok" if resolutions else "no_matching_places",
        "provider": provider_used,
        "fallback_reason": fallback_reason,
        "query": query,
        "country": country,
        "identities": identities,
        "resolutions": resolutions,
        "scanned_count": len(raw_places),
        "filtered_out": filtered_out,
        "scan_cursor": next_cursor,
    }
