"""Evidence-led, bounded prospect research decisions (no database or send effects).

An AI researcher may suggest avenues, but the planner allocates a finite budget,
records evidence gaps and emits a deterministic internal next action. Evidence
must be tied to a readable original URL; a model assertion alone proves nothing.
"""
from __future__ import annotations

from urllib.parse import urlparse

VERSION = "evidence-led-research-v2"
DIMENSIONS = ("identity", "business", "category", "contact")
BUDGETS = {
    "simple": {"max_sources": 4, "max_search_rounds": 2},
    "normal": {"max_sources": 8, "max_search_rounds": 4},
    "complex": {"max_sources": 14, "max_search_rounds": 7},
}
NEXT_SOURCE = {
    "identity": ("official_about", "official_legal_footer", "business_registry"),
    "business": ("official_products", "official_applications", "industry_directory"),
    "category": ("official_product_detail", "official_application_case", "technical_catalogue"),
    "contact": ("official_contact", "official_team", "verified_trade_association"),
}


def _source_valid(row: dict) -> bool:
    url = str(row.get("source_url") or "").strip()
    excerpt = str(row.get("excerpt") or "").strip()
    try:
        parsed = urlparse(url)
        return (parsed.scheme == "https" and bool(parsed.hostname)
                and len(excerpt) >= 16 and not row.get("snippet_only")
                and not row.get("inaccessible"))
    except ValueError:
        return False


def plan(evidence: list[dict], *, searches_used: int = 0,
         blocked_sources: tuple[str, ...] = (),
         unresolved_conflicts=(), source_attempts: int = 0) -> dict:
    """Return a research strategy without making claims or external calls.

    Evidence rows carry dimension, source_url, excerpt and optionally
    corroborated=True. A verified contact is not a prerequisite to a useful
    internal commercial assessment. Stops are coverage- and budget-driven.
    """
    valid = [row for row in evidence if _source_valid(row)
             and row.get("dimension") in DIMENSIONS]
    covered = {row["dimension"] for row in valid}
    gaps = [dimension for dimension in DIMENSIONS if dimension not in covered]
    domains = {urlparse(str(row["source_url"])).hostname for row in valid}
    conflicts = bool(unresolved_conflicts) or any(bool(row.get("conflict")) for row in valid)
    if conflicts or len(domains) > 3:
        difficulty = "complex"
    elif not gaps and len(valid) <= 5:
        difficulty = "simple"
    else:
        difficulty = "normal"
    budget = BUDGETS[difficulty]
    sources_seen = len({str(row["source_url"]) for row in valid})
    sufficient = not conflicts and all(d in covered for d in ("identity", "business", "category"))
    consumed=max(sources_seen,max(0,int(source_attempts)))
    exhausted = (searches_used >= budget["max_search_rounds"]
                 or consumed >= budget["max_sources"])
    blocked = set(blocked_sources)
    next_sources = []
    for gap in gaps:
        next_sources.extend(s for s in NEXT_SOURCE[gap] if s not in blocked)
    if conflicts:
        next_sources.extend(s for s in ("official_legal_footer","business_registry","official_product_detail") if s not in blocked)
    if not gaps and not sufficient and not conflicts:
        next_sources = ["official_product_detail"]
    stop = sufficient or exhausted or not next_sources
    if sufficient:
        decision = "business_assessment_ready"
        next_action = ("形成有证据的客户业务判断与机会假设；如无已核验联系人，"
                       "继续核实官方渠道；未经审批不得外联")
    elif exhausted or not next_sources:
        decision = "needs_human_review"
        next_action = "研究预算已满但关键证据不足：提交人工复核和缺口清单，不得编造事实"
    else:
        decision = "research_more"
        next_action = "按缺口调查：" + "、".join(gaps) + "；原始来源需可打开并引用原文"
    return {
        "version": VERSION, "difficulty": difficulty, "budget": budget,
        "searches_used": searches_used, "sources_seen": sources_seen,
        "source_attempts_consumed":consumed,"remaining_sources":max(0,budget["max_sources"]-consumed),
        "evidence_accepted": len(valid), "evidence_rejected": len(evidence) - len(valid),
        "covered": sorted(covered), "gaps": gaps, "conflicts": conflicts,
        "stop": stop, "decision": decision,
        "next_sources": [] if stop else list(dict.fromkeys(next_sources)),
        "next_action": next_action, "outbound_authorized": False,
        "sku_purchase_proven": False,
    }
