"""Authoritative Qingdao Luoke business policy injected into all CRM AI provider calls.

This is deliberately separate from model prompts:
- skills define the professional workflow;
- CRM/product DB defines business facts;
- deterministic services retain scheduling/approval/send authority.
"""
from __future__ import annotations

import os
import re
from html import escape
from pathlib import Path
from typing import Any


# Fail-safe: keep the live Luoke sender/brand until the new Hostinger account is
# authenticated and CRM_OUTBOUND_BRAND is explicitly set to "lanjing".
PUBLIC_BRAND = os.environ.get("CRM_OUTBOUND_BRAND", "luoke").strip().lower()
if PUBLIC_BRAND not in {"luoke", "lanjing"}:
    raise ValueError("CRM_OUTBOUND_BRAND must be luoke or lanjing")
POLICY_VERSION = ("lanjing-brand-policy-v1-20261019" if PUBLIC_BRAND == "lanjing"
                  else "luoke-business-policy-v3-20261004")

_HOME = Path.home()
SKILL_PATHS = {
    "luoke_crm_maintain": str(_HOME / ".codex/skills/luoke-crm-maintain/SKILL.md"),
    "foreign_trade_expert": str(_HOME / ".codex/skills/foreign-trade-chemical-sales-expert/SKILL.md"),
    "chemical_technical_expert": str(_HOME / ".codex/skills/luoke-chemical-technical-expert/SKILL.md"),
    "contact_research": str(_HOME / ".codex/skills/chemical-b2b-contact-research/SKILL.md"),
    "tds_sds_branding": str(_HOME / ".codex/skills/luoke-tds-sds-branding/SKILL.md"),
}

COMPANY = {
    "legal_name": "Qingdao Luoke Chemical Co., Ltd.",
    "short_name": "Qingdao Luoke Chemical",
    "country": "China",
    "city": "Qingdao",
    "positioning": "China-based trading/sourcing supplier of polymer additives",
    "manufacturer_status": "not_a_factory_or_manufacturer",
    "sender_name": "Alex Li",
    "sender_email": "alexli@luokechem.com",
    "sender_tel": "+86 13153268158",
    "sender_whatsapp": "+86 13153268158",
    "website": "www.luokechem.com",
}

_LANJING_COMPANY = {
    "legal_name": "Qingdao Lanjing Chemical Co., Ltd.",
    "short_name": "Qingdao Lanjing Chemical",
    "country": "China",
    "city": "Qingdao",
    "positioning": "Specialist supplier of polymer additives",
    "manufacturer_status": "not_a_factory_or_manufacturer",
    "sender_name": "Alex Li",
    "sender_email": "alex@lanjingchemical.com",
    "sender_tel": "+86 13153268158",
    "sender_whatsapp": "+86 13153268158",
    "website": "www.lanjingchemical.com",
}
if PUBLIC_BRAND == "lanjing":
    COMPANY.update(_LANJING_COMPANY)


EMAIL_SIGNATURE_TEXT = """Alex Li | Qingdao Luoke Chemical Co., Ltd.
Email: alexli@luokechem.com
Tel: +86 13153268158 | Web: www.luokechem.com"""

EMAIL_SIGNATURE_HTML = """<table cellpadding="0" cellspacing="0" border="0" role="presentation"
       style="border-collapse:collapse;font-family:Arial,Helvetica,sans-serif;color:#222222;">
  <tr>
    <td style="vertical-align:middle;padding:0 16px 0 0;border-right:1px solid #d9e3e8;">
      <a href="https://luokechem.com/" style="text-decoration:none;">
        <img
          src="https://luokechem.com/template/default/images/brand/luoke-email-signature.png"
          width="180"
          height="38"
          alt="Luoke Chemical"
          style="display:block;width:180px;height:38px;border:0;outline:none;text-decoration:none;"
        >
      </a>
    </td>

    <td style="vertical-align:middle;padding:0 0 0 16px;font-size:14px;line-height:21px;">
      <div style="font-size:15px;font-weight:600;color:#1b2f44;">
        Alex Li | Qingdao Luoke Chemical Co., Ltd.
      </div>
      <div>
        Email:
        <a href="mailto:alexli@luokechem.com"
           style="color:#1689c9;text-decoration:none;">
          alexli@luokechem.com
        </a>
      </div>
      <div>
        Tel: +86 13153268158
        &nbsp;|&nbsp;
        Web:
        <a href="https://www.luokechem.com/"
           style="color:#1689c9;text-decoration:none;">
          www.luokechem.com
        </a>
      </div>
    </td>
  </tr>
</table>"""


# The SMTP client does not automatically include Hostinger Webmail signatures;
# CRM attaches one canonical signature to drafts and reviewed replies.
_LANJING_EMAIL_SIGNATURE_TEXT = """Alex Li | Qingdao Lanjing Chemical Co., Ltd.
Email: alex@lanjingchemical.com
Tel: +86 13153268158
Web: www.lanjingchemical.com"""

_LANJING_EMAIL_SIGNATURE_HTML = """<table cellpadding="0" cellspacing="0" border="0" role="presentation" bgcolor="#ffffff"
       style="border-collapse:collapse;font-family:Arial,Helvetica,sans-serif;color:#22334a;background-color:#ffffff !important;">
  <tr>
    <td bgcolor="#ffffff" style="vertical-align:middle;padding:8px 14px 8px 0;border-right:1px solid #d9e3e8;background-color:#ffffff !important;background-image:linear-gradient(#ffffff,#ffffff);">
      <a href="https://lanjingchemical.com/" style="text-decoration:none;">
        <img
          src="https://lanjingchemical.com/template/default/images/brand/lanjing-email-signature.png"
          width="184"
          height="58"
          alt="LANJING CHEMICAL"
          style="display:block;width:184px;height:58px;border:0;outline:none;text-decoration:none;"
        >
      </a>
    </td>
    <td style="vertical-align:middle;padding:0 0 0 14px;font-size:13px;line-height:20px;">
      <div style="font-size:14px;font-weight:600;color:#001D73;">
        Alex Li | Qingdao Lanjing Chemical Co., Ltd.
      </div>
      <div>Email:
        <a href="mailto:alex@lanjingchemical.com"
           style="color:#08769d;text-decoration:none;">alex@lanjingchemical.com</a>
      </div>
      <div>Tel: +86 13153268158</div>
      <div>Web:
        <a href="https://www.lanjingchemical.com/"
           style="color:#08769d;text-decoration:none;">www.lanjingchemical.com</a>
      </div>
    </td>
  </tr>
</table>"""

if PUBLIC_BRAND == "lanjing":
    EMAIL_SIGNATURE_TEXT = _LANJING_EMAIL_SIGNATURE_TEXT
    EMAIL_SIGNATURE_HTML = _LANJING_EMAIL_SIGNATURE_HTML


def strip_email_signature(value: Any, signature_text: str | None = None) -> str:
    """Remove an existing Luoke/standard closing block before appending the canonical signature."""
    text = str(value or "").strip()
    if not text:
        return ""
    # Reply builders and saved signature settings can supply a custom signature.
    # Strip an exact trailing match before falling back to known brand markers.
    custom = str(signature_text or "").strip()
    if custom:
        if text == custom:
            return ""
        suffix = "\n\n" + custom
        if text.endswith(suffix):
            return text[:-len(suffix)].rstrip()
    markers = (
        "Alex Li | Qingdao Luoke Chemical Co., Ltd.",
        "Alex Li | Qingdao Lanjing Chemical Co., Ltd.",
        "Best regards,",
        "Kind regards,",
        "Regards,",
        "Sincerely,",
    )
    cut = len(text)
    lower = text.lower()
    for marker in markers:
        marker_lower = marker.lower()
        if lower.startswith(marker_lower):
            cut = 0
            continue
        idx = lower.find("\n" + marker_lower)
        if idx >= 0:
            cut = min(cut, idx)
    return text[:cut].rstrip()


def _authored_body_preserving_closing(value: Any, signature_text: str | None = None) -> str:
    """Strip only a signature block, retaining an explicitly authored sign-off.

    The old generic stripper intentionally removes everything starting at
    'Best regards,'. That is useful when sanitizing AI text, but silently
    removed the salutation from HTML previews and from saved email edits.
    """
    text = str(value or "").strip()
    signature = str(signature_text if signature_text is not None else EMAIL_SIGNATURE_TEXT).strip()
    if signature and text == signature:
        return ""
    if signature and text.endswith("\n\n" + signature):
        return text[:-(len(signature) + 2)].rstrip()

    authored = strip_email_signature(text, signature)
    final_line = text.splitlines()[-1].strip() if text else ""
    if re.fullmatch(r"(?:Best regards|Kind regards|Regards|Sincerely),?", final_line, re.I):
        if not authored.rstrip().lower().endswith(final_line.lower()):
            return (authored.rstrip() + "\n\n" + final_line).strip()
    return authored


def outbound_authored_with_closing(value: Any, signature_text: str | None = None) -> str:
    """Give Lanjing outbound mail one consistent sign-off before its signature.

    The HTML preview, plain-text part, and SMTP MIME must all use this same
    normalization.  Never transform Luoke's read-only historical mail.
    """
    authored = _authored_body_preserving_closing(value, signature_text)
    if PUBLIC_BRAND != "lanjing" or not authored.strip():
        return authored
    # Handle already-authored sign-offs without doubling them after a draft
    # edit. Alternative endings are standardized for Lanjing outbound.
    authored = re.sub(
        r"(?im)(?:\n\s*)+(?:Best regards|Kind regards|Regards|Sincerely)\s*,?\s*$",
        "",
        authored,
    ).rstrip()
    return f"{authored}\n\nBest regards," if authored else ""


def ensure_email_signature(value: Any, signature_text: str | None = None) -> str:
    body = outbound_authored_with_closing(value, signature_text)
    signature = str(signature_text if signature_text is not None else EMAIL_SIGNATURE_TEXT).strip()
    return f"{body}\n\n{signature}" if body else signature


def ensure_email_html_signature(
    value: Any, signature_text: str | None = None, signature_html: str | None = None
) -> str:
    """Render a plain-text outbound body with the canonical HTML signature."""
    body = outbound_authored_with_closing(value, signature_text)
    body_html = "<br>".join(escape(line) for line in body.splitlines())
    html_signature = signature_html if signature_html is not None else EMAIL_SIGNATURE_HTML
    return ((body_html + "<br><br>") if body_html else "") + html_signature

USER_CONFIRMED_EXCEPTIONS = {
    "UV-1": {
        "cas": "57834-33-0",
        "description": "liquid formamidine UV absorber",
        "rule": "user-confirmed supply exception; verify exact specification/documents before quote/sample",
    },
    "THOP": {
        "cas": "80584-85-6",
        "description": "tetraphenyl dipropylene glycol diphosphite",
        "rule": "user-confirmed supply exception; verify exact specification/documents before quote/sample",
    },
    "HALS-783": {
        "cas": "",
        "description": "hindered amine light stabilizer",
        "rule": "user-confirmed supply exception; do not assume CAS, blend ratio, or exact third-party equivalence",
    },
    "AO-1035": {
        "cas": "",
        "description": "antioxidant 1035",
        "aliases": ["1035", "AO 1035"],
        "rule": "user-confirmed supply exception; Luoke can provide; verify exact specification/documents before quote/sample",
    },
}

SEND_POLICY = {
    "authority": "deterministic CRM scheduling code; provider must not invent or override send time",
    "timezone_basis": "customer local timezone with DST, converted to Asia/Shanghai for CRM",
    "workday": "customer local workday",
    "work_window": "normally 09:00-17:00 local; aim to send at least 1-2 hours before customer close",
    "email_default_target": "09:00 local when arranging in advance",
    "whatsapp_default_target": "10:30 local when arranging in advance",
    "same_day_rule": (
        "If the default target has passed but the customer is still in a suitable work window "
        "and spacing/value gates are satisfied, use the earliest safely executable same-day time; "
        "do not mechanically defer to the next day."
    ),
    "next_day_rule": "Only move to next workday when outside the suitable work window or other gates require it.",
    "cross_channel_spacing": "WhatsApp should not be earlier than 90 minutes after an email when both are used in sequence.",
    "approval_binding": "send time is part of the approved content hash; changing it invalidates approval",
}

APPROVAL_POLICY = {
    "email": (
        "Provider may draft only. CRM must create/modify email_outbox in awaiting_approval. "
        "Human approval of the exact content hash is required, followed by a separate explicit send-now or schedule action."
    ),
    "whatsapp": (
        "Provider may draft only. CRM must create whatsapp_outbox in awaiting_approval. "
        "Human approval of the exact recipient/message/send-time/mode hash is required, followed by a separate explicit plugin schedule/send action."
    ),
    "sent_evidence": {
        "email": "real Email MCP/SMTP result and Message-ID; draft/approved/scheduled is not sent",
        "whatsapp": "extension_status=sent or explicit user-confirmed real send; draft/approved/scheduled is not sent",
    },
}

OUTREACH_POLICY = {
    "language": "customer-facing Email/WhatsApp in concise professional English; internal analysis in Simplified Chinese",
    "china_positioning": f"naturally introduce {COMPANY['short_name']} through relevant polymer-additive supply or sourcing services; avoid repetitive trading-company labels or boilerplate",
    "first_touch_products": "normally 3-5 most relevant categories/grades, never dump the whole catalog",
    "followup_products": "normally no more than 3 and only when they add value",
    "gateway_rule": "approach a named contact directly with a relevant offer; only request a purchasing/formulation referral when it helps; general inbox is a last-resort route; never invent procurement responsibility",
    "evidence_rule": (
        "Do not claim the prospect uses/buys/imports a specific grade without direct evidence. "
        "Product/application fit is a recommendation hypothesis, not customer fact."
    ),
    "commercial_rule": (
        "Never invent price, MOQ, stock, lead time, certification, test result, capacity, customer case, "
        "product equivalence, sample promise, payment term, or current availability."
    ),
    "catalog_rule": (
        "Sellable pool is the complete current PRODUCT LIST imported into CRM products plus explicit user-confirmed exceptions. "
        "Prospect discovery keyword pool is not the sellable-product boundary."
    ),
}

CUSTOMER_COPY_POLICY = {
    "mandatory": True,
    "authority": (
        "Every real customer-facing Email/WhatsApp/LinkedIn draft must pass the "
        "foreign-trade expert judgment layer before it is written to an outbox."
    ),
    "prewrite_questions": [
        "What does the customer's latest message actually ask for?",
        "What should this reply resolve now, rather than defer unnecessarily?",
        "What would an experienced polymer-additives export salesperson do next?",
        "Which internal-process, duplicate, or low-value sentences should be removed?",
        "Which commercial or technical facts must stay exact and evidence-backed?",
    ],
    "writing_rules": [
        "Answer the customer's current request first; do not let an old task or internal workflow replace the customer's actual question.",
        "If the system can complete a lookup, quotation lookup, history check, document lookup, or thread verification internally, do it internally rather than asking the customer to wait or repeat information.",
        "Every customer-visible sentence must either answer, provide decision-useful facts, state a necessary condition, reduce next-step friction, define a practical next action, or close politely; otherwise remove it.",
        "Do not expose CRM state, AI reasoning, internal verification mechanics, internal pricing workflow, or self-explanations to the customer.",
        "Do not add MOQ, Packing, Product form, Validity, Sample, TDS/SDS/COA, payment terms, or other fields merely because a template contains them. Add only when asked, commercially necessary, or clearly decision-useful and verified.",
        "The result should read like an experienced chemical-trade salesperson who understands polymer-additives sourcing and process, not like a generic assistant or form letter.",
        "Concise is preferred only when it preserves all decision-critical information; effectiveness, professionalism, and low friction matter more than arbitrary brevity.",
    ],
    "quote_rules": [
        "When the customer clearly asks for quotation/price/offer, prepare the quotation itself; do not generate a placeholder reply such as 'I will check the price' when the system can prepare the draft now.",
        "Use the shared FOB quote calculator history as the primary historical-price source for CRM automatic quotation.",
        "Quote only the products requested in the current inquiry/thread; do not re-dump the full catalog or the entire first-touch list.",
        "If an exact product has no history price, leave the price blank for human completion but still prepare the quotation draft.",
        "Default quotation structure: greeting, one short inquiry acknowledgement, product/price lines, only necessary commercial conditions, one natural close, fixed signature.",
        "Do not automatically add Product form, MOQ, Packing, Validity, Sample, TDS/SDS/COA or similar extras unless the customer asked or the current deal requires them.",
    ],
}


TECHNICAL_TRIGGERS = (
    "product recommendation",
    "product matching",
    "substitution",
    "equivalence",
    "dosage",
    "performance",
    "formulation",
    "process",
    "failure troubleshooting",
    "polymer/application suitability",
    "technical claim",
)

_PRODUCT_PREFIX_RE = re.compile(
    r"\b(?:AO|UV|HALS|FR)[-\s][A-Z0-9]+(?:-[A-Z0-9]+)?\b", re.I
)
_EXPLICIT_PRODUCT_RE = re.compile(
    r"\b(?:KCB|FP-127|CEPPA|ADP|MCA|MPP|DBDPE|BDDP|BPS|THOP|"
    r"DOPO|HPCTP|TCPP|TDCPP|TPP|KSS|DMDPB|BEO|OB-1|INHIBITOR-701|ETOCRYLENE|"
    r"BR-SBS|PCTP|ZMBT|6PPD|TMQ)\b",
    re.I,
)
# Short uppercase chemical codes that collide with common English prose
# ("app", "seed", "Rd", "tbc" / "to be confirmed", "ob") are matched ONLY
# when strictly uppercase and adjacent to additive/polymer context.
_AMBIGUOUS_UPPER_PRODUCT_RE = re.compile(
    r"(?:(?:flame\s+retardant|retardant|antioxidant|brightener|grade|additive|chemical|cas|supply|offer|quote)\s+){1}"
    r"\b(APP|TBC|SEED|RD|OB)\b"
    r"|\b(APP|TBC|SEED|RD|OB)\b(?=\s*(?:flame\s+retardant|grade|powder|granule|antioxidant|brightener|cas))",
)
_MANUFACTURER_CLAIM_RE = re.compile(
    r"\b(?:we\s+(?:manufacture|produce)|we\s+are\s+(?:a\s+)?manufacturer|"
    r"our\s+(?:factory|manufacturing\s+plant|production\s+plant)|"
    r"luoke\s+(?:manufactures|produces)|manufactured\s+by\s+(?:us|luoke))\b",
    re.I,
)


def _aliases(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    return [x.strip() for x in re.split(r"[,，;；/]+", str(value or "")) if x.strip()]


def allowed_products(conn,*,repository=None) -> list[dict[str, Any]]:
    """Full sellable pool: CRM product catalog + explicit exceptions if absent."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    from approval_evidence_repository import EvidenceRepository
    for raw in (repository or EvidenceRepository(conn)).product_rows():
        row = dict(raw)
        code = str(row.get("code") or "").strip()
        if not code:
            continue
        row["aliases"] = _aliases(row.get("aliases"))
        rows.append(row)
        seen.add(code.upper())
    for code, meta in USER_CONFIRMED_EXCEPTIONS.items():
        if code.upper() in seen:
            continue
        rows.append({
            "code": code,
            "name": code,
            "cas": meta["cas"],
            "category": "",
            "applications": "",
            "aliases": list(meta.get("aliases") or []),
            "source": "用户确认例外",
        })
    return rows


_NUM_GRADE_RE = re.compile(r"^(HALS|UV|AO|FR|BP|LS)-?(\d{2,4}[A-Z]?)$", re.I)


def _product_index(products: list[dict[str, Any]]) -> dict[str, str]:
    idx: dict[str, str] = {}
    numeric_owners: dict[str, set[str]] = {}
    cross_family_candidates: list[tuple[str, str]] = []
    for row in products:
        code = str(row.get("code") or "").strip()
        if not code:
            continue
        canonical = code.upper()
        tokens = [code, str(row.get("name") or ""), *_aliases(row.get("aliases"))]
        name = str(row.get("name") or "")
        tokens.extend(re.findall(r"[A-Za-z]+-?\d+[A-Za-z0-9-]*", name))
        for token in tokens:
            raw = str(token or "").strip().upper()
            if not raw:
                continue
            normalized = re.sub(r"\s+", "-", raw)
            compact = re.sub(r"[\s-]+", "", raw)
            idx[normalized] = canonical
            if compact:
                idx.setdefault(compact, canonical)
            m = _NUM_GRADE_RE.match(normalized) or _NUM_GRADE_RE.match(compact)
            if m:
                prefix, suffix = m.group(1).upper(), m.group(2).upper()
                idx.setdefault(f"{prefix}-{suffix}", canonical)
                idx.setdefault(f"{prefix}{suffix}", canonical)
                if len(suffix) >= 3:
                    numeric_owners.setdefault(suffix, set()).add(canonical)
                # Buyers commonly write HALS grades as UV-770 / UV 770 / UV770 / LS-770.
                if prefix == "HALS":
                    for alt in ("UV", "LS"):
                        cross_family_candidates.append((f"{alt}-{suffix}", canonical))
                        cross_family_candidates.append((f"{alt}{suffix}", canonical))
    for alias_key, canonical in cross_family_candidates:
        idx.setdefault(alias_key, canonical)
    for num_suffix, owners in numeric_owners.items():
        if len(owners) == 1:
            idx.setdefault(num_suffix, next(iter(owners)))
    return idx


def resolve_product_code(token: str, index: dict[str, str]) -> str | None:
    """Flexibly resolve buyer shorthand like '-UV 770', 'UV 770', 'UV770', '770', 'AO-1010（颗粒）'."""
    raw = str(token or "").strip().lstrip("-•*·").strip()
    if not raw:
        return None
    cleaned = re.sub(
        r"\s*(?:[（(][^）)]+[）)]|\b(?:powder|granules?|pastilles?|flakes?|liquid|粉末|颗粒)\b)\s*$",
        "",
        raw,
        flags=re.I,
    ).strip()
    for candidate in (raw, cleaned):
        if not candidate:
            continue
        upper = candidate.upper()
        normalized = re.sub(r"\s+", "-", upper)
        compact = re.sub(r"[\s-]+", "", upper)
        for key in (upper, normalized, compact):
            hit = index.get(key)
            if hit:
                return hit
    return None


def product_mentions(text: str) -> list[str]:
    value = str(text or "")
    found = []
    for match in list(_PRODUCT_PREFIX_RE.finditer(value)) + list(_EXPLICIT_PRODUCT_RE.finditer(value)):
        token = re.sub(r"\s+", "-", match.group(0).strip().upper())
        # Prefix families (AO/UV/HALS/FR) are grade-like only when the suffix
        # contains a digit. This avoids ordinary prose such as "FR section" or
        # "FR portfolio" being misclassified as unknown product codes.
        if match.re is _PRODUCT_PREFIX_RE and not any(ch.isdigit() for ch in token.split("-", 1)[-1]):
            continue
        if token not in found:
            found.append(token)
    for match in _AMBIGUOUS_UPPER_PRODUCT_RE.finditer(value):
        token = (match.group(1) or match.group(2) or "").strip().upper()
        if token and token not in found:
            found.append(token)
    return found


def validate_customer_facing_text(
    text: str,
    *,
    task_allowed_products: list[dict[str, Any]],
    sellable_products: list[dict[str, Any]],
    allow_verified_personal_transition: bool = False,
) -> list[str]:
    """Deterministic business-identity and exact-product checks on model copy."""
    risks: list[str] = []
    value = str(text or "")
    if value and (_MANUFACTURER_CLAIM_RE.search(value) or re.search(
        r"\blanjing\s+(?:manufactures|produces)\b", value, re.I
    )):
        risks.append("supplier_manufacturer_claim")
    if PUBLIC_BRAND == "lanjing":
        # The verified historical Alex Li connection may be disclosed,
        # without allowing old Luoke sender details or manufacturer claims.
        # All OTHER Luoke mentions and every old email/domain remain blocked.
        if allow_verified_personal_transition and re.search(r"(?:\bLuoke\b|luokechem\.com|洛可化工)",value,re.I):
            import lanjing_personal_continuity as CONTINUITY
            if not CONTINUITY.permitted_transition_wording(value):
                risks.append("legacy_luoke_brand_in_lanjing_copy")
        elif (not allow_verified_personal_transition and
              re.search(r"(?:\bLuoke\b|\bluokechem\.com\b|洛可化工)", value, re.I)):
            risks.append("legacy_luoke_brand_in_lanjing_copy")
    full_idx = _product_index(sellable_products)
    # task_allowed_products is an AI RANKING SHORTLIST, never an exhaustive
    # license. Empty/weak research must not blacklist genuine Lanjing grades.
    # Trust the current live sellable catalog for supplier product identity.
    for token in product_mentions(value):
        canonical = resolve_product_code(token, full_idx)
        if not canonical:
            risks.append(f"unknown_product_in_customer_copy:{token}")
    return list(dict.fromkeys(risks))


def skill_status() -> dict[str, dict[str, Any]]:
    out = {}
    for key, raw in SKILL_PATHS.items():
        path = Path(raw)
        from postgres_writer_source_versions import pinned_source
        pinned,content=pinned_source(path)
        out[key] = {
            "path": raw,
            "readable": content is not None if pinned else path.is_file() and os.access(path, os.R_OK),
        }
    return out


def require_codex_skills(*, technical: bool = False) -> None:
    status = skill_status()
    required = ["luoke_crm_maintain", "foreign_trade_expert"]
    if technical:
        required.append("chemical_technical_expert")
    missing = [k for k in required if not status[k]["readable"]]
    if missing:
        raise RuntimeError("required Luoke Codex skill(s) unavailable: " + ", ".join(missing))


def provider_context(conn, *, technical: bool = False, repository=None) -> dict[str, Any]:
    products = allowed_products(conn,**({"repository":repository} if repository is not None else {}))
    exceptions = [
        {
            "code": p.get("code"),
            "cas": p.get("cas"),
            "source": p.get("source"),
            "rule": USER_CONFIRMED_EXCEPTIONS.get(str(p.get("code") or ""), {}).get("rule"),
        }
        for p in products
        if str(p.get("source") or "") == "用户确认例外"
    ]
    return {
        "policy_version": POLICY_VERSION,
        "company": dict(COMPANY),
        "public_brand": PUBLIC_BRAND,
        "legacy_customer_development": ({
            "uses_skill": SKILL_PATHS["luoke_crm_maintain"],
            "skill_reference": str(
                Path(SKILL_PATHS["luoke_crm_maintain"]).parent
                / "references/lanjing-legacy-knowledge-and-first-touch.md"
            ),
            "policy_version": "lanjing-first-touch-history-v1-20261019",
            "historical_company": "LUOKE",
            "active_company": "LANJING",
            "first_touch_status": "not_contacted",
            "rule": (
                "Look up Luoke customer facts/preferences in a READ-ONLY snapshot "
                "and use them for Lanjing NEW supplier introduction. Do not reuse "
                "Luoke commercial status, old emails, prices, or samples as Lanjing activity."
            ),
        } if PUBLIC_BRAND == "lanjing" else None),
        "sender_identity_rule": (
            "All customer-facing company names, email addresses, phone numbers, signatures, "
            "and websites must come from this company context; internal legacy Luoke skill "
            "names are not permission to use Luoke branding in Lanjing email."
            if PUBLIC_BRAND == "lanjing" else ""
        ),
        "expert_routing": {
            "main_skill": SKILL_PATHS["luoke_crm_maintain"],
            "foreign_trade_expert": SKILL_PATHS["foreign_trade_expert"],
            "chemical_technical_expert": SKILL_PATHS["chemical_technical_expert"],
            "contact_research": SKILL_PATHS["contact_research"],
            "tds_sds_branding": SKILL_PATHS["tds_sds_branding"],
            "required_sequence": [
                "reconstruct CRM facts and real communication evidence",
                "apply luoke-crm-maintain identity/channel/product/send gates",
                "foreign-trade expert decides stage, blocker, one commercial objective, value and next step",
                "apply mandatory customer_copy_policy sentence-by-sentence before any customer-facing copy",
                "chemical expert is required when product recommendation or technical judgment is involved",
                "draft customer-facing copy",
                "technical re-check if technical content exists",
                "CRM deterministic validation and human approval gate",
            ],
            "technical_expert_required_for_this_call": bool(technical),
            "skill_status": skill_status(),
        },
        "customer_copy_policy": dict(CUSTOMER_COPY_POLICY),
        "product_policy": {
            "sellable_product_count": len(products),
            "sellable_product_catalog": [{
                "code": p.get("code"),
                "name": p.get("name"),
                "cas": p.get("cas"),
                "category": p.get("category"),
                "source": p.get("source"),
            } for p in products],
            "user_confirmed_exceptions": exceptions,
            "rules": [
                OUTREACH_POLICY["catalog_rule"],
                "Same CAS does not prove same specification, carrier, blend ratio, performance, or drop-in replacement.",
                "The current sellable catalog, not task-specific allowed_products, determines whether we can say a grade is in our supply range. A blank shortlist is a research gap, not a ban. Prefer customer-relevant grades; buyer purchase/use and performance claims separately require their own evidence.",
                "Optical brighteners OB, OB-1, KCB and FP-127 are in the authorized Lanjing product scope (KCB/FP-127 explicitly added from the 2026 catalogue on 2026-10-29); recommend an exact grade only when task-specific product/application evidence supports it; verify commercial availability and documents before quoting or promising samples.",
                "AO-B215 = AO-168:AO-1010 = 2:1 and AO-B900 (historical CRM alias AO-900) = AO-168:AO-1076 = 4:1 per current Lanjing catalogue; batch COA remains batch-specific.",
            ],
        },
        "outreach_policy": dict(OUTREACH_POLICY),
        "send_policy": dict(SEND_POLICY),
        "approval_policy": dict(APPROVAL_POLICY),
        "provider_authority": {
            "may": [
                "analyze customer/business context",
                "rank evidence-supported product candidates",
                "draft Email/WhatsApp content",
                "recommend next-step wording",
            ],
            "must_not": [
                "approve",
                "schedule",
                "send",
                "override do-not-send",
                "override MX or WhatsApp registration checks",
                "change customer timezone",
                "invent send time",
                "invent unsupported commercial or technical facts",
            ],
        },
    }
