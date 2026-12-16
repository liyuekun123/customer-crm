"""Gemini Decision 1 (Decisions API) semantic coprocessor for Lanjing Chemical CRM (V2).

Scope & isolation:
- Dedicated to Qingdao Lanjing Chemical Co., Ltd. (polymer additives: antioxidants,
  UV absorbers, HALS light stabilizers, optical brighteners, flame retardants,
  nucleating agents, polymer lubricants).
- Reads ONLY Lanjing's Paid Tier API key from `CRM_LANJING_GEMINI_API_KEY` or the
  strictly `0600` owner-private file `~/.config/lanjingcrm/gemini_api_key`
  (NEVER falls back to Ouyuan's Free Tier key).
- Strictly advisory & closed-set (`noul`, `choice`, `score`). NEVER owns CRM facts,
  prices, EU REACH disclosures, do-not-send rules, approval, scheduling, or sending.
- Fail-safe: any HTTP 429/network error enters a short cooldown, emits a rate-limited
  warning log, and returns None so deterministic rules and full AI Providers continue.
"""
from __future__ import annotations

from collections import OrderedDict
import json
import logging
import os
import re
import stat
import sys
import threading
import time
import urllib.error
from urllib.parse import urlparse
import urllib.request
from pathlib import Path
from typing import Any

_LOG = logging.getLogger("crm.lanjing_gemini_decision")

DEFAULT_MODEL = "gemini-decision-1"
_REST_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
_DEFAULT_KEY_FILE = Path.home() / ".config/lanjingcrm/gemini_api_key"

_LOCK = threading.Lock()
_COOLDOWN_UNTIL = 0.0
_LAST_WARN_AT: dict[str, float] = {}
_CONTACT_CACHE: OrderedDict[tuple[str, str, str], tuple[float, dict[str, Any]]] = OrderedDict()
_CONTACT_CACHE_MAX = 1024
_CONTACT_CACHE_TTL_SEC = 24 * 3600.0

_LAST_STATS: dict[str, Any] = {
    "calls": 0,
    "ok": 0,
    "errors": 0,
    "rate_limited": 0,
    "total_input_tokens": 0,
    "total_latency_ms": 0,
    "last_ok_at": None,
    "last_error": None,
    # Per-pillar counters
    "inbound_calls": 0,
    "inbound_blocked": 0,
    "contact_calls": 0,
    "contact_cache_hits": 0,
    "contact_rejected_dpo": 0,
    "contact_rejected_nonperson": 0,
    "contact_rejected_support": 0,
    "contact_role_upgraded": 0,
    "prospect_calls": 0,
    "prospect_hit_relevant": 0,
    "prospect_hit_nonbuyer": 0,
    "prospect_fallthrough": 0,
    "commercial_calls": 0,
    "commercial_approved": 0,
    "commercial_rejected": 0,
    "commercial_held": 0,
}

# Lightweight PII & pricing scrubber (defense-in-depth even on Paid Tier)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d[\d\s().-]{7,18}\d)(?!\w)")
_PRICE_RE = re.compile(
    r"(?i)(?:USD|EUR|GBP|CNY|RMB|US\$|\$|€|£)\s*\d[\d,]*(?:\.\d+)?(?:\s*/\s*(?:kg|mt|ton|tonne|lb|drum|bag))?"
)
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b")

_BUCKET_TO_ROLE_CLASS = {
    "procurement_buyer": "采购",
    "rd_technical_formulation": "技术研发",
    "owner_ceo_md": "管理层",
}


def _inc(key: str, delta: int = 1) -> None:
    with _LOCK:
        _LAST_STATS[key] = int(_LAST_STATS.get(key) or 0) + delta


def record_role_upgrade() -> None:
    _inc("contact_role_upgraded", 1)


def record_prospect_fallthrough() -> None:
    _inc("prospect_fallthrough", 1)


def warn_rate_limited(tag: str, msg: str, *args: Any, min_interval_sec: float = 60.0) -> None:
    now = time.monotonic()
    with _LOCK:
        prev = _LAST_WARN_AT.get(tag, 0.0)
        if now - prev < min_interval_sec:
            return
        _LAST_WARN_AT[tag] = now
    _LOG.warning(msg, *args)


def clear_caches_for_test() -> None:
    with _LOCK:
        _CONTACT_CACHE.clear()
        _LAST_WARN_AT.clear()


def redact_for_decision(text: str, *, max_chars: int = 5500) -> str:
    """Scrub raw emails/phones/unit prices/IBANs and clamp length cleanly."""
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = _EMAIL_RE.sub("[EMAIL]", raw)
    cleaned = _IBAN_RE.sub("[BANK]", cleaned)
    cleaned = _PRICE_RE.sub("[PRICE]", cleaned)
    cleaned = _PHONE_RE.sub("[PHONE]", cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "\n...[truncated]"
    return cleaned


def _running_test_process() -> bool:
    if os.environ.get("CRM_TEST_MODE") == "1":
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    return "unittest" in sys.modules


def enabled() -> bool:
    raw = str(os.environ.get("CRM_LANJING_GEMINI_DECISION_ENABLED", "1")).strip().lower()
    return raw not in ("0", "false", "no", "off")


def in_cooldown() -> bool:
    return time.monotonic() < _COOLDOWN_UNTIL


def _set_cooldown(seconds: float) -> None:
    global _COOLDOWN_UNTIL
    _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, time.monotonic() + max(1.0, float(seconds)))


def _read_owner_secret_file(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode != 0o600:
            return ""
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _load_api_key() -> str:
    env_key = str(os.environ.get("CRM_LANJING_GEMINI_API_KEY") or "").strip()
    if env_key:
        return env_key
    if _running_test_process():
        return ""
    key_path = Path(os.environ.get("CRM_LANJING_GEMINI_KEY_FILE") or _DEFAULT_KEY_FILE)
    return _read_owner_secret_file(key_path)


def available() -> bool:
    if not enabled() or in_cooldown():
        return False
    return bool(_load_api_key())


def stats() -> dict[str, Any]:
    with _LOCK:
        snap = dict(_LAST_STATS)
        cache_size = len(_CONTACT_CACHE)
    ok_cnt = max(1, int(snap.get("ok") or 0))
    avg_ms = int(int(snap.get("total_latency_ms") or 0) / ok_cnt) if snap.get("ok") else 0
    return {
        **snap,
        "avg_latency_ms": avg_ms,
        "contact_cache_size": cache_size,
        "enabled": enabled(),
        "in_cooldown": in_cooldown(),
        "available": available(),
        "model": DEFAULT_MODEL,
        "key_file": str(os.environ.get("CRM_LANJING_GEMINI_KEY_FILE") or _DEFAULT_KEY_FILE),
    }


def public_stats() -> dict[str, Any]:
    """Safe non-PII, path-free operational stats suitable for /api/health."""
    data = stats()
    data.pop("key_file", None)
    return data


def evaluate(
    input_text: str,
    questions: dict[str, Any],
    *,
    model: str = DEFAULT_MODEL,
    max_chars: int = 5500,
    redact: bool = True,
    timeout: float = 20.0,
) -> dict[str, Any] | None:
    """Evaluate closed-set questions via Gemini Decisions API. Fail-safe: returns None on error."""
    if not enabled() or in_cooldown() or not questions:
        return None
    api_key = _load_api_key()
    if not api_key:
        return None
    prepared = redact_for_decision(input_text, max_chars=max_chars) if redact else str(input_text or "")[:max_chars]
    if not prepared.strip():
        return None
    body = json.dumps(
        {"model": model, "input": prepared, "questions": questions},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        _REST_ENDPOINT,
        data=body,
        headers={
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
            "User-Agent": "LanjingCRM/2.0",
        },
        method="POST",
    )
    _inc("calls", 1)
    t0 = time.monotonic()
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
                return None
            ms = int((time.monotonic() - t0) * 1000)
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            tokens = int(usage.get("total_input_tokens") or usage.get("total_tokens") or 0)
            with _LOCK:
                _LAST_STATS["ok"] += 1
                _LAST_STATS["total_input_tokens"] += tokens
                _LAST_STATS["total_latency_ms"] += ms
                _LAST_STATS["last_ok_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                _LAST_STATS["last_error"] = None
            data["_latency_ms"] = ms
            return data
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503) and attempt == 0:
                time.sleep(1.0)
                continue
            with _LOCK:
                _LAST_STATS["errors"] += 1
                _LAST_STATS["last_error"] = f"HTTP {exc.code}"
                if exc.code == 429:
                    _LAST_STATS["rate_limited"] += 1
            if exc.code == 429:
                _set_cooldown(30.0)
            elif exc.code in (401, 403):
                _set_cooldown(300.0)
            warn_rate_limited(
                f"http_{exc.code}",
                "Lanjing Gemini Decision API HTTP %s; falling back cleanly",
                exc.code,
            )
            return None
        except Exception as exc:
            if attempt == 0:
                time.sleep(0.8)
                continue
            with _LOCK:
                _LAST_STATS["errors"] += 1
                _LAST_STATS["last_error"] = type(exc).__name__
            warn_rate_limited(
                f"exc_{type(exc).__name__}",
                "Lanjing Gemini Decision API error (%s); falling back cleanly",
                type(exc).__name__,
            )
            return None
    return None


def _noul_prob(answers: dict[str, Any], key: str) -> float:
    item = answers.get(key)
    if not isinstance(item, dict):
        return 0.0
    try:
        return max(0.0, min(1.0, float(item.get("noul") or 0.0)))
    except (TypeError, ValueError):
        return 0.0


def _choice_result(answers: dict[str, Any], key: str) -> tuple[str, float, dict[str, float]]:
    item = answers.get(key)
    if not isinstance(item, dict):
        return "", 0.0, {}
    choice = str(item.get("choice") or "").strip()
    try:
        conf = max(0.0, min(1.0, float(item.get("confidence") or 0.0)))
    except (TypeError, ValueError):
        conf = 0.0
    raw_probs = item.get("probabilities") if isinstance(item.get("probabilities"), dict) else {}
    probs: dict[str, float] = {}
    for k, v in raw_probs.items():
        try:
            probs[str(k)] = float(v)
        except (TypeError, ValueError):
            pass
    return choice, conf, probs


def _score_value(answers: dict[str, Any], key: str) -> float:
    item = answers.get(key)
    if not isinstance(item, dict):
        return 0.0
    for field in ("score", "expected_score", "value"):
        if field in item and item[field] is not None:
            try:
                return float(item[field])
            except (TypeError, ValueError):
                pass
    return 0.0


# ---------------------------------------------------------------------------
# Pillar 1: Inbound Email Triage (Platform Hidden-Email & Auto-Reply Guard)
# ---------------------------------------------------------------------------

def classify_inbound_message(
    subject: str,
    body_text: str,
    *,
    from_domain: str = "",
    sender_hint: str = "",
) -> dict[str, Any] | None:
    """Classify an inbound email in a single Decision 1 forward pass."""
    text = (
        f"Sender domain: {from_domain or 'unknown'}\n"
        f"Sender hint: {sender_hint or 'none'}\n"
        f"Subject: {subject or ''}\n\n"
        f"Message body:\n{body_text or ''}"
    )
    questions = {
        "message_category": {
            "type": "choice",
            "instructions": "Classify the primary nature of this inbound email to a B2B chemical supplier.",
            "criteria": {
                "direct_buyer_inquiry": "A real buyer or business contact directly emailing an inquiry, technical question, RFQ, or reply that can be answered by email.",
                "platform_hidden_email_notice": "A B2B marketplace/platform notification (e.g. Alibaba, Made-in-China, Global Sources, EC21, TradeWheel) notifying of an inquiry where the buyer's email is hidden or warning not to reply directly via email.",
                "auto_reply_or_bounce": "An out-of-office auto-responder, mail delivery bounce, security alert, or automated system receipt requiring no sales reply.",
                "spam_or_marketing": "Unsolicited marketing, newsletter, vendor pitch, or irrelevant promotional email.",
            },
        },
        "is_platform_hidden_email": {
            "type": "noul",
            "instructions": "Does this message originate from a marketplace/platform notification stating the buyer's email address is hidden or warning not to reply directly by email?",
        },
        "buyer_intent": {
            "type": "choice",
            "instructions": "What is the actionable buyer intent expressed in the message?",
            "criteria": {
                "request_quote": "Requests pricing, MOQ, FOB/CIF terms, lead time, or commercial quotation.",
                "request_sample": "Requests or agrees to evaluate product samples or trial lots.",
                "request_tds_coa_reach": "Requests TDS, SDS, COA, EU REACH coverage confirmation, or product catalog.",
                "technical_spec_discussion": "Discusses polymer grades, dosage, CAS numbers, thermal/UV stability, or packaging specs.",
                "referral_or_redirect": "Redirects to another colleague/department or says recipient is not in charge.",
                "decline_or_opt_out": "Declines the offer or asks not to be contacted again.",
                "non_buyer_or_system": "System notification, auto-reply, bounce, or no actionable buyer intent.",
            },
        },
        "purchase_signal": {
            "type": "score",
            "instructions": "Rate the concrete buying/sourcing signal strength in this message.",
            "criteria": [
                "No buying interest, pure system alert, spam, or explicit decline",
                "Weak curiosity or generic acknowledgement without concrete product details",
                "Concrete inquiry mentioning specific additive categories, grades, TDS/COA, or sample interest",
                "Strong active sourcing inquiry with clear grades, quantity, target market, or quotation request",
            ],
        },
    }
    _inc("inbound_calls", 1)
    resp = evaluate(text, questions, max_chars=4200, redact=True)
    if not resp:
        return None
    ans = resp["answers"]
    category, cat_conf, cat_probs = _choice_result(ans, "message_category")
    hidden_prob = _noul_prob(ans, "is_platform_hidden_email")
    intent, intent_conf, _ = _choice_result(ans, "buyer_intent")
    signal_score = _score_value(ans, "purchase_signal")

    is_hidden_notice = (
        hidden_prob >= 0.85
        or (category == "platform_hidden_email_notice" and cat_conf >= 0.85)
    )
    is_system_non_reply = category == "auto_reply_or_bounce" and cat_conf >= 0.90
    blocked = bool(is_hidden_notice or is_system_non_reply)
    if blocked:
        _inc("inbound_blocked", 1)
    return {
        "model": DEFAULT_MODEL,
        "message_category": category,
        "message_category_confidence": round(cat_conf, 4),
        "message_category_probs": {k: round(v, 4) for k, v in cat_probs.items()},
        "is_platform_hidden_email_prob": round(hidden_prob, 4),
        "is_platform_hidden_email": is_hidden_notice,
        "block_email_reply_draft": blocked,
        "block_reason": (
            "platform_hidden_email_no_direct_reply"
            if is_hidden_notice
            else ("auto_reply_or_bounce" if is_system_non_reply else None)
        ),
        "buyer_intent": intent,
        "buyer_intent_confidence": round(intent_conf, 4),
        "purchase_signal_score": round(signal_score, 3),
        "latency_ms": int(resp.get("_latency_ms") or 0),
        "usage": resp.get("usage") or {},
    }


# ---------------------------------------------------------------------------
# Pillar 2: Multilingual Privacy/DPO, Non-Person & Chemical Contact Role Guard
# ---------------------------------------------------------------------------

def classify_contact_role(
    person_name: str,
    job_title: str,
    *,
    page_url: str = "",
    snippet: str = "",
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Classify a chemical-buyer contact's role & filter multilingual DPO/privacy/non-person noise."""
    host = urlparse(str(page_url or "")).netloc.lower().removeprefix("www.")
    cache_key = (
        " ".join(str(person_name or "").casefold().split()),
        " ".join(str(job_title or "").casefold().split()),
        host,
    )
    if use_cache and cache_key[0]:
        now_m = time.monotonic()
        with _LOCK:
            hit = _CONTACT_CACHE.get(cache_key)
            if hit and (now_m - hit[0]) < _CONTACT_CACHE_TTL_SEC:
                _CONTACT_CACHE.move_to_end(cache_key)
                _LAST_STATS["contact_cache_hits"] += 1
                return dict(hit[1])

    text = (
        f"Candidate name: {person_name or ''}\n"
        f"Job title / label: {job_title or ''}\n"
        f"Source URL: {page_url or ''}\n"
        f"Surrounding context:\n{snippet or ''}"
    )
    questions = {
        "role_bucket": {
            "type": "choice",
            "instructions": (
                "Classify this candidate contact's business function for B2B polymer-additive "
                "(antioxidants, UV absorbers, HALS, optical brighteners) chemical supplier outreach."
            ),
            "criteria": {
                "procurement_buyer": "Purchasing, procurement, raw-material buying, sourcing, supply chain, or import purchasing (any language, e.g., Einkauf, Achats, Acquisti, Compras, Inkoop, 구매).",
                "rd_technical_formulation": "R&D, formulation, polymer/coatings/plastics engineer, technical director, laboratory manager, or product development (any language, e.g., F&E, Technik, R&D).",
                "owner_ceo_md": "Founder, owner, CEO, Geschäftsführer, Geschäftsführung, Managing Director, General Manager, President, or legal representative.",
                "commercial_sales": "Sales, marketing, account management, or business development role.",
                "privacy_dpo_legal": "Data Protection Officer (DPO, Datenschutzbeauftragter, Délégué à la protection des données, Responsabile protezione dati, Delegado de Protección de Datos, Dataskyddsombud, Inspektor Ochrony Danych, Functionaris Gegevensbescherming), GDPR/privacy contact, or legal compliance officer.",
                "hr_finance_support": "HR, recruiting, accounting, billing, IT admin, webmaster, or generic customer support.",
                "not_a_person_or_unrelated": "Not a real individual person's name (page title, slogan, navigation menu, cookie control, legal term, company division or product name) or clearly unrelated to the company.",
            },
        },
        "is_privacy_or_legal_officer": {
            "type": "noul",
            "instructions": (
                "Is this contact listed primarily as a Data Protection Officer (DPO), GDPR/personal-data "
                "privacy policy contact, or legal compliance notice officer in any language?"
            ),
        },
        "is_decision_maker_or_buyer": {
            "type": "noul",
            "instructions": (
                "Is this person plausibly a purchasing, R&D/technical formulation, or executive "
                "decision-maker relevant to industrial chemical raw-material sourcing?"
            ),
        },
    }
    _inc("contact_calls", 1)
    resp = evaluate(text, questions, max_chars=2600, redact=True)
    if not resp:
        return None
    ans = resp["answers"]
    bucket, bucket_conf, _ = _choice_result(ans, "role_bucket")
    dpo_prob = _noul_prob(ans, "is_privacy_or_legal_officer")
    buyer_prob = _noul_prob(ans, "is_decision_maker_or_buyer")

    reject_privacy = dpo_prob >= 0.80 or (bucket == "privacy_dpo_legal" and bucket_conf >= 0.80)
    reject_nonperson = bucket == "not_a_person_or_unrelated" and bucket_conf >= 0.80
    reject_support = bucket == "hr_finance_support" and bucket_conf >= 0.85 and buyer_prob <= 0.15

    if reject_privacy:
        reject_reason = "privacy_dpo_legal"
        _inc("contact_rejected_dpo", 1)
    elif reject_nonperson:
        reject_reason = "not_a_person_or_unrelated"
        _inc("contact_rejected_nonperson", 1)
    elif reject_support:
        reject_reason = "hr_finance_support"
        _inc("contact_rejected_support", 1)
    else:
        reject_reason = None

    recommended_role_class = (
        _BUCKET_TO_ROLE_CLASS.get(bucket)
        if (not reject_reason and bucket_conf >= 0.80)
        else None
    )
    out = {
        "model": DEFAULT_MODEL,
        "role_bucket": bucket,
        "role_bucket_confidence": round(bucket_conf, 4),
        "is_privacy_or_legal_officer_prob": round(dpo_prob, 4),
        "is_decision_maker_or_buyer_prob": round(buyer_prob, 4),
        "reject_as_privacy_or_irrelevant": bool(reject_reason),
        "reject_reason": reject_reason,
        "recommended_role_class": recommended_role_class,
        "latency_ms": int(resp.get("_latency_ms") or 0),
        "usage": resp.get("usage") or {},
    }
    if use_cache and cache_key[0]:
        with _LOCK:
            _CONTACT_CACHE[cache_key] = (time.monotonic(), dict(out))
            _CONTACT_CACHE.move_to_end(cache_key)
            while len(_CONTACT_CACHE) > _CONTACT_CACHE_MAX:
                _CONTACT_CACHE.popitem(last=False)
    return out


# ---------------------------------------------------------------------------
# Pillar 3: Chemical Prospect Official Website Pre-Screening
# ---------------------------------------------------------------------------

def screen_prospect_website(
    company_name: str,
    domain: str,
    country: str,
    website_excerpt: str,
    *,
    seller_profile: str = "",
) -> dict[str, Any] | None:
    """Screen a candidate company's official website for Lanjing Chemical B2B buyer relevance."""
    default_seller = (
        "Qingdao Lanjing Chemical Co., Ltd., a China supplier of polymer and coatings additives: "
        "antioxidants (1010, 1076, 168, 626, B215, B225), UV absorbers (UV-326, 327, 328, 329, 531, 1130, 1577), "
        "HALS light stabilizers (622, 770, 944, 292, 783), optical brighteners (OB, OB-1), flame retardants, "
        "nucleating/clarifying agents, and polymer processing lubricants."
    )
    text = (
        f"Our supplier profile: {seller_profile or default_seller}\n\n"
        f"Candidate company: {company_name or ''}\n"
        f"Domain: {domain or ''}\n"
        f"Country: {country or ''}\n\n"
        f"Official website excerpt:\n{website_excerpt or ''}"
    )
    questions = {
        "buyer_relevance": {
            "type": "choice",
            "instructions": (
                "Based strictly on the official website excerpt, how relevant is this company as a B2B buyer "
                "of polymer additives (antioxidants, UV absorbers, HALS light stabilizers, optical brighteners, "
                "flame retardants, lubricants)?"
            ),
            "criteria": {
                "relevant_manufacturer_compounder": (
                    "Polymer compounder, color/additive masterbatch producer, PVC/wire-cable compounder, "
                    "agricultural/greenhouse/mulch film or sheet/pipe extruder that formulates with polymer additives, "
                    "polymer recycler/recompounder, or industrial coatings/inks/adhesives/sealants/PU/synthetic-fiber formulator. "
                    "Do NOT include pure downstream finished-part injection/blow molders, finished bottle/bag/pharma-packaging "
                    "converters without in-house compounding, or pure EPDM/SBR/HNBR rubber-only compounders."
                ),
                "relevant_chemical_distributor": (
                    "Industrial chemical or plastics-additives importer, distributor, or specialty chemical trader "
                    "supplying plastics, polymer, masterbatch, or coatings manufacturers."
                ),
                "supplier_or_competitor_factory": (
                    "Competing polymer-additive producer/exporter selling its own branded additives (e.g., flame retardants, "
                    "antioxidants, stabilizers), or a B2B marketplace/directory/media portal."
                ),
                "unrelated_nonbuyer": (
                    "Unrelated industry (IT/software, finance, real estate, food retail, freight/logistics, metal workshop, "
                    "plastics machinery/extruder/silo/conveyor/heating-element/paint-stripping equipment, acrylic-sheet retail shop), "
                    "OR pure downstream finished-part injection/blow molding or finished plastic-bag/bottle/pharma-packaging converter "
                    "buying ready-made resin/compounds without formulating single polymer additives, "
                    "OR pure EPDM/SBR/HNBR rubber-only compounder / rubber masterbatch maker."
                ),
                "uncertain": "Insufficient or ambiguous official website evidence to classify confidently.",
            },
        },
        "product_fit_score": {
            "type": "score",
            "instructions": (
                "Rate how strongly the company's evidenced manufacturing or distribution business consumes or distributes "
                "polymer additives (antioxidants, UV absorbers, HALS, optical brighteners, flame retardants, polymer lubricants)."
            ),
            "criteria": [
                "No polymer additive relevance (unrelated, machinery/silo/heating/retail, or pure EPDM/SBR rubber-only compounder)",
                "Weak/tangential relevance (pure downstream finished-part injection/blow molder or bag/bottle converter without in-house additive formulation)",
                "Clear downstream polymer compounding, masterbatch, PVC/cable/film extrusion, coatings/adhesives formulation, or chemical distribution fit",
                "Strong direct fit explicitly mentioning polymer compounding, masterbatch, weatherable coatings/plastics, UV stabilization, or chemical additives distribution",
            ],
        },
        "is_real_b2b_buyer": {
            "type": "noul",
            "instructions": (
                "Does the official website provide clear evidence that this company compounds/formulates plastics, masterbatch, "
                "PVC, wire/cable, agricultural film, coatings/adhesives, or distributes industrial chemical/polymer raw materials "
                "(excluding pure finished-part injection/blow molders, pure rubber-only compounders, and machinery makers)?"
            ),
        },
        "is_seo_keyword_stuffed_name": {
            "type": "noul",
            "instructions": "Does the candidate company name look like a scraped webpage SEO title rather than a clean company/brand name?",
        },
    }
    _inc("prospect_calls", 1)
    resp = evaluate(text, questions, max_chars=5200, redact=True)
    if not resp:
        return None
    ans = resp["answers"]
    rel, rel_conf, rel_probs = _choice_result(ans, "buyer_relevance")
    fit_score = _score_value(ans, "product_fit_score")
    real_buyer_prob = _noul_prob(ans, "is_real_b2b_buyer")
    seo_name_prob = _noul_prob(ans, "is_seo_keyword_stuffed_name")

    buyer_roles = ("relevant_manufacturer_compounder", "relevant_chemical_distributor")
    if rel_probs:
        buyer_total_prob = min(
            1.0,
            float(rel_probs.get("relevant_manufacturer_compounder", 0.0))
            + float(rel_probs.get("relevant_chemical_distributor", 0.0)),
        )
        competitor_prob = float(rel_probs.get("supplier_or_competitor_factory", 0.0))
    else:
        buyer_total_prob = rel_conf if rel in buyer_roles else 0.0
        competitor_prob = rel_conf if rel == "supplier_or_competitor_factory" else 0.0

    # V2 calibrated mapping:
    # - Combine both relevant buyer roles so hybrid compounder/distributors don't split probability.
    # - Enforce competitor_prob < 0.15 so peer additive factories fall through to the full AI Provider.
    # - Guarantee relevant_buyer >= 0.82 (_PROVIDER_TRIAGE_RELEVANT_MIN) and nonbuyer >= 0.88 (>= 0.86).
    if (
        rel in buyer_roles
        and buyer_total_prob >= 0.85
        and real_buyer_prob >= 0.82
        and fit_score >= 2.0
        and competitor_prob < 0.15
    ):
        mapped_decision = "relevant_buyer"
        mapped_conf = min(buyer_total_prob, real_buyer_prob)
        _inc("prospect_hit_relevant", 1)
    elif (
        rel in ("unrelated_nonbuyer", "supplier_or_competitor_factory")
        and rel_conf >= 0.88
        and real_buyer_prob <= 0.15
        and fit_score <= 0.8
    ):
        mapped_decision = "nonbuyer"
        mapped_conf = rel_conf
        _inc("prospect_hit_nonbuyer", 1)
    else:
        mapped_decision = "uncertain"
        mapped_conf = rel_conf
        _inc("prospect_fallthrough", 1)

    return {
        "model": DEFAULT_MODEL,
        "decision": mapped_decision,
        "confidence": round(mapped_conf, 4),
        "business_role": rel,
        "buyer_relevance": rel,
        "buyer_relevance_confidence": round(rel_conf, 4),
        "buyer_total_prob": round(buyer_total_prob, 4),
        "competitor_prob": round(competitor_prob, 4),
        "buyer_relevance_probs": {k: round(v, 4) for k, v in rel_probs.items()},
        "product_fit_score": round(fit_score, 3),
        "is_real_b2b_buyer_prob": round(real_buyer_prob, 4),
        "is_seo_keyword_stuffed_name": seo_name_prob >= 0.80,
        "is_seo_keyword_stuffed_name_prob": round(seo_name_prob, 4),
        "latency_ms": int(resp.get("_latency_ms") or 0),
        "usage": resp.get("usage") or {},
    }


# ---------------------------------------------------------------------------
# Pillar 4: Autonomous Commercial Review Adjudication (Research-Only Release)
# ---------------------------------------------------------------------------

def adjudicate_commercial_release(
    company_name: str,
    domain: str,
    country: str,
    website_excerpt: str,
    contact_summary: str,
    *,
    buyer_fit: str = "",
    triage_summary: str = "",
    seller_profile: str = "",
) -> dict[str, Any] | None:
    """Calibrated Google Decision 1 adjudication for post-promotion commercial review.

    Decides whether a category-evidenced promoted prospect should:
    - `approve_first_touch_draft`: release to `first_touch` so AI drafts an
      awaiting-approval email (NEVER auto-approves or auto-sends);
    - `reject_nonbuyer_or_competitor`: stop outreach as competitor/non-buyer;
    - `hold_insufficient_evidence`: stay held (fail-closed) when borderline.
    """
    default_seller = (
        "Qingdao Lanjing Chemical Co., Ltd., a China B2B supplier of polymer and coatings additives: "
        "antioxidants (AO-1010, AO-1076, AO-168, AO-626, B215, B225), UV absorbers (UV-326, 327, 328, 329, 531, 1130, 1577), "
        "HALS light stabilizers (622, 770, 944, 292, 783), optical brighteners (OB, OB-1), flame retardants, "
        "nucleating/clarifying agents, and polymer processing lubricants."
    )
    text = (
        f"Our supplier profile: {seller_profile or default_seller}\n\n"
        f"Promoted prospect company: {company_name or ''}\n"
        f"Domain: {domain or ''}\n"
        f"Country: {country or ''}\n"
        f"Buyer fit tag: {buyer_fit or 'unknown'}\n"
        f"Verified recipient channel: {contact_summary or 'none'}\n"
        f"Prior triage note: {triage_summary or 'none'}\n\n"
        f"Official website evidence:\n{website_excerpt or ''}"
    )
    questions = {
        "commercial_action": {
            "type": "choice",
            "instructions": (
                "Decide whether Qingdao Lanjing Chemical should proceed to prepare an awaiting-approval "
                "first-touch B2B sales email draft for this promoted company based strictly on the official "
                "website evidence and recipient channel."
            ),
            "criteria": {
                "approve_first_touch_draft": (
                    "Genuine downstream polymer/plastics/masterbatch/compound/film/extrusion/packaging/"
                    "pipe/cable/coatings/adhesives/rubber manufacturer OR industrial chemical/polymer "
                    "distributor whose business plausibly consumes or distributes polymer additives "
                    "(antioxidants, UV stabilizers, HALS, optical brighteners, flame retardants, lubricants) "
                    "with a legitimate non-sales company contact."
                ),
                "reject_nonbuyer_or_competitor": (
                    "Competing polymer-additive manufacturer/exporter selling its own branded antioxidants/"
                    "stabilizers/flame retardants, OR a pure B2B directory/marketplace, OR an unrelated "
                    "non-polymer/non-chemical business (IT, finance, retail reseller with zero manufacturing "
                    "or chemical distribution)."
                ),
                "hold_insufficient_evidence": (
                    "Evidence is too thin, ambiguous, garbled, or contradictory to confidently confirm "
                    "buyer relevance or identity."
                ),
            },
        },
        "is_genuine_additive_buyer": {
            "type": "noul",
            "instructions": (
                "Does the official website evidence clearly show that this company either manufactures "
                "polymer/plastics/packaging/coatings/rubber products OR distributes industrial polymer "
                "resins/chemicals/additives?"
            ),
        },
        "fit_and_contact_quality": {
            "type": "score",
            "instructions": (
                "Rate commercial outreach quality for Lanjing Chemical's polymer additives (0 to 3)."
            ),
            "criteria": [
                "Non-buyer, competing additive factory, directory, or unusable identity",
                "Weak or tangential fit (e.g. purely finished-goods retailer without manufacturing or chemical trade)",
                "Solid downstream plastics/film/packaging/extrusion/coatings manufacturer or resin/chemical distributor with valid contact",
                "Strong direct fit (masterbatch producer, polymer compounder, specialty polymer-additives distributor, or clear resin/additive portfolio)",
            ],
        },
        "is_competitor_or_irrelevant_reseller": {
            "type": "noul",
            "instructions": (
                "Is this company either a competing polymer-additive producer OR an irrelevant non-manufacturing "
                "retail/service business that would not buy polymer additives?"
            ),
        },
    }
    _inc("commercial_calls", 1)
    resp = evaluate(text, questions, max_chars=5200, redact=True)
    if not resp:
        return None
    ans = resp["answers"]
    action, action_conf, action_probs = _choice_result(ans, "commercial_action")
    buyer_prob = _noul_prob(ans, "is_genuine_additive_buyer")
    quality_score = _score_value(ans, "fit_and_contact_quality")
    competitor_prob = _noul_prob(ans, "is_competitor_or_irrelevant_reseller")

    if (
        action == "approve_first_touch_draft"
        and action_conf >= 0.80
        and buyer_prob >= 0.78
        and quality_score >= 2.0
        and competitor_prob <= 0.18
    ):
        decision = "approve_first_touch_draft"
        _inc("commercial_approved", 1)
    elif (
        action == "reject_nonbuyer_or_competitor"
        and action_conf >= 0.85
        and buyer_prob <= 0.20
        and quality_score <= 1.0
    ):
        decision = "reject_nonbuyer_or_competitor"
        _inc("commercial_rejected", 1)
    else:
        decision = "hold_insufficient_evidence"
        _inc("commercial_held", 1)

    return {
        "model": DEFAULT_MODEL,
        "decision": decision,
        "raw_action": action,
        "action_confidence": round(action_conf, 4),
        "action_probs": {k: round(v, 4) for k, v in action_probs.items()},
        "is_genuine_additive_buyer_prob": round(buyer_prob, 4),
        "fit_and_contact_quality_score": round(quality_score, 3),
        "is_competitor_or_irrelevant_reseller_prob": round(competitor_prob, 4),
        "latency_ms": int(resp.get("_latency_ms") or 0),
        "usage": resp.get("usage") or {},
    }
