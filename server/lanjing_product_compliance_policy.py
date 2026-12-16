"""Lanjing outbound product compliance guardrails (EU REACH SVHC & non-core rubber grades).

Single source of truth shared by:
- CRM approval & dispatch preflight (`lanjing_initial_outreach_service.approval_errors`)
- Cold-email auto-review helper (`scripts/cold_email_auto_review_helper.py`)
- Hunter Discover default product recommendations (`hunter_discover_ai_service.py`)

Rules (strictly Lanjing-scoped; never affects Ouyuan or other brands):
1. EU / EEA markets: NEVER proactively pitch Annex XIV / Stockholm Convention POPs
   banned grades (UV-328, UV-327, UV-350, DecaBDE) in cold outreach or outbound
   follow-up drafts. Per 2026-12-14 user confirmation, UV-326 and DBDPE are NOT
   hard-blocked for EU/EEA markets and may be pitched when relevant to the buyer's
   business. Verified inbound reply threads are exempt so sales can answer buyer
   replacement inquiries. Quoted historical reply blocks are stripped before scanning
   so old threads (e.g. quoting a prior email) do not false-positive.
2. All markets: NEVER proactively pitch non-core pure rubber antioxidants/accelerators
   (6PPD, TMQ, ZMBT, or RD in rubber/antioxidant context) in cold outreach or outbound
   follow-ups.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

EU_EEA_COUNTRIES: frozenset[str] = frozenset({
    # EU-27 (English, common aliases, ISO-2, Chinese)
    "austria", "at", "奥地利",
    "belgium", "be", "比利时",
    "bulgaria", "bg", "保加利亚",
    "croatia", "hr", "克罗地亚",
    "cyprus", "cy", "塞浦路斯",
    "czech republic", "czechia", "cz", "捷克", "捷克共和国",
    "denmark", "dk", "丹麦",
    "estonia", "ee", "爱沙尼亚",
    "finland", "fi", "芬兰",
    "france", "fr", "法国",
    "germany", "deutschland", "de", "德国",
    "greece", "gr", "希腊",
    "hungary", "hu", "匈牙利",
    "ireland", "ie", "爱尔兰",
    "italy", "italia", "it", "意大利",
    "latvia", "lv", "拉脱维亚",
    "lithuania", "lt", "立陶宛",
    "luxembourg", "lu", "卢森堡",
    "malta", "mt", "马耳他",
    "netherlands", "the netherlands", "holland", "nl", "荷兰",
    "poland", "pl", "波兰",
    "portugal", "pt", "葡萄牙",
    "romania", "ro", "罗马尼亚",
    "slovakia", "slovak republic", "sk", "斯洛伐克",
    "slovenia", "si", "斯洛文尼亚",
    "spain", "españa", "espana", "es", "西班牙",
    "sweden", "se", "瑞典",
    # EEA
    "norway", "no", "挪威",
    "iceland", "is", "冰岛",
    "liechtenstein", "li", "列支敦士登",
})

_ORIGINAL_MESSAGE_SPLIT_RE = re.compile(
    r"(?im)^\s*(?:-{3,}\s*original\s+message\s*-{3,}|_{5,}\s*$|from:\s+.+\n(?:sent|date):\s+.+|on\s+.{8,140}\bwrote:\s*$)"
)

_EU_SVHC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("UV-328", re.compile(r"(?i)\b(?:UV[\s-]?328|25973-55-1)\b")),
    ("UV-327", re.compile(r"(?i)\b(?:UV[\s-]?327|3864-99-1)\b")),
    ("UV-350", re.compile(r"(?i)\b(?:UV[\s-]?350|36437-37-3)\b")),
    ("DecaBDE", re.compile(r"(?i)\b(?:Deca[\s-]?BDE|1163-19-5)\b")),
)

_RUBBER_UNCONDITIONAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("6PPD", re.compile(r"(?i)\b(?:6PPD|793-24-8)\b")),
    ("ZMBT", re.compile(r"(?i)\b(?:ZMBT|155-04-4)\b")),
    ("TMQ", re.compile(r"(?i)\b(?:TMQ|26780-96-1)\b")),
)

_RUBBER_CONTEXT_RE = re.compile(r"(?i)\b(?:rubber|6PPD|TMQ|ZMBT|antioxidant|accelerator)\b|橡胶|防老剂|促进剂")
_RD_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9&/])\bRD\b(?![A-Za-z0-9&/])")

# Confirmed NO EU REACH coverage (owner-verified 2026-12-16):
# NEVER claim EU REACH coverage/registration/certificates for these grades in any outbound copy.
_NO_EU_REACH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CuI", re.compile(r"(?:\bCuI\b|(?i:\b(?:7681-65-4|copper\s*\(\s*i\s*\)\s*iodide|cuprous\s+iodide)\b))")),
    ("KBr", re.compile(r"(?:\bKBr\b|(?i:\b(?:7758-02-3|potassium\s+bromide)\b))")),
)
_AFFIRMATIVE_REACH_CLAIM_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:eu\s+)?reach\s+(?:covered|coverage(?:\s+is)?\s+(?:available|confirmed)|registered|compliant|certificates?\s+(?:are\s+)?available)\b"
    r"|\b(?:with|have|has|include[sd]?|offer(?:s|ing)?|provide(?:s|d)?|supply(?:ing)?)\s+(?:full\s+)?(?:eu\s+)?reach(?:\s+(?:coverage|registration|certificates?))?\b"
    r"|(?:具备|拥有|已注册|可提供)\s*(?:EU\s*)?REACH"
    r")"
)
_NEGATED_REACH_PREFIX_RE = re.compile(
    r"(?i)(?:\b(?:no|not|without|don'?t|do\s+not|does\s+not|doesn'?t|lack(?:s|ing)?|pending|unregistered|except)\s+(?:\w+\s+){0,3}|(?:暂?无|没有|未注册|不具备|无法提供)\s*)$"
)


def is_eu_eea_country(country: Any) -> bool:
    raw = str(country or "").strip()
    if not raw:
        return False
    norm = re.sub(r"\s+", " ", raw).casefold()
    if norm in EU_EEA_COUNTRIES:
        return True
    # Handle composite strings like "Romania (EU)" or "意大利 / Italy"
    for part in re.split(r"[,;/()（）|]+", norm):
        token = part.strip()
        if token in EU_EEA_COUNTRIES:
            return True
    return False


def strip_quoted_reply_sections(body_text: str | None) -> str:
    """Return only newly authored message text, stripping quoted prior emails."""
    text = str(body_text or "")
    if not text:
        return ""
    m = _ORIGINAL_MESSAGE_SPLIT_RE.search(text)
    if m:
        text = text[: m.start()]
    kept_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(kept_lines)


def find_eu_svhc_grades(text: str | None) -> list[str]:
    src = str(text or "")
    if not src.strip():
        return []
    found: list[str] = []
    for label, pat in _EU_SVHC_PATTERNS:
        if pat.search(src):
            found.append(label)
    return found


def find_noncore_rubber_grades(text: str | None) -> list[str]:
    src = str(text or "")
    if not src.strip():
        return []
    found: list[str] = []
    for label, pat in _RUBBER_UNCONDITIONAL_PATTERNS:
        if pat.search(src):
            found.append(label)
    if _RUBBER_CONTEXT_RE.search(src) and _RD_TOKEN_RE.search(src):
        found.append("RD")
    return found


def find_no_eu_reach_grades(text: str | None) -> list[str]:
    src = str(text or "")
    if not src.strip():
        return []
    found: list[str] = []
    for label, pat in _NO_EU_REACH_PATTERNS:
        if pat.search(src):
            found.append(label)
    return found


def find_false_eu_reach_claims(text: str | None) -> list[str]:
    """Return confirmed-non-REACH grades when copy affirmatively claims EU REACH coverage."""
    src = str(text or "")
    if not src.strip():
        return []
    grades = find_no_eu_reach_grades(src)
    if not grades:
        return []
    for m in _AFFIRMATIVE_REACH_CLAIM_RE.finditer(src):
        prefix = src[max(0, m.start() - 48): m.start()]
        if not _NEGATED_REACH_PREFIX_RE.search(prefix):
            return grades
    return []


def evaluate_cold_outreach_compliance(
    subject: str | None,
    body_text: str | None,
    *,
    country: str | None,
    is_verified_reply: bool = False,
) -> dict[str, Any]:
    """Evaluate newly authored outreach copy against Lanjing product compliance rules."""
    fresh_body = strip_quoted_reply_sections(body_text)
    combined = f"{subject or ''}\n{fresh_body}"
    false_reach = find_false_eu_reach_claims(combined)

    if is_verified_reply:
        errors: list[str] = []
        flags: list[str] = []
        if false_reach:
            grades_str = ", ".join(false_reach)
            flags.append(f"false_eu_reach_claim:{grades_str}")
            errors.append(
                f"正文涉及已确认无 EU REACH 覆盖的牌号（{grades_str}），严禁宣称具备 EU REACH 覆盖或可提供 REACH 证书；"
                "请如实说明无 EU REACH 覆盖或删除不实 REACH 承诺后再审批"
            )
        return {
            "eu_svhc": [],
            "rubber_noncore": [],
            "false_eu_reach": false_reach,
            "errors": errors,
            "flags": flags,
        }

    eu_svhc = find_eu_svhc_grades(combined) if is_eu_eea_country(country) else []
    rubber_noncore = find_noncore_rubber_grades(combined)

    errors = []
    flags = []
    if eu_svhc:
        grades_str = ", ".join(eu_svhc)
        flags.append(f"eu_svhc_prohibited_grade:{grades_str}")
        errors.append(
            f"欧盟/EEA 客户冷开发或跟进正文不得主动推荐 Annex XIV/POPs 禁限品规（{grades_str}）；"
            "请替换为欧盟合规替代牌号（如 UV-234/UV-329/UV-531 或无卤阻燃 ADP/MCA/APP）后再审批"
        )
    if rubber_noncore:
        grades_str = ", ".join(rubber_noncore)
        flags.append(f"noncore_rubber_antioxidant:{grades_str}")
        errors.append(
            f"冷开发或跟进正文包含非主力纯橡胶助剂牌号（{grades_str}）；"
            "澜晶主攻塑料助剂，禁止主动主推纯橡胶防老剂/促进剂，请改切塑料助剂牌号或作废"
        )
    if false_reach:
        grades_str = ", ".join(false_reach)
        flags.append(f"false_eu_reach_claim:{grades_str}")
        errors.append(
            f"正文涉及已确认无 EU REACH 覆盖的牌号（{grades_str}），严禁宣称具备 EU REACH 覆盖或可提供 REACH 证书；"
            "请删除不实 REACH 承诺或如实说明无 EU REACH 覆盖后再审批"
        )
    return {
        "eu_svhc": eu_svhc,
        "rubber_noncore": rubber_noncore,
        "false_eu_reach": false_reach,
        "errors": errors,
        "flags": flags,
    }


def approval_errors(
    row: dict[str, Any],
    customer: dict[str, Any] | None,
    *,
    is_verified_reply: bool = False,
) -> list[str]:
    country = (customer or {}).get("country") or row.get("customer_country")
    res = evaluate_cold_outreach_compliance(
        row.get("subject"),
        row.get("body_text"),
        country=country,
        is_verified_reply=is_verified_reply,
    )
    return list(res["errors"])


def filter_default_codes_for_countries(
    codes: Iterable[str],
    countries: Iterable[str] | None,
) -> list[str]:
    """Replace strictly banned EU Annex XIV/POPs defaults (e.g. UV-328 -> UV-234) for EU/EEA."""
    code_list = list(codes)
    if not countries or not any(is_eu_eea_country(c) for c in countries):
        return code_list
    out: list[str] = []
    for c in code_list:
        replacement = "UV-234" if find_eu_svhc_grades(c) else c
        if replacement not in out:
            out.append(replacement)
    return out
