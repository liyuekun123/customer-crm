"""CRM-driven Agent work queue.

Safe boundary:
- may research prospect contacts, accept high-confidence official contacts,
  promote only when promotion_guard.can_promote is true, verify email MX, and
  create ONE approval-gated first-touch draft;
- never approves, schedules, sends, retries, quotes, or overrides a promotion block.
"""
from __future__ import annotations

import contextvars
import datetime
import hashlib
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from zoneinfo import ZoneInfo

from db import IdGen, get_conn, now_str
import approval_budget_service as ABS
import prospect_inventory_v3 as INV
import customer_lifecycle_service as CLS
from importers import common as C
import emailcheck as EC
import email_outbox_service as EOS
import email_ai_provider as AIP
import notification_service as NS
import initial_outreach_ai as IOAI
import luoke_business_context as LBC
import opportunity_service as OPS
import prospect_promotion_service as PPS
import prospect_discovery_service as PDS
import qg03_development_readiness as QG03
import qg06_novelty_conversion as QG06
import prospect_research_continuity as RESEARCH_CONTINUITY
import qg08_ai_followup as QG08
import prospect_category_production as CATEGORY_PRODUCTION
import prospect_product_readiness_v3 as PRODUCT_V3
import prospect_first_touch_v3 as FIRST_V3
import prospect_identity_risk as IDENTITY_RISK
import outcome_stability_service as OUTCOME_STABILITY
import prospect_score_service as PSS
import prospect_website_research as PWR
import prospect_official_gateway_cache as OFFICIAL_GATEWAY_CACHE
import prospect_buyer_handoff as BUYER_HANDOFF
import prospect_whatsapp_lookup as PWL
import company_runtime_scope as CRS
import aq03_evidence_recovery_policy as AQ03
import router_discovery as RD
import services as SV
import task_gate_service as TGS
import task_gate_failure_service as TGF
import whatsapp_outbox_service as WOS

RELEVANT_ROLES = {"procurement", "supply_chain", "rd", "technical", "product", "management"}
_LOGGER = logging.getLogger(__name__)
_FT_EXC_LOCK = threading.Lock()
_FT_EXC_STATS: dict[str, Any] = {
    "count": 0,
    "by_type": {},
    "last_at": None,
    "last_customer_id": None,
    "last_error": None,
}
_FT_EXC_LAST_WARN_AT = 0.0


def first_touch_exception_stats() -> dict[str, Any]:
    with _FT_EXC_LOCK:
        return {
            "count": _FT_EXC_STATS["count"],
            "by_type": dict(_FT_EXC_STATS["by_type"]),
            "last_at": _FT_EXC_STATS["last_at"],
            "last_customer_id": _FT_EXC_STATS["last_customer_id"],
            "last_error": _FT_EXC_STATS["last_error"],
        }


def _record_first_touch_exception(
    *, customer_id: str, task_id: str, error_type: str, error_message: str
) -> None:
    global _FT_EXC_LAST_WARN_AT
    now = time.monotonic()
    should_warn = False
    with _FT_EXC_LOCK:
        _FT_EXC_STATS["count"] += 1
        _FT_EXC_STATS["by_type"][error_type] = int(_FT_EXC_STATS["by_type"].get(error_type) or 0) + 1
        _FT_EXC_STATS["last_at"] = now_str()
        _FT_EXC_STATS["last_customer_id"] = customer_id
        _FT_EXC_STATS["last_error"] = f"{error_type}: {error_message}"[:260]
        if now - _FT_EXC_LAST_WARN_AT >= 60.0:
            _FT_EXC_LAST_WARN_AT = now
            should_warn = True
    if should_warn:
        _LOGGER.warning(
            "first_touch IOAI.generate exception customer=%s task=%s %s: %s",
            customer_id,
            task_id,
            error_type,
            error_message,
            exc_info=True,
        )
AUTO_ACCEPT_MIN_CONFIDENCE = 0.75
AUTO_GATEWAY_MIN_CONFIDENCE = 0.55
ACTIVE_OUTBOX = {"draft", "awaiting_approval", "approved", "scheduled", "sending", "awaiting_confirmation", "failed"}
AUTO_BACKGROUND_ENABLED = str(os.getenv("CRM_AGENT_WORK_AUTO", "1")).strip().lower() not in {"0", "false", "off", "no"}
AUTO_INTERVAL_SECONDS = max(60, int(os.getenv("CRM_AGENT_WORK_INTERVAL_SECONDS", "600")))
AUTO_BATCH_LIMIT = max(1, min(20, int(os.getenv("CRM_AGENT_WORK_BATCH_LIMIT", "5"))))
SECOND_CONTACT_RESEARCH_COOLDOWN_HOURS = 6
AUTO_APPROVAL_CAP = ABS.TOTAL_CAP  # compatibility alias; unified system budget owns the cap
_PROCESS_LOCK = threading.Lock()


def _state(p: dict) -> str:
    # Base business state; review candidates are further split by _review_lane().
    status = str(p.get("discovery_status") or "")
    if status in {"promoted_to_crm", "rejected"}:
        return "processed"
    if status == "on_hold" and not p.get("review_due"):
        return "deferred"
    fit = str(p.get("buyer_fit") or "")
    valid = fit in {"target_buyer", "distributor_buyer"}
    # A merely likely/unknown country is still a qualification gap. It must
    # never reach recommended/gateway, even if score/contact summaries are stale.
    country_ok = str(p.get("country_validation_status") or "") == "confirmed"
    score = p.get("v2_score") or {}
    v2 = float(score.get("total_score") or 0)
    product = float(score.get("product_score") or 0)
    industry = float(score.get("industry_score") or 0)
    cs = p.get("contact_summary") or {}
    relevant = float(cs.get("accepted_relevant") or 0)
    gateway = float(cs.get("accepted_gateway") or 0)
    if valid and country_ok and relevant > 0 and v2 >= 45:
        return "recommended"
    if valid and country_ok and relevant == 0 and gateway > 0 and v2 >= 40 and product > 0 and industry > 0:
        return "gateway"
    if valid and country_ok and relevant == 0 and v2 >= 40 and product > 0 and industry > 0:
        return "contacts"
    return "review"


_IDENTITY_BAD_EXACT = {
    "antioxidants", "irganox 1010", "ao-168",
    "home", "about", "about us", "contact", "products",
}
_IDENTITY_BAD_PHRASES = (
    "manufacturer in", "supplier in", "manufacturers and suppliers",
    "antioxidant masterbatch manufacturer", "additive masterbatch manufacturing",
    "specialty chemical manufacturer", "global supplier of",
    "born and brought up", "hindered phenolic antioxidant",
)


def _needs_identity_repair(p: dict) -> bool:
    return IDENTITY_RISK.needs_repair(p.get("company_name"),p.get("domain"))


def _second_contact_research_cooling(p: dict, *, now=None) -> bool:
    """Do not spend a second same-site contact pass minutes after the first.

    Only eligible active prospects are affected. An independently fresh
    official source, once validated elsewhere, can override the waiting
    period; this function never resets attempts or revives an on_hold lead.
    """
    if (p.get("discovery_status") not in {"discovered","qualified"}
            or int(p.get("contact_research_attempts") or 0)!=1
            or not p.get("website")
            or p.get("fresh_official_evidence_since_research")):
        return False
    value=str(p.get("last_contact_research_at") or "")[:19]
    try:done=datetime.datetime.fromisoformat(value)
    except (ValueError,TypeError):return False
    now=now or datetime.datetime.now()
    return now < done+datetime.timedelta(hours=SECOND_CONTACT_RESEARCH_COOLDOWN_HOURS)


def _category_evidence_handoff(conn,p: dict, *, gate: dict | None = None) -> str | None:
    """Stop contact-search when an accepted same-domain channel already exists.

    With no grade proof, normal autonomous SKU promotion is forbidden. Route
    existing first-party category offerings for human review, and missing
    offerings to the CRM's bounded official product evidence service.
    Never invoke an external lookup here.
    """
    if (p.get("discovery_status") not in {"discovered","qualified"}
            or p.get("crm_customer_id")
            or p.get("buyer_fit") not in {"target_buyer","distributor_buyer"}
            or p.get("country_validation_status")!="confirmed"
            or _needs_identity_repair(p)):
        return None
    company_domain=p.get("domain") or p.get("website")
    if gate is None:
        gate=QG03.candidate(conn,p)
    if not gate["official_contacts"] or gate["explicit_grade_codes"]:
        return None
    official_categories,_=CATEGORY_PRODUCTION._evidence(
        conn,p["id"],CATEGORY_PRODUCTION._host(company_domain),
        include_downstream=True,
    )
    # Reuse the accepted first-party industry evidence; never burn further
    # AI research or website-fetch budget just to force an SKU.
    if official_categories:
        return "category_review"
    if PRODUCT_V3.original_pages(conn,p):
        context, evidence_hash = _provider_triage_context(conn,p["id"])
        if context.get("official_evidence") and not _cached_provider_triage(conn,p["id"],evidence_hash):
            return "review_triage"
    return "category_evidence_wait"


def _cached_official_channel_ids(conn,p: dict, *, gate: dict | None = None) -> list[str]:
    """Read-only eligibility for verifying *already fetched* official email.

    Never use this as permission to research, contact, promote or unhold.
    The executor rechecks all gates immediately before accepting a contact.
    """
    if (p.get("discovery_status") not in {"discovered","qualified"}
            or p.get("crm_customer_id")
            or p.get("buyer_fit") not in {"target_buyer","distributor_buyer"}
            or p.get("country_validation_status")!="confirmed"
            or _needs_identity_repair(p)):
        return []
    domain=QG03.host(p.get("domain") or p.get("website"))
    if not domain:return []
    # Existing generic gateways cannot starve newly proven named buyers.
    if gate is None:
        gate=QG03.candidate(conn,p)
    has_official_channel=bool(gate["official_contacts"])
    contacts=[dict(c) for c in conn.execute(
        """SELECT * FROM prospect_contacts WHERE candidate_id=?
           AND verification_status IN ('likely','verified','discovered')
           AND email IS NOT NULL AND TRIM(email)<>''
           ORDER BY confidence DESC,id LIMIT 16""",(p["id"],),
    )]
    return [
        c["id"] for c in contacts
        if str(c.get("source_url") or "").startswith("https://")
        and QG03.host(c["source_url"])==domain
        and str(c["email"]).lower().endswith("@"+domain)
        and str(c.get("source_type") or "").startswith("company_")
        and (not has_official_channel or BUYER_HANDOFF.evidence(conn,p,c))
        and (
            BUYER_HANDOFF.evidence(conn,p,c)
            or
            (_strict_auto_accept(c)
             and str(c["email"]).lower() in str(c.get("source_text") or "").lower())
            or (
                not _needs_identity_repair(p)
                and OFFICIAL_GATEWAY_CACHE.proof(
                    conn,p,c,allow_department_mailbox=True
                )
            )
        )
    ][:3]


def _review_lane(p: dict) -> str:
    # AQ-03B: a due date alone must not restart unchanged WA/website/provider
    # work. This policy only suppresses unsafe automatic processing; it never
    # authorizes contact, promotion, or outbound actions.
    recovery = p.get("aq03_recovery")
    if recovery and not recovery.get("automatic"):
        # Not-yet-due is ordinary quiet hold, not a human backlog item.
        return "deferred" if recovery.get("state") == "not_due" else "recovery_deferred"
    # Strictly recheck a named first-party person before the category wait;
    # this lane does not grant commercial or outbound permission.
    if (p.get("discovery_status") in {"discovered","qualified"}
            and p.get("cached_official_channel_ids")
            and (p.get("qg03_readiness") or {}).get("buyer_contact_handoff",{}).get(
                "cached_verified_named_contacts",0)):
        return "cached_channel_verification"
    # First-party, verified category/contacts use a different next action than
    # doing the same contact research again. Hold states cannot reach here.
    handoff=p.get("category_evidence_handoff")
    if handoff and p.get("discovery_status") in {"discovered","qualified"}:
        return handoff
    if (p.get("cached_official_channel_ids")
            and p.get("discovery_status") in {"discovered","qualified"}):
        return "cached_channel_verification"
    base = _state(p)
    attempts = int(p.get("contact_research_attempts") or 0)
    # This must precede gateway/recommended auto lanes. SEO page titles can
    # inherit an accepted generic email and a high fit score, but are not
    # legal companies permitted to receive an automatic development draft.
    if _needs_identity_repair(p):
        return "identity_repair"
    readiness_action=str(p.get("qg03_next_action") or "")
    active=str(p.get("discovery_status") or "") in {"discovered","qualified"}
    if active and readiness_action=="country_mismatch_review":
        return "country_mismatch_review"
    if active and readiness_action in {
        "country_verification_exhausted","buyer_role_verification_exhausted"
    }:
        return readiness_action
    contact_summary=p.get("contact_summary") or {}
    has_existing_channel=bool(
        int(contact_summary.get("accepted_relevant") or 0)>0
        or int(contact_summary.get("accepted_gateway") or 0)>0
    )
    # QG-03's formal qualification-contact metric is intentionally email/
    # category oriented. Preserve the existing guarded gateway lane when the
    # Agent has an accepted official phone/WhatsApp channel and exact-grade
    # proof; do not spend another website pass merely because that metric
    # doesn't count the phone-only gateway as a category contact.
    if (active and readiness_action=="find_official_contact"
            and base in {"recommended","gateway"}
            and p.get("qg03_exact_grade_preflight") and has_existing_channel):
        readiness_action="normal_promotion_guard_review"
    if active and readiness_action in {"verify_buyer_role","verify_country","find_official_contact"}:
        # QG-03 owns the qualification gap. Use the existing bounded official
        # site research lane to resolve it, without bypassing cooldown or budget.
        if readiness_action=="verify_buyer_role" and str(p.get("buyer_fit") or "") not in {
            "unknown","mixed_peer_buyer"
        }:
            return "review_triage"
        if attempts>=2:
            # R3: Candidates with explicit grade matches (or cached official pages)
            # whose buyer_fit is still unknown/mixed must enter review_triage once
            # for AI semantic verification instead of dead-ending forever.
            if readiness_action=="verify_buyer_role" and PRODUCT_V3.original_pages(conn,p):
                context, evidence_hash = _provider_triage_context(conn,p["id"])
                if context.get("official_evidence") and not _cached_provider_triage(conn,p["id"],evidence_hash):
                    return "review_triage"
            return {
                "verify_buyer_role":"buyer_role_verification_exhausted",
                "verify_country":"country_verification_exhausted",
                "find_official_contact":"review_triage",
            }[readiness_action]
        if _second_contact_research_cooling(p):
            return "research_cooldown"
        return "deep_research" if p.get("website") else "review_triage"
    if active and readiness_action=="contact_research_exhausted":
        return "review_triage"
    if base in {"recommended","gateway"} and p.get("qg03_exact_grade_preflight") is False:
        # Old generic "UV stabilizer" product matches must not trigger
        # autonomous CRM promotion or model-specific development drafts.
        return "category_review"
    # "contacts" used to loop forever because the base state ignored research
    # attempts. Two bounded website research passes are enough; unresolved
    # candidates now enter a separate no-outreach review-triage lane instead of
    # being dumped into a human backlog or re-fetching the same website forever.
    if base == "contacts" and attempts >= 2:
        return "review_triage"
    if base=="contacts" and _second_contact_research_cooling(p):
        return "research_cooldown"
    if base != "review":
        return base
    if _second_contact_research_cooling(p):
        return "research_cooldown"
    # First-party downstream prospects found by Discovery were being triaged
    # immediately whenever review_priority < 45, even with zero research
    # attempts. Give *new discovered* credible buyers ONE normal official-site
    # contact/application/country research pass before low-frequency triage.
    # On-hold/rejected prospects never enter here unless separately released
    # by AQ-03 guards; research attempts are not reset.
    if (
        str(p.get("discovery_status") or "") == "discovered"
        and p.get("website")
        and str(p.get("buyer_fit") or "") in {"target_buyer","distributor_buyer"}
        and str(p.get("country_validation_status") or "") != "mismatch"
        and attempts == 0
    ):
        return "deep_research"
    if (
        p.get("website")
        and int(p.get("review_priority") or 0) >= 45
        and str(p.get("buyer_fit") or "") in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}
        and str(p.get("country_validation_status") or "") != "mismatch"
        and attempts < 2
    ):
        return "deep_research"
    return "review_triage"


def _market_priority_rank(item: dict) -> int:
    import market_profile_policy as MARKET
    iso = MARKET.iso2(item.get("country") or item.get("target_country"))
    if iso in ("KR", "MY", "VN", "SG"):
        return 0
    if iso in MARKET.FOCUS_MARKETS:
        return 1
    if iso in MARKET.LOW_PRIORITY_MARKETS:
        return 3
    return 2


def _priority_key(item: dict) -> tuple:
    order = {"provider_retry": 0, "cached_channel_verification": 1,
             "recommended": 2, "gateway": 3, "contacts": 4,
             "deep_research": 5, "review_triage": 6}
    return (
        order.get(item.get("state"), 9),
        -int(item.get("qg08_priority") or 0),
        -RESEARCH_CONTINUITY.quality_priority(item),
        -QG06.research_priority(item),
        _market_priority_rank(item),
        -int(item.get("review_priority") or 0),
        -float((item.get("v2_score") or {}).get("total_score") or 0),
        str(item.get("company_name") or ""),
    )


def _prospect_items(candidate_ids=None) -> list[dict]:
    # RD.list_prospects clamps limit to 300. Read active/held IDs in chunks.
    conn=get_conn()
    try:
        rows=INV._rows(conn)
        _,duplicates=INV.canonical(conn,rows)
        wanted=set(candidate_ids) if candidate_ids is not None else None
        selected=[p["id"] for p in rows if (wanted is None or p["id"] in wanted) and p["discovery_status"] in {"discovered","qualified","on_hold"}
                  and not p.get("crm_customer_id") and p.get("origin") not in {"ds04_pilot","lookalike_pilot"} and p["id"] not in duplicates]
    finally:
        conn.close()
    items=[]
    for offset in range(0,len(selected),200):
        items.extend((RD.list_prospects(ids=",".join(selected[offset:offset+200]),limit=200,compact=1) or {}).get("items") or [])
    # DS-04 is an explicit source-quality pilot. Keep its candidates visible in
    # Discovery, but do not let the general Agent auto-promote or prepare first
    # touch while pilot quality is being measured.
    conn = get_conn()
    try:
        pilot_ids = {
            str(r["id"]) for r in conn.execute(
                """SELECT pc.id
                   FROM prospect_candidates pc
                   JOIN discovery_runs dr ON dr.id=pc.discovery_run_id
                   WHERE dr.created_by IN ('ds04_pilot','lookalike_pilot')"""
            )
        }
    finally:
        conn.close()
    items = [p for p in items if str(p.get("id") or "") not in pilot_ids]
    # Evaluate freshness against *official* newly added evidence only.
    # Search snippets/HQ03 derived P1 do not qualify as new independent facts.
    conn = get_conn()
    try:
        all_cids = [str(p.get("id") or "") for p in items if str(p.get("id") or "")]
        contacts_by_cid: dict[str, list[dict]] = {}
        for off in range(0, len(all_cids), 200):
            chunk = all_cids[off:off + 200]
            ph = ",".join("?" * len(chunk))
            for r in conn.execute(f"SELECT * FROM prospect_contacts WHERE candidate_id IN ({ph})", chunk):
                d = dict(r)
                contacts_by_cid.setdefault(str(d.get("candidate_id") or ""), []).append(d)
        retry_cids = [
            str(p.get("id") or "") for p in items
            if str(p.get("discovery_status") or "") == "on_hold"
            and str(p.get("contact_research_outcome") or "") == "provider_retry"
            and str(p.get("id") or "")
        ]
        provider_retries_by_cid: dict[str, int] = {}
        for off in range(0, len(retry_cids), 200):
            chunk = retry_cids[off:off + 200]
            ph = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"""SELECT entity_id, COUNT(*) AS n FROM change_log
                    WHERE entity='prospect_candidates' AND entity_id IN ({ph})
                      AND actor='agent_review_triage'
                      AND field='next_contact_review_at'
                    GROUP BY entity_id""",
                chunk,
            ):
                provider_retries_by_cid[str(r["entity_id"] or "")] = int(r["n"] or 0)
        for p in items:
            cid = str(p.get("id") or "")
            p_contacts = contacts_by_cid.get(cid, [])
            active_status = str(p.get("discovery_status") or "") in {"discovered","qualified"}
            readiness = QG03.candidate(conn,p,preloaded_contacts=p_contacts) if active_status else None
            if readiness is not None:
                p["qg03_readiness"]=readiness
                p["qg03_next_action"]=readiness["next_action"]
                p["qg03_exact_grade_preflight"]=bool(readiness["explicit_grade_codes"])
            # Pure read-model handoff; does not search or mutate a prospect.
            p["category_evidence_handoff"]=_category_evidence_handoff(conn,p,gate=readiness)
            p["cached_official_channel_ids"]=_cached_official_channel_ids(conn,p,gate=readiness)
            if (not active_status
                    or int(p.get("contact_research_attempts") or 0)!=1
                    or not p.get("last_contact_research_at")):
                continue
            last=str(p["last_contact_research_at"])
            host=QG03.host(p.get("domain") or p.get("website"))
            pages=conn.execute(
                """SELECT source_url,raw_text,evidence_type FROM prospect_evidence
                   WHERE candidate_id=? AND created_at>?
                     AND evidence_type IN ('website_page','official_product')
                   ORDER BY created_at DESC LIMIT 12""",(p["id"],last),
            ).fetchall()
            p["fresh_official_evidence_since_research"]=any(
                QG03.host(x["source_url"])==host
                and len(str(x["raw_text"] or "").strip())>=100
                and not str(x["raw_text"] or "").lstrip().startswith(("{","["))
                and not conn.execute(
                    """SELECT 1 FROM prospect_evidence
                       WHERE candidate_id=? AND evidence_type=? AND raw_text=?
                         AND created_at<=? LIMIT 1""",
                    (p["id"],x["evidence_type"],x["raw_text"],last),
                ).fetchone()
                for x in pages
            )
        for p in items:
            cid = str(p.get("id") or "")
            p["inventory_material"]=INV.material(conn,p,preloaded_contacts=contacts_by_cid.get(cid, []))
        for p in items:
            if str(p.get("discovery_status") or "") != "on_hold":
                continue
            cid = str(p.get("id") or "")
            official_contact = any(
                c.get("verification_status") == "accepted"
                and str(c.get("email") or "").strip()
                and str(c.get("source_type") or "").startswith("company_")
                and int(c.get("is_gateway") or 0) == 1
                for c in contacts_by_cid.get(cid, [])
            )
            provider_retries = (
                provider_retries_by_cid.get(cid, 0)
                if str(p.get("contact_research_outcome") or "") == "provider_retry"
                else 0
            )
            # Unknown legacy holds cannot be released simply by a due date.
            changed=bool(p["inventory_material"]["new_material"])
            if not str(p.get("contact_research_outcome") or "").strip():
                p["aq03_recovery"]={"automatic":False,"state":"await_new_evidence","reason":"hold reason missing; review without automatic research"}
                continue
            p["aq03_recovery"] = AQ03.recovery_decision(
                p, accepted_official_email=official_contact,
                new_evidence=changed, provider_retries=provider_retries,
                wa_ready=CRS.whatsapp_transport_ready() if CRS.active_company()=="LANJING" else False,
            )
            if p["aq03_recovery"].get("automatic") and not changed and p.get("contact_research_outcome") not in {"provider_retry","wa_lookup_retry","wa_lookup_pending"}:
                p["aq03_recovery"]={"automatic":False,"state":"await_new_evidence","reason":"held evidence has not changed"}
    finally:
        conn.close()
    for p in items:
        p["agent_state"] = _review_lane(p)
    # AI only adjusts internal research routing; normal eligibility, attempts,
    # category-grade promotion and actual outbound gates are unchanged.
    conn=get_conn()
    try:
        QG08.plan(conn,items)
        attempted=INV.previous_attempts(conn)
        for p in items:
            item={"source_ref":p["id"],"state":p["agent_state"],"inventory_fingerprint":p["inventory_material"]["fingerprint"]}
            if p.get("contact_research_outcome")!="provider_retry" and INV.unchanged_exhausted(attempted,item):
                p["agent_state"]="recovery_deferred"
                p["aq03_recovery"]={"automatic":False,"state":"await_new_evidence","reason":"identical bounded action exhausted; no material change"}
    finally:
        conn.close()
    return items


def _approval_counts(conn) -> dict:
    return dict(ABS.snapshot(conn)["counts"])


def _attention_count(conn) -> int:
    email = conn.execute(
        """SELECT COUNT(*) FROM email_outbox
           WHERE needs_attention=1 OR status='failed'"""
    ).fetchone()[0]
    wa = conn.execute(
        """SELECT COUNT(*) FROM whatsapp_outbox
           WHERE needs_attention=1 OR status IN ('failed','awaiting_confirmation')"""
    ).fetchone()[0]
    p1 = conn.execute(
        """SELECT COUNT(*) FROM tasks
           WHERE status='open' AND note LIKE '%p1_risk_code=%'"""
    ).fetchone()[0]
    return int(email) + int(wa) + int(p1)


def queue_snapshot(limit: int = 100) -> dict:
    prospects = _prospect_items()
    auto = []
    human = []
    review_backlog = []
    system_wait = []
    for p in prospects:
        state = p["agent_state"]
        row = {
            "kind": "prospect",
            "source_ref": p.get("id"),
            "inventory_fingerprint":(p.get("inventory_material") or {}).get("fingerprint"),
            "company_name": p.get("company_name"),
            "country": p.get("country"),
            "state": state,
            "review_priority": p.get("review_priority"),
            "v2_score": p.get("v2_score") or {},
            "contact_summary": p.get("contact_summary") or {},
            "contact_research_attempts": p.get("contact_research_attempts"),
            "qg03_next_action":p.get("qg03_next_action"),
            "qg03_official_pages":(p.get("qg03_readiness") or {}).get("official_pages",0),
            "qg03_identity_verified":bool((p.get("qg03_readiness") or {}).get("identity_verified")),
            "buyer_fit": p.get("buyer_fit"),
            "buyer_fit_signals": p.get("buyer_fit_signals") or [],
            "evidence_types": p.get("evidence_types") or [],
            "country_validation_status": p.get("country_validation_status"),
            "website": p.get("website"),
            "domain": p.get("domain"),
            "qg08_priority":(p.get("qg08_followup") or {}).get("priority",0),
            "qg08_research_only":bool((p.get("qg08_followup") or {}).get("research_only")),
            "qg08_evidence_hash":(p.get("qg08_followup") or {}).get("evidence_hash"),
            "qg08_next_action":(p.get("qg08_followup") or {}).get("next_action"),
        }
        if state in {"recommended", "gateway", "contacts", "deep_research",
                     "review_triage","cached_channel_verification"}:
            row["next_action"] = {
                "cached_channel_verification":"核验CRM已保存的官网同域商务邮箱；不重新访问网站、不增加研究次数",
                "recommended": "加入 CRM，并准备首触达待审批草稿",
                "gateway": "加入 CRM，并准备转介待审批草稿",
                "contacts": "研究官网联系人 / WA 状态，能明确则继续推进",
                "deep_research": "复核官网买家属性/国家证据并继续挖联系人、WA；达标后自动升级",
                "review_triage": "自动收敛研究积压：过滤非目标、核验官方WA入口、Provider复核或转低频，不外联",
            }[state]
            if row.get("qg08_next_action"):
                row["next_action"]=row["qg08_next_action"]
            if state=="deep_research" and row.get("qg03_next_action")=="verify_country":
                row["next_action"]=(
                    "优先核验目标国家/官网主体所在地，并在同一次有界研究中核对官方联系人；"
                    "国家未确认前禁止晋升或创建首触达邮件"
                )
            elif state=="deep_research" and row.get("qg03_next_action")=="verify_buyer_role":
                row["next_action"]=(
                    "优先核验企业真实业务属性与买家角色，并复用本次官网证据；"
                    "证据不足不得推断具体牌号采购"
                )
            elif state=="deep_research" and row.get("qg03_next_action")=="find_official_contact":
                row["next_action"]=(
                    "在现有研究预算内寻找官网同域商务/采购联系人；"
                    "第三方邮箱或搜索摘要不算官方联系人"
                )
            elif state=="review_triage" and row.get("qg03_next_action")=="contact_research_exhausted":
                row["next_action"]=(
                    "官网研究已达到两次上限；本轮只做不外联的状态收敛，"
                    "不得重复抓取官网或重置研究预算"
                )
            auto.append(row)
        elif state == "recovery_deferred":
            row["kind"] = "prospect_recovery_deferred"
            row["recovery"] = p.get("aq03_recovery") or {}
            row["next_action"] = (
                "AQ-03B 有界恢复：当前无新增独立证据或通道未就绪；"
                "仅保留人工核验入口，禁止反复自动研究"
            )
            review_backlog.append(row)
        elif state == "identity_repair":
            row["kind"] = "prospect_identity_repair"
            row["next_action"] = "公司名疑似 SEO/产品标题，先确认真实公司主体后再挖联系人"
            review_backlog.append(row)
        elif state in {"country_verification_exhausted","buyer_role_verification_exhausted",
                       "country_mismatch_review"}:
            row["kind"]="prospect_qualification_evidence_blocked"
            row["next_action"]=({
                "country_verification_exhausted":
                    "国家仍未核实且官网研究次数已用尽；禁止自动晋升、重复抓取或重置预算，需基于新增独立证据再评估",
                "buyer_role_verification_exhausted":
                    "买家角色仍未核实且官网研究次数已用尽；禁止自动晋升或重复研究，等待新增独立证据或人工复核",
                "country_mismatch_review":
                    "官网证据与目标国家冲突；停止自动研究和晋升，需先核实企业主体/目标市场，不自动改写国家",
            })[state]
            review_backlog.append(row)
        elif state == "category_review":
            row["kind"] = "prospect_category_commercial_review"
            row["next_action"] = (
                "官网通用联系人已发现，但旧产品匹配仅证明应用/品类关联；"
                "需人工判断类别开发资格或补齐具体牌号官网证据。"
                "禁止自动晋升、创建产品型号开发邮件"
            )
            if row.get("qg08_next_action"):
                row["next_action"]=row["qg08_next_action"]
            review_backlog.append(row)
        elif state in {"research_cooldown","category_evidence_wait"}:
            row["kind"]="prospect_autonomous_wait"
            row["next_action"]=(
                "官网联系人研究冷却6小时；有新的独立官网证据可提前恢复"
                if state=="research_cooldown" else
                "官网业务联系渠道已核验；由后台官方类别证据服务按每周期1家、每日3家、"
                "每家30天最多检查2个新URL的限额补证；结果只进入人工类别审核，不自动晋升或外联"
            )
            system_wait.append(row)
        elif state == "review":
            row["kind"] = "prospect_review"
            row["next_action"] = "已达自动深挖上限或证据不足；保留人工复核"
            if row.get("qg08_next_action"):
                row["next_action"]=row["qg08_next_action"]
            review_backlog.append(row)

    auto.sort(key=lambda x: _priority_key({
        "state": x["state"],
        "review_priority": x.get("review_priority"),
        "v2_score": x.get("v2_score"),
        "company_name": x.get("company_name"),
        "contact_research_attempts": x.get("contact_research_attempts"),
        "buyer_fit": x.get("buyer_fit"),
        "country_validation_status": x.get("country_validation_status"),
        "website": x.get("website"),
        "domain": x.get("domain"),
        "qg08_priority":x.get("qg08_priority"),
    }))

    conn = get_conn()
    try:
        provider_wait_rows = [
            dict(r) for r in conn.execute(
                """SELECT t.id,t.customer_id,t.opportunity_id,t.action,t.due_date,t.note,c.name customer_name
                   FROM tasks t JOIN customers c ON c.id=t.customer_id
                   WHERE t.status='open' AND t.kind='waiting'
                     AND t.note LIKE '%agent_source=prospect:%:initial-provider-wait%'
                     AND t.note LIKE '%provider_retryable=1%'
                     AND (t.due_date IS NULL OR t.due_date<=?)
                   ORDER BY t.created_at,t.id LIMIT 50""",
                (now_str(),),
            )
        ]
        for r in provider_wait_rows:
            if AIP.quota_wait_state("generate_initial_outreach_v1"):break
            note = str(r.get("note") or "")
            opportunity_context = OPS.task_opportunity_context(
                conn, r.get("opportunity_id"), customer_id=r.get("customer_id")
            )
            gate = TGS.current_gate(conn, r["id"])
            recovery = TGS.recovery_state(gate) if gate else None
            if recovery and recovery.get("state") == "exhausted":
                human.insert(0, {
                    "kind": "provider_retry_exhausted",
                    "source_ref": r["id"],
                    "task_id": r["id"],
                    "customer_id": r["customer_id"],
                    "company_name": r["customer_name"],
                    "state": "human_review",
                    "gate": gate,
                    "next_action": "Provider Gate 已完成最多 3 次恢复检查；停止后台重试，需人工决定是否继续。",
                    "opportunity_context": opportunity_context,
                })
                continue
            if recovery and not recovery.get("due"):
                continue
            source_match = re.search(
                r"(?m)^agent_source=prospect:([^:\s]+):initial-provider-wait\s*$", note
            )
            if not source_match:
                continue
            candidate_id = source_match.group(1)
            prospect = conn.execute(
                """SELECT id,country,total_score,review_priority,crm_customer_id
                   FROM prospect_candidates WHERE id=?""",
                (candidate_id,),
            ).fetchone()
            if not prospect or prospect["crm_customer_id"] != r["customer_id"]:
                continue
            state_match = re.search(
                r"(?m)^agent_initial_state=(recommended|gateway)\s*$", note
            )
            auto.append({
                "kind": "provider_retry",
                "source_ref": candidate_id,
                "task_id": r["id"],
                "customer_id": r["customer_id"],
                "company_name": r["customer_name"],
                "country": prospect["country"],
                "state": "provider_retry",
                "retry_state": state_match.group(1) if state_match else None,
                "review_priority": prospect["review_priority"],
                "v2_score": {"total_score": prospect["total_score"]},
                "contact_summary": {},
                "gate": gate,
                "gate_recovery": recovery,
                "opportunity_context": opportunity_context,
                "next_action": "重新请求真实 AI Provider 首触达结果；失败继续等待，不生成替代草稿",
            })
        reply_rows = [
            dict(r) for r in conn.execute(
                """SELECT t.id,t.customer_id,t.opportunity_id,t.action,t.due_date,c.name customer_name
                   FROM tasks t JOIN customers c ON c.id=t.customer_id
                   WHERE t.status='open' AND t.action LIKE '【客户新回复待处理】%'
                   ORDER BY t.created_at,t.id LIMIT 50"""
            )
        ]
        for r in reply_rows:
            opportunity_context = OPS.task_opportunity_context(
                conn, r.get("opportunity_id"), customer_id=r.get("customer_id")
            )
            human.insert(0, {
                "kind": "reply_review",
                "source_ref": r["id"],
                "customer_id": r["customer_id"],
                "company_name": r["customer_name"],
                "state": "human_review",
                "next_action": "真实客户回复需要处理；可用现有回复辅助，但不自动发送",
                "opportunity_context": opportunity_context,
            })
        blocked_rows = [
            dict(r) for r in conn.execute(
                """SELECT t.id,t.customer_id,t.opportunity_id,t.action,t.due_date,t.note,c.name customer_name
                   FROM tasks t JOIN customers c ON c.id=t.customer_id
                   WHERE t.status='open'
                     AND t.note LIKE '%agent_source=prospect:%:initial-blocked%'
                   ORDER BY t.created_at,t.id LIMIT 50"""
            )
        ]
        for r in blocked_rows:
            gate = TGS.current_gate(conn, r["id"])
            recovery_state = str(((gate or {}).get("recovery") or {}).get("state") or "")
            if gate and recovery_state in {"scheduled", "due"}:
                # Gate Recovery owns this until bounded automatic attempts are exhausted.
                continue
            reason = ""
            opportunity_context = OPS.task_opportunity_context(
                conn, r.get("opportunity_id"), customer_id=r.get("customer_id")
            )
            for line in str(r.get("note") or "").splitlines():
                if line.startswith("原因："):
                    reason = line[3:].strip()
                    break
            human.insert(0, {
                "kind": "agent_gate",
                "source_ref": r["id"],
                "customer_id": r["customer_id"],
                "company_name": r["customer_name"],
                "state": "human_gate",
                "next_action": reason or r.get("action") or "补齐首触达缺口",
                "opportunity_context": opportunity_context,
            })
        auto.sort(key=lambda x: _priority_key({
            "state": x["state"],
            "review_priority": x.get("review_priority"),
            "v2_score": x.get("v2_score"),
            "company_name": x.get("company_name"),
            "contact_research_attempts": x.get("contact_research_attempts"),
            "buyer_fit": x.get("buyer_fit"),
            "buyer_fit_signals": x.get("buyer_fit_signals") or [],
            "evidence_types": x.get("evidence_types") or [],
            "country_validation_status": x.get("country_validation_status"),
            "website": x.get("website"),
            "domain": x.get("domain"),
            "qg08_priority":x.get("qg08_priority"),
            "qg03_next_action":x.get("qg03_next_action"),
            "qg03_official_pages":x.get("qg03_official_pages"),
            "qg03_identity_verified":x.get("qg03_identity_verified"),
        }))
        approval_budget = ABS.snapshot(conn)
        approvals = dict(approval_budget["counts"])
        attention = _attention_count(conn)
        latest = conn.execute(
            """SELECT * FROM agent_work_runs ORDER BY started_at DESC,id DESC LIMIT 1"""
        ).fetchone()
        latest_run = dict(latest) if latest else None
        if latest_run:
            try:
                latest_run["result"] = json.loads(latest_run.get("result_json") or "{}")
            except Exception:
                latest_run["result"] = {}
    finally:
        conn.close()

    return {
        "auto": auto[: max(1, min(int(limit), 500))],
        "inventory_v3_full_coverage": True,
        "inventory_v3_active_executable_ids": [x["source_ref"] for x in auto if x.get("kind")=="prospect" and x["state"]!="review_triage"],
        "inventory_v3_triage_ids": [x["source_ref"] for x in auto if x.get("kind")=="prospect" and x["state"]=="review_triage"],
        "human": human[:100],
        "review_backlog": review_backlog[:100],
        "system_wait":system_wait[:100],
        "counts": {
            "auto": len(auto),
            "human": len(human),
            "review_backlog": len(review_backlog),
            "system_wait":len(system_wait),
            "research_cooldown":sum(x["state"]=="research_cooldown" for x in system_wait),
            "category_evidence_wait":sum(x["state"]=="category_evidence_wait" for x in system_wait),
            "approval": approvals["total"],
            "attention": attention,
            "recommended": sum(1 for x in auto if x["state"] == "recommended"),
            "gateway": sum(1 for x in auto if x["state"] == "gateway"),
            "contacts": sum(1 for x in auto if x["state"] == "contacts"),
            "deep_research": sum(1 for x in auto if x["state"] == "deep_research"),
            "cached_channel_verification":sum(1 for x in auto if x["state"]=="cached_channel_verification"),
            "review_triage": sum(1 for x in auto if x["state"] == "review_triage"),
            "provider_retry": sum(1 for x in auto if x["state"] == "provider_retry"),
            "recovery_deferred": sum(1 for x in review_backlog if x["state"] == "recovery_deferred"),
            "identity_repair": sum(1 for x in review_backlog if x["state"] == "identity_repair"),
            "country_verification_exhausted":sum(x["state"]=="country_verification_exhausted" for x in review_backlog),
            "buyer_role_verification_exhausted":sum(x["state"]=="buyer_role_verification_exhausted" for x in review_backlog),
            "country_mismatch_review":sum(x["state"]=="country_mismatch_review" for x in review_backlog),
            "reply_review": len(reply_rows),
            "agent_gate": len(blocked_rows),
        },
        "approval_counts": approvals,
        "approval_budget": approval_budget,
        "automation": {
            "enabled": AUTO_BACKGROUND_ENABLED,
            "interval_seconds": AUTO_INTERVAL_SECONDS,
            "batch_limit": AUTO_BATCH_LIMIT,
            "approval_cap": approval_budget["caps"]["total"],
            "approval_scope": approval_budget["scope"],
            "approval_modes": approval_budget.get("modes"),
            "company_cap_enabled": approval_budget["company_cap_enabled"],
            "approval_remaining": approval_budget["remaining"],
        },
        "latest_run": latest_run,
    }


def _strict_auto_accept(contact: dict, *, company_domain: str | None = None) -> bool:
    import lanjing_contact_priority as PURPOSE
    if not PURPOSE.prospect_referral_eligible(contact):return False
    email = contact.get("email")
    email_domain = ""
    if email:
        _, email_domain = EC.split_addr(email)
        if EC.is_placeholder_domain(email_domain):
            return False
    source = str(contact.get("source_type") or "")
    official = source.startswith("company_") or source in {
        "industry_association_directory",
        "company_registry_reference",
    }
    if not official or not contact.get("source_url"):
        return False
    # Prevent cross-domain email acceptance (e.g. third-party footer support@
    # scraped from an official company page).
    if email_domain and source.startswith("company_"):
        expected_host = PRODUCT_V3.host(company_domain or contact.get("source_url"))
        mail_host = email_domain.lower().removeprefix("www.")
        if expected_host and mail_host != expected_host and not mail_host.endswith("." + expected_host):
            return False
    confidence = float(contact.get("confidence") or 0)
    if contact.get("verification_status") == "rejected":
        return False
    purpose_class = PURPOSE.classification(contact)
    # Named business-role contacts use the strict named-role threshold.
    # Unnamed official departmental mailboxes (procurement_department,
    # technical_department) preserve their exact role_type and may qualify
    # through the official gateway branch below instead of being rejected
    # worse than info@.
    if (contact.get("role_type") in RELEVANT_ROLES
            and purpose_class not in ("general_inquiry", "other_department")
            and bool(str(contact.get("name") or "").strip())):
        if confidence < AUTO_ACCEPT_MIN_CONFIDENCE:
            return False
        return bool(contact.get("email") or contact.get("phone") or contact.get("linkedin"))
    if contact.get("is_gateway"):
        wa_registered = (
            str(contact.get("wa_lookup_status") or "") == "registered"
            and bool(contact.get("whatsapp"))
        )
        # Official-site channel + confirmed WhatsApp registration is enough to
        # trust the channel as a referral gateway. It is still not a procurement
        # role and must use gateway/referral copy.
        if confidence < AUTO_GATEWAY_MIN_CONFIDENCE and not wa_registered:
            return False
        return bool(contact.get("email") or contact.get("phone") or contact.get("whatsapp") or contact.get("linkedin"))
    return False


def _reuse_discovery_verified_gateway(candidate_id: str) -> list[str]:
    """Agent verifies official contacts already captured by CRM Discovery.

    No new network research, no outreach, no hold release, and no inference
    about specific SKU purchases. The full existing auto-accept policy is
    still enforced; only same-domain documented business email qualifies.
    """
    conn=get_conn()
    try:
        row=conn.execute(
            "SELECT * FROM prospect_candidates WHERE id=?",(candidate_id,)
        ).fetchone()
        if not row:return []
        p=dict(row)
        eligible=_cached_official_channel_ids(conn,p)
    finally:conn.close()
    verified=[]
    for contact_id in eligible:
        lookup=get_conn()
        try:
            # Revalidate the original page and business gates before mutating
            # anything; a formerly unknown role can be accepted only as an
            # explicitly non-procurement *general referral gateway*.
            latest=lookup.execute(
                "SELECT * FROM prospect_candidates WHERE id=?",(candidate_id,)
            ).fetchone()
            contact=lookup.execute(
                "SELECT * FROM prospect_contacts WHERE id=? AND candidate_id=?",
                (contact_id,candidate_id),
            ).fetchone()
            if not latest or not contact or _needs_identity_repair(dict(latest)):
                continue
            c=dict(contact); lp=dict(latest)
            if contact_id not in _cached_official_channel_ids(lookup,lp):
                continue
            named_proof=BUYER_HANDOFF.evidence(lookup,lp,c)
            if named_proof and c.get("verification_status")=="verified":
                # This is a recheck of the immutable original official page.
                # Use an atomic state transition; no human approval endpoint,
                # customer promotion, task or outbox mutation occurs here.
                lookup.execute("BEGIN IMMEDIATE")
                updated=lookup.execute(
                    """UPDATE prospect_contacts
                       SET verification_status='accepted',
                           verification_reason=?, updated_at=?
                       WHERE id=? AND candidate_id=? AND verification_status='verified'
                         AND EXISTS (
                           SELECT 1 FROM prospect_candidates p
                           WHERE p.id=? AND p.discovery_status IN ('discovered','qualified')
                             AND p.crm_customer_id IS NULL
                             AND p.country_validation_status='confirmed'
                             AND p.buyer_fit IN ('target_buyer','distributor_buyer')
                         )""",
                    ("CRM independent named-role first-party proof " +
                     named_proof["evidence_id"] +
                     "; role verified, no purchase proof or outbound authorization",
                     now_str(), contact_id, candidate_id, candidate_id),
                )
                if updated.rowcount==1:
                    PSS.recalculate(lookup,candidate_id)
                    lookup.commit()
                    verified.append(contact_id)
                else:
                    lookup.rollback()
                continue
            if _strict_auto_accept(c):
                lookup.close()
                lookup=None
                RD.accept_prospect_contact(candidate_id,contact_id)
                verified.append(contact_id)
                continue
            proof=OFFICIAL_GATEWAY_CACHE.proof(
                lookup,lp,c,allow_department_mailbox=True
            )
            if not proof:
                continue
            lookup.execute("BEGIN IMMEDIATE")
            # WHERE status prevents overwriting a human-reviewed rejection;
            # candidate must still be active when the transaction writes.
            updated=lookup.execute(
                """UPDATE prospect_contacts
                   SET verification_status='accepted',is_gateway=1,role_type='unknown',
                       gateway_reason=?,verification_reason=?,source_text=?,
                       updated_at=?
                   WHERE id=? AND candidate_id=?
                     AND verification_status IN ('likely','verified','discovered')
                     AND EXISTS(
                       SELECT 1 FROM prospect_candidates p
                       WHERE p.id=? AND p.discovery_status IN ('discovered','qualified')
                         AND p.crm_customer_id IS NULL
                         AND p.country_validation_status='confirmed'
                         AND p.buyer_fit IN ('target_buyer','distributor_buyer')
                     )""",
                (("Official "+proof["department_function"]+
                   " department mailbox; referral function only, not a named buyer")
                  if proof.get("department_function") else
                  "Official company published mailbox; general referral only, not a verified buyer",
                 "CRM automatic exact-URL cached official-email proof; not human approval; "
                 "procurement role unverified; candidate stage unchanged",
                 proof["excerpt"],now_str(),contact_id,candidate_id,candidate_id),
            )
            if updated.rowcount!=1:
                lookup.rollback()
                continue
            PSS.recalculate(lookup,candidate_id)
            lookup.commit()
            verified.append(contact_id)
        except Exception:
            if lookup:
                lookup.rollback()
            continue
        finally:
            if lookup:
                lookup.close()
    return verified


def _research(candidate_id: str) -> dict:
    result = RD.research_prospect_contacts(candidate_id)
    # WA lookup may update the persisted contact after research saved its first
    # snapshot. Re-read fresh rows so registered WA evidence can affect the same
    # Agent cycle instead of being ignored forever.
    conn = get_conn()
    try:
        fresh_contacts = [
            dict(r) for r in conn.execute(
                """SELECT * FROM prospect_contacts
                   WHERE candidate_id=? AND verification_status<>'rejected'
                   ORDER BY confidence DESC,created_at,id""",
                (candidate_id,),
            )
        ]
    finally:
        conn.close()
    accepted = []
    for c in fresh_contacts:
        if c.get("verification_status") != "accepted" and _strict_auto_accept(c):
            out = RD.accept_prospect_contact(candidate_id, c["id"])
            accepted.append((out.get("contact") or {}).get("id"))
    current = next(
        (x for x in _prospect_items([candidate_id]) if x.get("id") == candidate_id),
        None,
    )
    return {
        "action": "research_contacts",
        "accepted_contact_ids": accepted,
        "research": result,
        "state_after": current.get("agent_state") if current else None,
    }


def _stable_contact_role_learning(conn) -> dict[str, Any]:
    """Read stable contact-role directions; never mutate CRM or outbound policy."""
    try:
        stability = OUTCOME_STABILITY.calculate(conn)
    except Exception as exc:
        return {
            "status": "unavailable",
            "reason": f"stability_read_failed:{type(exc).__name__}",
            "directions": {},
            "auto_apply": False,
        }
    directions = {}
    for item in stability.get("stable_apply_candidates") or []:
        if (
            str(item.get("dimension") or "") != "contact_role"
            or str(item.get("target") or "") != "contact_role_priority"
        ):
            continue
        direction = str(item.get("direction") or "")
        value = str(item.get("value") or "").strip()
        if value and direction in {"increase", "decrease"}:
            directions[value] = direction
    return {
        "status": stability.get("status") or "insufficient_or_unstable",
        "version": stability.get("version"),
        "directions": directions,
        "auto_apply": False,
    }


def _contact_kind(row: dict, state: str) -> int:
    relevant = row.get("role_type") in RELEVANT_ROLES
    gateway = bool(row.get("is_gateway"))
    if state == "recommended":
        return 0 if relevant else (1 if gateway else 2)
    return 0 if gateway else (1 if relevant else 2)


def _bounded_contact_role_reorder(
    rows: list[dict], *, state: str, preferred_id: str | None, directions: dict[str, str],
) -> list[dict]:
    """Allow at most one adjacent role-learning move inside the same safety class."""
    ordered = list(rows)
    moved = set()

    def key(row: dict) -> str:
        return str(row.get("id") or "")

    def protected(row: dict) -> bool:
        return bool(row.get("is_primary")) or bool(preferred_id and row.get("id") == preferred_id)

    def same_safety_class(left: dict, right: dict) -> bool:
        left_reachable = bool(left.get("email") or left.get("whatsapp"))
        right_reachable = bool(right.get("email") or right.get("whatsapp"))
        import lanjing_contact_priority as PURPOSE
        return (PURPOSE.prospect_rank(left)[0]==PURPOSE.prospect_rank(right)[0]
                and _contact_kind(left, state) == _contact_kind(right, state)
                and left_reachable == right_reachable
                and bool(left.get("_official_named_buyer_proof")) ==
                    bool(right.get("_official_named_buyer_proof")))

    for index in range(1, len(ordered)):
        current = ordered[index]
        previous = ordered[index - 1]
        if (
            key(current) not in moved
            and key(previous) not in moved
            and not protected(current)
            and not protected(previous)
            and directions.get(str(current.get("role_type") or "")) == "increase"
            and same_safety_class(previous, current)
        ):
            ordered[index - 1], ordered[index] = current, previous
            moved.update({key(current), key(previous)})

    for index in range(len(ordered) - 2, -1, -1):
        current = ordered[index]
        following = ordered[index + 1]
        if (
            key(current) not in moved
            and key(following) not in moved
            and not protected(current)
            and not protected(following)
            and directions.get(str(current.get("role_type") or "")) == "decrease"
            and same_safety_class(current, following)
        ):
            ordered[index], ordered[index + 1] = following, current
            moved.update({key(current), key(following)})
    return ordered


def _prospect_contact_options(conn, candidate_id: str, state: str, preferred_id: str | None = None) -> list[dict]:
    rows = [
        dict(r) for r in conn.execute(
            """SELECT * FROM prospect_contacts
               WHERE candidate_id=? AND verification_status='accepted'
               ORDER BY is_primary DESC,confidence DESC,created_at,id""",
            (candidate_id,),
        )
    ]
    candidate_row=conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    candidate=dict(candidate_row) if candidate_row else {}
    import lanjing_contact_priority as PURPOSE
    rows=[x for x in rows if PURPOSE.prospect_referral_eligible(x)]
    buyer_proof_ids={
        x["id"] for x in rows
        if state=="recommended" and not x.get("is_gateway")
        and BUYER_HANDOFF.evidence(conn,candidate,x)
    }
    for row in rows:
        row["_official_named_buyer_proof"]=row["id"] in buyer_proof_ids
    def rank(x: dict) -> tuple:
        preferred = 0 if preferred_id and x.get("id") == preferred_id else 1
        reachable = 0 if (x.get("email") or x.get("whatsapp")) else 1
        return (
            preferred,
            PURPOSE.prospect_rank(x)[0],
            _contact_kind(x, state),
            0 if x.get("is_primary") else 1,
            0 if x.get("id") in buyer_proof_ids else 1,
            reachable,
            -float(x.get("confidence") or 0),
            str(x.get("id") or ""),
        )
    baseline = sorted(rows, key=rank)
    learning = _stable_contact_role_learning(conn)
    return _bounded_contact_role_reorder(
        baseline,
        state=state,
        preferred_id=preferred_id,
        directions=learning.get("directions") or {},
    )


def _preferred_prospect_contact(conn, candidate_id: str, state: str) -> dict | None:
    rows = _prospect_contact_options(conn, candidate_id, state, None)
    if state == "recommended":
        candidates = [x for x in rows if x.get("role_type") in RELEVANT_ROLES]
    else:
        candidates = [x for x in rows if x.get("is_gateway")]
    return candidates[0] if candidates else (rows[0] if rows else None)


def _formal_contact_for_prospect(conn, customer_id: str, candidate_id: str, prospect_contact_id: str | None) -> dict | None:
    if prospect_contact_id:
        marker = f"Prospect {candidate_id} / contact {prospect_contact_id}"
        row = conn.execute(
            """SELECT * FROM contacts WHERE customer_id=? AND notes LIKE ?
               ORDER BY is_primary DESC,id LIMIT 1""",
            (customer_id, marker + "%"),
        ).fetchone()
        if row:
            return dict(row)
        # Never silently substitute a different formal contact for the exact
        # prospect-contact identity being processed. A missing mapping must
        # remain a human/recovery gate, not become the wrong draft recipient.
        return None
    row = conn.execute(
        """SELECT * FROM contacts WHERE customer_id=?
           ORDER BY
             CASE WHEN (email IS NOT NULL AND trim(email)<>'') OR
                       (whatsapp IS NOT NULL AND trim(whatsapp)<>'')
                  THEN 0 ELSE 1 END,
             is_primary DESC,is_fallback DESC,id
           LIMIT 1""",
        (customer_id,),
    ).fetchone()
    return dict(row) if row else None


def _temporary_research_dnd(contact: dict) -> bool:
    return (
        bool(contact.get("is_do_not_send"))
        and str(contact.get("source") or "").startswith("Agent官网研究:")
        and str(contact.get("verify_result") or "") in {"", "待核验"}
        and "核验通过前禁止外发" in str(contact.get("verify_note") or "")
    )


def _research_contact_role_type(contact: dict) -> str:
    role_class = str(contact.get("role_class") or "")
    role = str(contact.get("role") or "").lower()
    if role_class == "采购" or any(x in role for x in ("procurement", "purchasing", "sourcing", "buyer")):
        return "procurement"
    if role_class == "R&D" or any(x in role for x in ("r&d", "research", "technical")):
        return "technical"
    if role_class == "老板" or any(x in role for x in ("director", "manager", "owner", "ceo")):
        return "management"
    if any(x in role for x in ("sales", "commercial", "export")):
        return "sales_referral"
    return "general"


def _formal_contact_options(conn, customer_id: str, candidate_id: str, state: str, preferred_id: str | None) -> list[dict]:
    options = []
    seen = set()
    for pc in _prospect_contact_options(conn, candidate_id, state, preferred_id):
        formal = _formal_contact_for_prospect(conn, customer_id, candidate_id, pc.get("id"))
        if not formal or formal.get("id") in seen:
            continue
        seen.add(formal["id"])
        options.append({
            "formal": formal,
            "prospect": pc,
            "draft_state": (
                "gateway"
                if bool(pc.get("is_gateway")) and pc.get("role_type") not in RELEVANT_ROLES
                else state
            ),
        })
    # P4.4: official same-domain contacts discovered by the CRM recovery
    # adapter are valid *candidates* for MX verification, even though they do
    # not have a Prospect-contact promotion marker. They remain non-sendable
    # until _verify_email succeeds and releases only the temporary research DND.
    researched = [
        dict(r) for r in conn.execute(
            """SELECT * FROM contacts
               WHERE customer_id=? AND (source LIKE 'Agent官网研究:%'
                                         OR source LIKE 'Public research:%')
               ORDER BY is_primary DESC,is_fallback DESC,id""",
            (customer_id,),
        )
    ]
    for formal in researched:
        if formal.get("id") in seen:
            continue
        role_type = _research_contact_role_type(formal)
        synthetic = {
            "id": "research:" + str(formal.get("id") or ""),
            "role_type": role_type,
            "is_gateway": role_type in {"general", "sales_referral", "management"},
            "confidence": 0.70,
            "email": formal.get("email"),
            "whatsapp": formal.get("whatsapp"),
            "source_type": "crm_official_research",
        }
        seen.add(formal["id"])
        options.append({
            "formal": formal,
            "prospect": synthetic,
            "draft_state": (
                "gateway"
                if synthetic["is_gateway"] and role_type not in RELEVANT_ROLES
                else state
            ),
        })
    import lanjing_contact_priority as CONTACT_PRIORITY
    import prospect_procurement_first_v3 as PROCUREMENT_STAGE
    if PROCUREMENT_STAGE.enabled():
        stage=PROCUREMENT_STAGE.assessment(conn,customer_id)
        if stage["scoped"]:
            selected=stage.get("selected_contact_id")
            if not selected:return []
            formal=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",(selected,customer_id)).fetchone()
            if not formal:return []
            formal=dict(formal)
            return [{"formal":formal,"prospect":{"id":"research:"+selected,"role_type":_research_contact_role_type(formal)},
                     "draft_state":"gateway" if stage["purpose"]=="general_inquiry" else "recommended"}]
    return sorted((item for item in options if CONTACT_PRIORITY.cold_referral_eligible(item["formal"])),
                  key=lambda item:CONTACT_PRIORITY.priority(item["formal"]))


def _products(conn, candidate_id: str, limit: int = 3) -> list[str]:
    return [
        r["product_code"] for r in conn.execute(
            """SELECT product_code FROM prospect_product_matches
               WHERE candidate_id=? AND match_type<>'negative'
               ORDER BY match_score DESC,product_code LIMIT ?""",
            (candidate_id, limit),
        )
        if r["product_code"]
    ]


def _safe_send_time(
    customer: dict,
    channel: str,
    *,
    conn=None,
    mailbox_account_id: str | None = None,
    owner_user_id: str | None = None,
    exclude_email_id: str | None = None,
    to_addr: str | None = None,
) -> dict:
    """User rule: email resolves customer geo/tz (explicit -> CRM evidence -> safe default
    fallback Europe/Berlin when still unknown) and delegates to SV.send_plan (09:00-16:00
    window, pre-opening 09:30-10:00 random natural minute, in-window now + rand(6, 15) min,
    same-mailbox collision stagger 3-8 min). WhatsApp keeps >=10:30 local work window.
    """
    if channel == "email":
        import customer_timezone_inference as TZ_INFER
        plan = TZ_INFER.send_plan_for_customer(
            conn,
            customer,
            to_addr=to_addr,
            mailbox_account_id=mailbox_account_id,
            owner_user_id=owner_user_id if owner_user_id is not None else customer.get("owner_user_id"),
            exclude_email_id=exclude_email_id,
            allow_fallback=True,
        )
        if plan.get("collision_retry_needed"):
            return {
                "send_at_beijing": None,
                "local": None,
                "tz": plan["tz"],
                "country": plan.get("country"),
                "note": plan["note"],
                "inferred_tz": bool(plan.get("inferred_tz")),
                "tz_source": plan.get("tz_source"),
                "fallback_default": bool(plan.get("fallback_default")),
                "collision_retry_needed": True,
                "collision_error": plan.get("collision_error"),
            }
        if not plan.get("email_bj"):
            return {"send_at_beijing": None,
                    "note": "客户区域时区暂无法唯一确定；可准备审阅草稿，禁止自动排程发送"}
        return {
            "send_at_beijing": plan["email_bj"],
            "local": plan["email_local"],
            "tz": plan["tz"],
            "country": plan.get("country"),
            "note": plan["note"],
            "inferred_tz": bool(plan.get("inferred_tz")),
            "tz_source": plan.get("tz_source"),
            "fallback_default": bool(plan.get("fallback_default")),
        }
    zone = SV.tz_for(customer.get("country"), customer.get("tz"))
    if not zone:
        return {"send_at_beijing": None,
                "note": "客户区域时区暂无法唯一确定；可准备审阅草稿，禁止自动排程发送"}
    try:
        now_local = datetime.datetime.now(ZoneInfo(zone))
    except (KeyError,ValueError,TypeError):
        return {"send_at_beijing": None,
                "note": "客户时区配置无法解析；可准备审阅草稿，禁止自动排程发送"}
    start_h, start_m = (10, 30) if channel == "whatsapp" else (9, 0)
    cutoff = datetime.time(16, 0)

    def workday(d: datetime.date) -> datetime.date:
        return SV.next_workday(d, customer.get("country"))

    day = workday(now_local.date())
    start = datetime.datetime.combine(day, datetime.time(start_h, start_m), ZoneInfo(zone))
    end = datetime.datetime.combine(day, cutoff, ZoneInfo(zone))
    if day == now_local.date() and start <= now_local <= end:
        target = now_local + datetime.timedelta(minutes=15)
        minute = ((target.minute + 4) // 5) * 5
        if minute >= 60:
            target = target.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
        else:
            target = target.replace(minute=minute, second=0, microsecond=0)
        if target > end:
            day = workday(day + datetime.timedelta(days=1))
            target = datetime.datetime.combine(day, datetime.time(start_h, start_m), ZoneInfo(zone))
    elif now_local < start and day == now_local.date():
        target = start
    else:
        day = workday(day + datetime.timedelta(days=1) if day == now_local.date() else day)
        target = datetime.datetime.combine(day, datetime.time(start_h, start_m), ZoneInfo(zone))
    bj = target.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
    return {
        "send_at_beijing": bj,
        "local": target.strftime("%Y-%m-%d %H:%M"),
        "tz": zone,
        "note": "当前仍在允许窗口则取今天最近安全时间；超过16:00当地时间才顺延下一工作日",
    }


def _signature() -> str:
    return LBC.EMAIL_SIGNATURE_TEXT


def _email_copy(company: str, contact: dict, products: list[str], gateway: bool) -> tuple[str, str]:
    who = str(contact.get("name") or "").strip()
    greeting = f"Dear {who}," if who and "general" not in who.lower() else f"Dear {company} Team,"
    product_text = ", ".join(products) if products else "polymer additives"
    subject = f"Polymer additives for {company}"
    if gateway:
        body = (
            f"{greeting}\n\n"
            f"This is Alex Li from {LBC.COMPANY['short_name']} in China. "
            f"We source and supply polymer additives, including {product_text}.\n\n"
            f"I understand {company} works in polymer / masterbatch / compound applications. "
            "Could you please forward this email to the colleague responsible for purchasing "
            "or technical evaluation of polymer additives, or share their contact details with me?\n\n"
            "Thank you for your help.\n\n" + _signature()
        )
    else:
        body = (
            f"{greeting}\n\n"
            f"This is Alex Li from {LBC.COMPANY['short_name']} in China. "
            f"We source and supply polymer additives, including {product_text}.\n\n"
            f"Based on {company}'s business, I would like to check whether these products "
            "fall within your current sourcing or technical evaluation scope. "
            "If useful, I can share specifications and a focused offer for the relevant grades.\n\n"
            "Thank you.\n\n" + _signature()
        )
    return subject, body


def _wa_copy(company: str, contact: dict, products: list[str], gateway: bool) -> str:
    who = str(contact.get("name") or "").strip()
    hello = f"Hello {who}," if who and "general" not in who.lower() else "Hello,"
    product_text = ", ".join(products) if products else "polymer additives"
    if gateway:
        return (
            f"{hello} this is Alex Li from {LBC.COMPANY['short_name']} in China. "
            f"We source and supply {product_text} for polymer applications. "
            f"Could you please connect me with the colleague at {company} responsible for purchasing "
            "or technical evaluation of polymer additives? Thank you."
        )
    return (
        f"{hello} this is Alex Li from {LBC.COMPANY['short_name']} in China. "
        f"We source and supply {product_text}. Based on {company}'s business, "
        "may I ask whether you handle or oversee sourcing / technical evaluation of these additives? Thank you."
    )


def _ensure_task(conn, customer_id: str, candidate_id: str, state: str, due: str, channel: str) -> tuple[str, bool]:
    # Kept separate from the human-gate task marker below so a blocked
    # preparation cannot be mistaken for an actual send task.
    marker = f"agent_source=prospect:{candidate_id}:initial"
    row = conn.execute(
        """SELECT * FROM tasks WHERE customer_id=? AND note LIKE ?
           AND status='open' ORDER BY id LIMIT 1""",
        (customer_id, marker + "\n%"),
    ).fetchone()
    if row:
        return row["id"], False
    action = (
        "首轮转介开发：请求转采购/技术负责人"
        if state == "gateway"
        else "首轮开发：确认聚合物添加剂采购/技术评估范围"
    )
    note = (
        f"{marker}\nagent_channel={channel}\n"
        "Agent 自动准备到待审批；真实 Email / WhatsApp 外发必须人工批准并执行发送。"
    )
    rule_channel = channel if channel in {"email", "whatsapp"} else "any"
    auto_policy = "prepare_referral" if state == "gateway" else (
        "prepare_whatsapp" if rule_channel == "whatsapp" else "prepare_email"
    )
    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action=action, due_date=due, kind="action", priority="A", note=note,
        is_send=1, task_type="first_touch", trigger_type="due_at",
        trigger_at=due, max_attempts=2, requires_approval=True,
        auto_policy=auto_policy,
        policy={
            "on_reply": "analyze_reply",
            "on_no_reply": "prepare_followup",
            "on_bounce": "disable_bounced_contact",
            "on_no_contact": "research_contact",
            "after_max_attempts": "low_frequency",
            "channel": rule_channel,
            "allow_channel_switch": False,
            "requires_approval": True,
        },
        next_worker_at=due,
    )
    return tid, True


def _ensure_human_gate_task(
    conn, customer_id: str, candidate_id: str, reason: str,
    *, gate_type: str | None = None, gate_source: str = "agent_initial",
    evidence: dict | None = None, repository=None,
) -> str:
    if repository is not None and repository.conn is not conn:
        raise ValueError("Human gate repository connection mismatch")
    marker = f"agent_source=prospect:{candidate_id}:initial-blocked"
    resolved_type = gate_type or TGS.classify_reason(reason)
    auto_recovery = resolved_type in {
        "no_contact", "no_valid_email", "no_confirmed_whatsapp",
        "no_timezone", "website_unavailable",
    }
    action_text = (
        "Agent自动恢复中：补齐首触达渠道/时区；自动恢复耗尽后才转人工"
        if auto_recovery else
        "Agent停在人工门禁：补齐首触达渠道/时区后重新准备"
    )
    existing = repository.existing(customer_id, marker) if repository is not None else conn.execute(
        """SELECT id FROM tasks WHERE customer_id=? AND status='open' AND note LIKE ?
           ORDER BY id LIMIT 1""",
        (customer_id, "%" + marker + "%"),
    ).fetchone()
    if existing:
        tid = existing["id"]
        if auto_recovery:
            if repository is not None:
                repository.reset(tid, action_text, now_str())
            else:
                conn.execute(
                """UPDATE tasks SET action=?,processing_state='idle',updated_at=?
                   WHERE id=? AND status='open'""",
                (action_text, now_str(), tid),
            )
        if resolved_type:
            TGS.upsert_gate(
                conn, task_id=tid, gate_type=resolved_type,
                gate_source=gate_source,
                evidence={"candidate_id": candidate_id, "reason": reason, **(evidence or {})},
                actor="agent", **({"repository":repository} if repository is not None else {}),
            )
        return tid
    due = now_str()
    note = (
        f"{marker}\n原因：{reason}\n"
        + (
            "当前由 Gate Recovery 自动研究/核验；不是人工待办，也不是发送授权。"
            "只有自动恢复耗尽后才转人工。"
            if auto_recovery else
            "这不是发送授权。处理完缺口后再由 Agent 重新准备待审批草稿。"
        )
    )
    tid = C.add_structured_task(
        conn, repository if repository is not None else IdGen(conn, "tasks", "TSK"), customer_id,
        action=action_text,
        due_date=due, kind="action", priority="A", note=note, is_send=0,
        task_type="human_review", trigger_type="immediate", trigger_at=due,
        max_attempts=1, requires_approval=True, auto_policy="human_review",
        policy={"requires_approval": True},
        next_worker_at=due, **({"repository":repository} if repository is not None else {}),
    )
    if resolved_type:
        TGS.upsert_gate(
            conn, task_id=tid, gate_type=resolved_type,
            gate_source=gate_source,
            evidence={"candidate_id": candidate_id, "reason": reason, **(evidence or {})},
            actor="agent", **({"repository":repository} if repository is not None else {}),
        )
    return tid


def _clear_initial_human_gate(conn, customer_id: str, candidate_id: str, reason: str) -> int:
    marker = f"agent_source=prospect:{candidate_id}:initial-blocked"
    rows = conn.execute(
        """SELECT id FROM tasks WHERE customer_id=? AND status='open' AND note LIKE ?
           ORDER BY id""",
        (customer_id, "%" + marker + "%"),
    ).fetchall()
    for row in rows:
        conn.execute(
            """UPDATE tasks SET status='done',worker_state='done',
                      note=COALESCE(note,'') || ?, updated_at=?
               WHERE id=?""",
            ("\n系统自动收口：" + reason, now_str(), row["id"]),
        )
    return len(rows)


def _official_evidence_text(conn, candidate_id: str) -> str:
    rows = conn.execute(
        """SELECT raw_text,source_url,evidence_type,confidence
           FROM prospect_evidence
           WHERE candidate_id=? AND COALESCE(raw_text,'')<>''
           ORDER BY confidence DESC,id DESC LIMIT 20""",
        (candidate_id,),
    ).fetchall()
    return "\n".join(str(r["raw_text"] or "") for r in rows)[:30000]


def _refresh_official_site_evidence(conn, candidate_id: str) -> dict:
    """Bounded official-site reread used only before escalating ambiguous first-touch work.

    Discovery normally already stores homepage/contact/product pages.  If the current
    evidence still cannot settle a safety block, reread up to three official pages and
    persist them for the same deterministic nonbuyer/product checks.  Failure to fetch
    never becomes permission to send; the human gate remains the fallback.
    """
    row = conn.execute(
        "SELECT website,domain FROM prospect_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    if not row or not str(row["website"] or row["domain"] or "").strip():
        return {"refreshed": False, "reason": "no_website"}
    website = str(row["website"] or row["domain"] or "").strip()
    codes = [
        str(r["product_code"]) for r in conn.execute(
            """SELECT product_code FROM prospect_product_matches
               WHERE candidate_id=? AND match_type<>'negative'
               ORDER BY match_score DESC,product_code LIMIT 8""",
            (candidate_id,),
        ).fetchall()
    ]
    products = PDS.load_active_products(conn, codes) if codes else []
    try:
        research = PWR.research_website(website, products, max_pages=3)
    except Exception as exc:
        return {"refreshed": False, "reason": "fetch_failed", "error": str(exc)}
    evidence_gen = IdGen(conn, "prospect_evidence", "PEV")
    inserted = 0
    now = now_str()
    for page in research.get("pages") or []:
        url = str(page.get("url") or "").strip()
        raw = str(page.get("text") or "").strip()[:8000]
        if not url or not raw:
            continue
        exists = conn.execute(
            """SELECT 1 FROM prospect_evidence
               WHERE candidate_id=? AND product_code IS NULL
                 AND evidence_type='website_page' AND source_url=? LIMIT 1""",
            (candidate_id, url),
        ).fetchone()
        if exists:
            continue
        conn.execute(
            """INSERT INTO prospect_evidence
               (id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,
                confidence,metadata_json,provenance,observed_at,created_at)
               VALUES(?,?,NULL,'website_page',?,?,?,?,?,?,?,?)""",
            (
                evidence_gen.next(), candidate_id, url, page.get("page_type"), raw, 0.85,
                json.dumps({"agent_pre_gate_refresh": True}, ensure_ascii=False),
                "agent_pre_gate_official_refresh", now, now,
            ),
        )
        inserted += 1
    return {
        "refreshed": bool(research.get("pages")), "pages": len(research.get("pages") or []),
        "inserted": inserted, "errors": research.get("errors") or [],
    }


_PROVIDER_TRIAGE_NONBUYER_MIN = 0.86
_PROVIDER_TRIAGE_RELEVANT_MIN = 0.82


def _provider_triage_context(conn, candidate_id: str) -> tuple[dict, str]:
    prospect = conn.execute(
        """SELECT id,company_name,country,website,domain,company_type,buyer_fit,
                  buyer_fit_reason,description
           FROM prospect_candidates WHERE id=?""",
        (candidate_id,),
    ).fetchone()
    if not prospect:
        return {}, ""
    evidence_rows = PRODUCT_V3.original_pages(conn,dict(prospect))[:10]
    evidence = []
    for row in evidence_rows:
        text = " ".join(str(row.get("raw_text") or "").split())
        url = str(row.get("source_url") or "").strip()
        if not text or not url:
            continue
        evidence.append({
            "source_url": url,
            "source_title": row.get("source_title"),
            "evidence_type": row.get("evidence_type"),
            "text": text[:1800],
        })
    matches = [
        {
            "product_code": r["product_code"], "match_type": r["match_type"],
            "match_score": int(r["match_score"] or 0), "reason": r["reason"],
        }
        for r in conn.execute(
            """SELECT product_code,match_type,match_score,reason
               FROM prospect_product_matches WHERE candidate_id=? AND match_type<>'negative'
               ORDER BY match_score DESC,product_code LIMIT 8""",
            (candidate_id,),
        ).fetchall()
    ]
    p = dict(prospect)
    version_payload = {
        "prospect": {k: p.get(k) for k in ("id","company_name","country","website","domain","company_type","buyer_fit","buyer_fit_reason")},
        "official_evidence": evidence,
        "current_product_matches": matches,
    }
    evidence_hash = hashlib.sha256(
        json.dumps(version_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    context = {
        "prospect": {
            "candidate_id": p.get("id"), "company_name": p.get("company_name"),
            "country": p.get("country"), "website": p.get("website"), "domain": p.get("domain"),
            "company_type": p.get("company_type"), "buyer_fit": p.get("buyer_fit"),
            "buyer_fit_reason": p.get("buyer_fit_reason"),
            "description": " ".join(str(p.get("description") or "").split())[:500],
        },
        "official_evidence": evidence,
        "current_system_product_matches": matches,
        "constraints": [
            "Use official_evidence as the factual basis.",
            "Search-query wording, CRM scores, and a bare short grade code are not buyer evidence.",
            "Classify the prospect itself, not companies listed on a marketplace/directory page.",
            "A relevant industrial application may justify category review without exact additive grade evidence. Do not infer actual purchase, usage or technical suitability from application fit.",
        ],
    }
    return context, evidence_hash


def _cached_provider_triage(conn, candidate_id: str, evidence_hash: str) -> dict | None:
    rows = conn.execute(
        """SELECT raw_text,metadata_json,confidence FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='provider_triage'
           ORDER BY id DESC LIMIT 8""",
        (candidate_id,),
    ).fetchall()
    for row in rows:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
            payload = json.loads(row["raw_text"] or "{}")
        except Exception:
            continue
        if str(meta.get("evidence_hash") or "") != evidence_hash:
            continue
        if not isinstance(payload, dict):
            continue
        payload["cached"] = True
        payload["evidence_hash"] = evidence_hash
        return payload
    return None


def _provider_triage_valid_refs(context: dict, refs: list) -> list[dict]:
    official = {
        str(x.get("source_url") or "").strip(): " ".join(str(x.get("text") or "").split())
        for x in context.get("official_evidence") or []
        if str(x.get("source_url") or "").strip()
    }
    valid = []
    for ref in refs or []:
        if not isinstance(ref, dict):
            continue
        url = str(ref.get("source_url") or "").strip()
        excerpt = " ".join(str(ref.get("excerpt") or "").split()).strip()
        source_text = official.get(url) or ""
        if not url or len(excerpt) < 8 or not source_text:
            continue
        if excerpt.lower() not in source_text.lower():
            continue
        valid.append({"source_url": url, "excerpt": excerpt[:280]})
    return valid


def _persist_provider_triage(conn, candidate_id: str, result: dict, evidence_hash: str) -> dict:
    row = conn.execute(
        "SELECT website,domain FROM prospect_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    source_url = str((row["website"] if row else None) or (row["domain"] if row else None) or f"candidate://{candidate_id}")
    status = AIP.provider_status()
    now = now_str()
    payload = dict(result)
    payload["evidence_hash"] = evidence_hash
    audit_meta = payload.get("_provider_audit") if isinstance(payload.get("_provider_audit"), dict) else {}
    provider_audit_id = str(audit_meta.get("audit_id") or "")
    triage_engine = str(audit_meta.get("provider") or "full_ai_provider")
    effective_model = str(
        audit_meta.get("model") or status.get("effective_model") or status.get("model") or ""
    )
    usage = audit_meta.get("usage") if isinstance(audit_meta.get("usage"), dict) else {}
    input_tokens = int(usage.get("total_input_tokens") or usage.get("total_tokens") or 0)
    latency_ms = int(audit_meta.get("latency_ms") or 0)
    # Link actual audit id to the independently checked official quote.
    # Never infer a historical call-to-prospect association by timestamp.
    payload.pop("_provider_audit", None)
    meta_obj = {
        "evidence_hash": evidence_hash,
        "provider_audit_id": provider_audit_id or None,
        "triage_engine": triage_engine,
        "provider_mode": (
            "gemini_decision" if triage_engine == "gemini_decision" else status.get("mode")
        ),
        "model": effective_model or None,
        "prompt_version": (
            "gemini-decision-v2"
            if triage_engine == "gemini_decision"
            else getattr(AIP, "PROSPECT_TRIAGE_PROMPT_VERSION", None)
        ),
    }
    if input_tokens > 0:
        meta_obj["input_tokens"] = input_tokens
    if latency_ms > 0:
        meta_obj["latency_ms"] = latency_ms
    conn.execute(
        """INSERT INTO prospect_evidence
           (id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,
            confidence,metadata_json,provenance,observed_at,created_at)
           VALUES(?,?,NULL,'provider_triage',?,?,?,?,?,?,?,?)""",
        (
            IdGen(conn, "prospect_evidence", "PEV").next(), candidate_id, source_url,
            "AI Provider prospect triage", json.dumps(payload, ensure_ascii=False),
            float(payload.get("confidence") or 0),
            json.dumps(meta_obj, ensure_ascii=False),
            "agent_provider_triage_v1", now, now,
        ),
    )
    return payload


def _provider_triage_decision(conn, candidate_id: str) -> dict:
    context, evidence_hash = _provider_triage_context(conn, candidate_id)
    if not context or not context.get("official_evidence"):
        return {
            "decision": "uncertain", "confidence": 0.0, "business_role": "unknown",
            "reason": "缺少可供 Provider 核验的官网证据。", "evidence_refs": [],
            "evidence_hash": evidence_hash, "provider_error": "no_official_evidence",
            "auto_nonbuyer": False, "auto_relevant": False,
        }
    cached = _cached_provider_triage(conn, candidate_id, evidence_hash)
    if cached:
        decision = str(cached.get("decision") or "uncertain")
        confidence = float(cached.get("confidence") or 0)
        valid_refs = _provider_triage_valid_refs(context, cached.get("evidence_refs") or [])
        cached["evidence_refs"] = valid_refs
        cached["auto_nonbuyer"] = decision == "nonbuyer" and confidence >= _PROVIDER_TRIAGE_NONBUYER_MIN and bool(valid_refs)
        cached["auto_relevant"] = decision == "relevant_buyer" and confidence >= _PROVIDER_TRIAGE_RELEVANT_MIN and bool(valid_refs)
        return cached
    # Fast Gemini Decision 1 pre-screening on official website evidence (Paid Tier):
    # resolves clear chemical relevant_buyer / nonbuyer cases without consuming heavy-LLM
    # quota; uncertain or peer-competitor cases fall through to the full AI Provider below.
    try:
        import gemini_decision_engine as _GDEC
        if _GDEC.available():
            cand = context.get("prospect") if isinstance(context.get("prospect"), dict) else {}
            ev_items = list(context.get("official_evidence") or [])
            excerpt_parts = [
                f"[{it.get('source_url') or ''}] {str(it.get('text') or '')[:900]}"
                for it in ev_items[:5]
                if str(it.get("text") or "").strip()
            ]
            if excerpt_parts:
                gdec = _GDEC.screen_prospect_website(
                    str(cand.get("company_name") or cand.get("name") or ""),
                    str(cand.get("domain") or ""),
                    str(cand.get("country") or ""),
                    "\n\n".join(excerpt_parts),
                )
                if gdec and gdec.get("decision") in {"relevant_buyer", "nonbuyer"}:
                    raw_refs = []
                    for it in ev_items[:3]:
                        u = str(it.get("source_url") or "").strip()
                        q = " ".join(str(it.get("text") or "").split())[:180].strip()
                        if u and q:
                            raw_refs.append({"source_url": u, "excerpt": q})
                    valid_refs = _provider_triage_valid_refs(context, raw_refs)
                    if valid_refs:
                        g_decision = str(gdec["decision"])
                        g_conf = float(gdec.get("confidence") or 0.0)
                        g_role = str(gdec.get("business_role") or "unknown")[:160]
                        g_reason = (
                            f"Gemini Decision 1 化工官网初筛：{g_role}（置信度 {g_conf:.2f}，"
                            f"买方合并概率 {gdec.get('buyer_total_prob', 0):.2f}，"
                            f"品类匹配 {gdec.get('product_fit_score', 0):.2f}/3，"
                            f"买家概率 {gdec.get('is_real_b2b_buyer_prob', 0):.2f}）"
                        )
                        result = {
                            "decision": g_decision,
                            "confidence": g_conf,
                            "business_role": g_role,
                            "reason": g_reason,
                            "evidence_refs": valid_refs,
                            "evidence_hash": evidence_hash,
                            "auto_nonbuyer": g_decision == "nonbuyer" and g_conf >= _PROVIDER_TRIAGE_NONBUYER_MIN,
                            "auto_relevant": g_decision == "relevant_buyer" and g_conf >= _PROVIDER_TRIAGE_RELEVANT_MIN,
                            "_provider_audit": {
                                "provider": "gemini_decision",
                                "model": gdec.get("model") or "gemini-decision-1",
                                "usage": gdec.get("usage") or {},
                                "latency_ms": int(gdec.get("latency_ms") or 0),
                            },
                        }
                        return _persist_provider_triage(conn, candidate_id, result, evidence_hash)
                    _GDEC.warn_rate_limited(
                        "triage_empty_valid_refs",
                        "Gemini Decision triage produced no valid_refs for candidate=%s; falling back",
                        candidate_id,
                    )
                    _GDEC.record_prospect_fallthrough()
    except Exception as _gdec_exc:
        try:
            import gemini_decision_engine as _GDEC_ERR
            _GDEC_ERR.warn_rate_limited(
                f"triage_exc_{type(_gdec_exc).__name__}",
                "Gemini Decision triage exception (%s) on candidate=%s; falling back cleanly",
                type(_gdec_exc).__name__,
                candidate_id,
            )
        except Exception:
            pass
    status = AIP.provider_status()
    if not status.get("configured"):
        return {
            "decision": "uncertain", "confidence": 0.0, "business_role": "unknown",
            "reason": "AI Provider 当前不可用，无法完成自动客户类型复核。", "evidence_refs": [],
            "evidence_hash": evidence_hash, "provider_error": "provider_unavailable",
            "auto_nonbuyer": False, "auto_relevant": False,
        }
    try:
        raw = AIP.classify_prospect(context)
    except AIP.ProviderQuotaError:
        return {"decision":"uncertain","confidence":0.0,"business_role":"unknown","reason":"provider_quota_wait","evidence_refs":[],"evidence_hash":evidence_hash,"provider_error":"provider_quota_wait","auto_nonbuyer":False,"auto_relevant":False}
    except Exception as exc:
        return {
            "decision": "uncertain", "confidence": 0.0, "business_role": "unknown",
            "reason": f"AI Provider 客户类型复核失败：{exc}", "evidence_refs": [],
            "evidence_hash": evidence_hash, "provider_error": str(exc),
            "auto_nonbuyer": False, "auto_relevant": False,
        }
    decision = str(raw.get("decision") or "uncertain").strip()
    if decision not in {"relevant_buyer", "nonbuyer", "uncertain"}:
        decision = "uncertain"
    try:
        confidence = max(0.0, min(1.0, float(raw.get("confidence") or 0)))
    except Exception:
        confidence = 0.0
    valid_refs = _provider_triage_valid_refs(context, raw.get("evidence_refs") or [])
    if decision != "uncertain" and not valid_refs:
        decision = "uncertain"
    result = {
        "decision": decision,
        "confidence": confidence,
        "business_role": str(raw.get("business_role") or "unknown").strip()[:160],
        "reason": str(raw.get("reason") or "").strip()[:1200],
        "evidence_refs": valid_refs,
        "evidence_hash": evidence_hash,
        "auto_nonbuyer": decision == "nonbuyer" and confidence >= _PROVIDER_TRIAGE_NONBUYER_MIN and bool(valid_refs),
        "auto_relevant": decision == "relevant_buyer" and confidence >= _PROVIDER_TRIAGE_RELEVANT_MIN and bool(valid_refs),
        "_provider_audit":raw.get("_provider_audit") if isinstance(raw.get("_provider_audit"),dict) else None,
    }
    return _persist_provider_triage(conn, candidate_id, result, evidence_hash)


def _append_provider_triage_notice(conn, candidate_id: str, triage: dict) -> None:
    row = conn.execute(
        "SELECT id,body FROM crm_notifications WHERE dedupe_key=? ORDER BY id DESC LIMIT 1",
        (_initial_ai_notice_key(candidate_id),),
    ).fetchone()
    if not row:
        return
    marker = "Provider客户类型复核："
    body = str(row["body"] or "")
    if marker in body:
        return
    decision_label = {
        "relevant_buyer": "相关采购/评估角色",
        "nonbuyer": "非目标客户",
        "uncertain": "仍不确定",
    }.get(str(triage.get("decision") or ""), "仍不确定")
    extra = (
        f" {marker}{decision_label}，置信度 {float(triage.get('confidence') or 0):.2f}；"
        f"{str(triage.get('reason') or '').strip() or '无补充理由'}。"
    )
    conn.execute(
        "UPDATE crm_notifications SET body=?,updated_at=? WHERE id=?",
        (body + extra, now_str(), row["id"]),
    )


def _obvious_unrelated_nonbuyer(conn, candidate_id: str) -> dict | None:
    """Fail closed only when official evidence strongly describes an unrelated industry.

    This is intentionally narrower than buyer-fit=unknown: ambiguous polymer/chemical
    companies must stay reviewable rather than being auto-rejected.
    """
    row = conn.execute(
        "SELECT buyer_fit,company_type FROM prospect_candidates WHERE id=?",
        (candidate_id,),
    ).fetchone()
    if not row:
        return None
    # Do not trust a historical positive buyer_fit blindly here: the purpose of
    # this guard is to correct legacy false positives using stronger official-site
    # industry evidence. Relevant polymer/chemical terms below protect real buyers.
    text = " ".join(_official_evidence_text(conn, candidate_id).lower().split())
    if not text:
        return None
    relevant = (
        "polymer", "plastic", "resin", "masterbatch", "compounder", "compounding",
        "chemical distributor", "chemical trading", "polymer additives", "plastic additives",
        "antioxidant", "uv stabilizer", "light stabilizer", "flame retardant",
        "coating", "adhesive", "rubber", "wire and cable", "cable compound",
    )
    # Ignore JSON/search boilerplate and use strong industrial context rather than
    # generic words such as "distributor".  This also prevents software "apps"
    # from becoming evidence for the APP flame-retardant grade.
    relevant_hits = {x for x in relevant if x in text}
    if relevant_hits:
        return None
    unrelated_groups = {
        "it_software_network": (
            "application software", "software solutions", "networking", "network security",
            "server", "servers", "nas storage", "cloud virtualization", "cloud - virtualization",
            "it services", "it maintenance", "firewall", "managed switch", "google workspace",
            "creative cloud", "point of sale", "pos point of sales",
        ),
        "consulting_service": (
            "market research", "consulting services", "consultancy", "business consulting",
            "market entry support",
        ),
        "marketplace_directory": (
            "add listing", "supplier directory", "b2b directory", "browse categories",
            "verified listings", "free to browse", "amazon fba", "ecommerce calculators",
            "find trusted wholesale suppliers", "wholesale suppliers & distributors",
            "supplier sourcing", "supplier lists",
        ),
    }
    for kind, signals in unrelated_groups.items():
        hits = sorted({x for x in signals if x in text})
        if len(hits) >= 3:
            return {
                "kind": kind,
                "signals": hits[:8],
                "reason": "官网证据明确属于无关行业（" + "、".join(hits[:5]) + "），与洛可聚合物添加剂采购场景不匹配",
            }
    return None


def _review_triage_set_hold(
    conn, candidate_id: str, *, days: int, reason: str, outcome: str,
) -> dict:
    before_row = conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    if not before_row:
        return {"action": "missing_candidate", "candidate_id": candidate_id}
    before = dict(before_row)
    now = datetime.datetime.fromisoformat(now_str()[:19])
    review_at = (now + datetime.timedelta(days=max(1, int(days)))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    clean_reason = str(reason or "Agent review triage deferred").strip()[:500]
    stamp = now_str()
    conn.execute(
        """UPDATE prospect_candidates
           SET discovery_status='on_hold',next_contact_review_at=?,hold_reason=?,
               contact_research_status='review_triaged',contact_research_outcome=?,
               last_contact_research_at=?,updated_at=?
           WHERE id=? AND discovery_status<>'promoted_to_crm'""",
        (review_at, clean_reason, outcome, stamp, stamp, candidate_id),
    )
    after_row = conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    if after_row:
        SV.log_changes(
            conn, "prospect_candidates", candidate_id, before, dict(after_row),
            reason="Agent review-triage 自动转低频/延期", actor="agent_review_triage",
        )
    return {
        "action": "deferred", "candidate_id": candidate_id,
        "next_contact_review_at": review_at, "reason": clean_reason,
        "outcome": outcome,
    }


def _review_triage_reject(conn, candidate_id: str, *, reason: str, outcome: str) -> dict:
    before_row = conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    if not before_row:
        return {"action": "missing_candidate", "candidate_id": candidate_id}
    before = dict(before_row)
    clean_reason = str(reason or "Agent review triage rejected").strip()[:500]
    stamp = now_str()
    conn.execute(
        """UPDATE prospect_candidates
           SET discovery_status='rejected',next_contact_review_at=NULL,
               hold_reason=?,review_priority=0,review_tier='low',
               review_priority_reason=?,contact_research_status='review_triaged',
               contact_research_outcome=?,last_contact_research_at=?,updated_at=?
           WHERE id=? AND discovery_status<>'promoted_to_crm'""",
        (clean_reason, clean_reason, outcome, stamp, stamp, candidate_id),
    )
    after_row = conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    if after_row:
        SV.log_changes(
            conn, "prospect_candidates", candidate_id, before, dict(after_row),
            reason="Agent review-triage 自动淘汰", actor="agent_review_triage",
        )
    return {
        "action": "rejected", "candidate_id": candidate_id,
        "reason": clean_reason, "outcome": outcome,
    }


def _review_triage_accept_ready_contacts(candidate_id: str) -> list[str]:
    conn = get_conn()
    try:
        rows = [dict(r) for r in conn.execute(
            """SELECT * FROM prospect_contacts
               WHERE candidate_id=? AND verification_status<>'rejected'
               ORDER BY confidence DESC,created_at,id""",
            (candidate_id,),
        ).fetchall()]
        ready_ids = [
            str(row["id"]) for row in rows
            if row.get("verification_status") != "accepted" and _strict_auto_accept(row)
        ]
    finally:
        conn.close()
    accepted = []
    for contact_id in ready_ids:
        try:
            RD.accept_prospect_contact(candidate_id, contact_id)
            accepted.append(contact_id)
        except Exception:
            # One malformed candidate must not poison the bounded triage lane.
            continue
    return accepted


def _review_triage(candidate_id: str) -> dict:
    """Bounded no-outreach convergence for exhausted Prospect review backlog.

    Possible outcomes are: become recommended/gateway, deterministic/provider
    reject, short automatic retry, or low-frequency hold. Nothing here creates
    or sends customer-facing content.
    """
    accepted = _review_triage_accept_ready_contacts(candidate_id)
    current = next((x for x in _prospect_items([candidate_id]) if x.get("id") == candidate_id), None)
    if current and current.get("agent_state") in {"recommended", "gateway"}:
        return {
            "action": "resolved_contact", "candidate_id": candidate_id,
            "state_after": current["agent_state"], "accepted_contact_ids": accepted,
            "created_outbox": False,
        }

    if current and current.get("agent_state") == "category_review":
        return {"action":"resolved_application_evidence","candidate_id":candidate_id,"state_after":"category_review","created_outbox":False}

    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)
        ).fetchone()
        if not row:
            return {"action": "missing_candidate", "candidate_id": candidate_id}
        candidate = dict(row)
        if candidate.get("crm_customer_id") or candidate.get("discovery_status") in {"promoted_to_crm", "rejected"}:
            return {
                "action": "already_terminal", "candidate_id": candidate_id,
                "state_after": "processed", "created_outbox": False,
            }

        identity = PDS.company_identity_quality(
            candidate.get("company_name"), candidate.get("domain")
        )
        if identity.get("platform_signal"):
            result = _review_triage_reject(
                conn, candidate_id,
                reason=str(identity.get("reason") or "目录/Marketplace 不是目标公司"),
                outcome="rejected_platform_identity",
            )
            conn.commit()
            return {**result, "identity": identity, "state_after": "processed", "created_outbox": False}

        unrelated = _obvious_unrelated_nonbuyer(conn, candidate_id)
        if unrelated:
            result = _review_triage_reject(
                conn, candidate_id, reason=unrelated["reason"],
                outcome="rejected_nonbuyer",
            )
            conn.commit()
            return {**result, "nonbuyer": unrelated, "state_after": "processed", "created_outbox": False}

        # A suspicious page-title identity is not enough evidence to reject a
        # potentially real company. Move it out of the hot backlog and revisit
        # later instead of asking the user to repair search-engine noise.
        if identity.get("suspicious"):
            result = _review_triage_set_hold(
                conn, candidate_id, days=30,
                reason=str(identity.get("reason") or "公司主体身份仍不确定"),
                outcome="identity_unresolved_low_frequency",
            )
            conn.commit()
            return {**result, "identity": identity, "state_after": "deferred", "created_outbox": False}

        wa_candidates = PWL.candidate_lookup_candidates(conn, candidate_id)
        # WA registration is optional. Never access Luoke's bridge from Lanjing.
        if CRS.active_company() == 'LANJING' and not CRS.whatsapp_transport_ready():
            wa_candidates = []
        if wa_candidates:
            chosen = wa_candidates[0]
            try:
                wa_result = PWL.queue_contact(
                    conn, candidate_id, chosen["prospect_contact_id"]
                )
            except Exception as exc:
                # Contact-level WA failure must not mask independently verified
                # official email or the Provider business classification.
                conn.commit()
                wa_result = {"status": "error", "reason": str(exc)[:240]}
            conn.commit()
            # Pending/unavailable/error are WA-channel states, not a reason
            # to stop official-site/Provider review of the prospect.
            if str(wa_result.get("status") or "") in {"registered", "already_whatsapp"}:
                fresh = conn.execute(
                    "SELECT * FROM prospect_contacts WHERE id=? AND candidate_id=?",
                    (chosen["prospect_contact_id"], candidate_id),
                ).fetchone()
                if fresh and _strict_auto_accept(dict(fresh)):
                    conn.execute(
                        """UPDATE prospect_contacts
                           SET verification_status='accepted',
                               verification_reason='Agent review-triage: official WhatsApp registration confirmed',
                               updated_at=? WHERE id=? AND candidate_id=?""",
                        (now_str(), chosen["prospect_contact_id"], candidate_id),
                    )
                    PSS.recalculate(conn, candidate_id)
                    conn.commit()
                    current_after_wa = next(
                        (x for x in _prospect_items([candidate_id]) if x.get("id") == candidate_id), None
                    )
                    if current_after_wa and current_after_wa.get("agent_state") in {"recommended", "gateway"}:
                        return {
                            "action": "resolved_whatsapp_gateway",
                            "candidate_id": candidate_id,
                            "accepted_contact_ids": [chosen["prospect_contact_id"]],
                            "wa_lookup": wa_result,
                            "state_after": current_after_wa["agent_state"],
                            "created_outbox": False,
                        }

        triage = _provider_triage_decision(conn, candidate_id)
        if triage.get("auto_nonbuyer"):
            result = _review_triage_reject(
                conn, candidate_id,
                reason=(
                    f"Provider 官网复核判断为非目标客户（{triage.get('business_role') or 'unknown'}，"
                    f"置信度 {float(triage.get('confidence') or 0):.2f}）："
                    f"{triage.get('reason') or '官网证据不支持聚合物添加剂采购角色'}"
                ),
                outcome="provider_nonbuyer",
            )
            conn.commit()
            return {**result, "provider_triage": triage, "state_after": "processed", "created_outbox": False}

        if triage.get("provider_error") == "no_official_evidence":
            # No model request can resolve a missing original company page.
            # Route to the CRM's bounded evidence-first recovery lane, NOT a
            # one-day Provider retry. Preserve the existing two-pass research
            # limit and never release the hold merely from a search snippet.
            result = _review_triage_set_hold(
                conn, candidate_id, days=30,
                reason="尚无可核验的官网原始页面；等待有界官方来源补证，不重试 Provider",
                outcome="official_evidence_missing",
            )
            conn.commit()
            return {**result, "provider_triage":triage,
                    "state_after":"deferred", "created_outbox":False}
        if triage.get("provider_error")=="provider_quota_wait":
            conn.commit()
            return {"action":"provider_quota_wait","candidate_id":candidate_id,"provider_triage":triage,"created_outbox":False}
        if triage.get("provider_error"):
            result = _review_triage_set_hold(
                conn, candidate_id, days=1,
                reason=f"Provider review triage 暂不可用：{triage.get('provider_error')}",
                outcome="provider_retry",
            )
            conn.commit()
            return {**result, "provider_triage": triage, "state_after": "deferred", "created_outbox": False}

        if triage.get("auto_relevant"):
            # Only clear historical WA holds when an independently accepted
            # official-domain email channel already exists. No promotion bypass.
            if candidate.get('discovery_status') == 'on_hold' and candidate.get('contact_research_outcome') in {'wa_lookup_retry', 'wa_lookup_pending'}:
                independent_email = any(
                    PWL._same_official_domain(c.get('source_url'), candidate.get('domain'), candidate.get('website'))
                    and (c.get('is_gateway') or c.get('role_type') in RELEVANT_ROLES)
                    for c in (dict(r) for r in conn.execute(
                        "SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted' AND COALESCE(TRIM(email),'')<>'' AND source_type LIKE 'company_%'",
                        (candidate_id,),
                    ))
                )
                if independent_email:
                    before = dict(conn.execute('SELECT * FROM prospect_candidates WHERE id=?', (candidate_id,)).fetchone())
                    conn.execute(
                        """UPDATE prospect_candidates SET discovery_status='discovered',hold_reason=NULL,
                           next_contact_review_at=NULL,contact_research_outcome='wa_optional_independent_email_verified',
                           updated_at=? WHERE id=? AND discovery_status='on_hold' AND crm_customer_id IS NULL""",
                        (now_str(), candidate_id),
                    )
                    after = dict(conn.execute('SELECT * FROM prospect_candidates WHERE id=?', (candidate_id,)).fetchone())
                    SV.log_changes(conn, 'prospect_candidates', candidate_id, before, after,
                                   reason='AQ-01: independent accepted email allows WA-only hold release',
                                   actor='aq01_wa_decoupling')
            fresh = dict(conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(candidate_id,)).fetchone())
            # R3: When AI source-bound semantic triage confirms relevant_buyer for
            # a candidate stuck in buyer_fit='unknown', persist the verified buyer_fit
            # with full audit trail instead of leaving explicit-grade candidates in limbo.
            if str(fresh.get("buyer_fit") or "unknown") == "unknown":
                inferred_fit = (
                    "distributor_buyer"
                    if str(fresh.get("company_type") or "").lower() in {"distributor", "trader", "trading"}
                    else "target_buyer"
                )
                before_fit = dict(fresh)
                fit_reason = str(triage.get("reason") or "AI source-bound semantic triage confirmed relevant polymer buyer")[:240]
                conn.execute(
                    """UPDATE prospect_candidates
                       SET buyer_fit=?, buyer_fit_reason=?, updated_at=?
                       WHERE id=? AND COALESCE(buyer_fit,'unknown')='unknown' AND crm_customer_id IS NULL""",
                    (inferred_fit, fit_reason, now_str(), candidate_id),
                )
                fresh = dict(conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(candidate_id,)).fetchone())
                SV.log_changes(conn, "prospect_candidates", candidate_id, before_fit, fresh,
                               reason="Provider source-bound triage resolved unknown buyer_fit",
                               actor="provider_review_triage")
            if _category_evidence_handoff(conn,fresh)=="category_review":
                conn.commit()
                return {"action":"resolved_application_evidence","candidate_id":candidate_id,"provider_triage":triage,"state_after":"category_review","created_outbox":False}
            guard = PPS.promotion_guard(conn, candidate_id)
            if guard.get("automatic_can_promote"):
                conn.commit()
                return {
                    "action": "resolved_buyer_fit_ready_for_promotion",
                    "candidate_id": candidate_id,
                    "provider_triage": triage,
                    "promotion_guard": guard,
                    "state_after": "promotion_ready",
                    "created_outbox": False,
                }
            accepted_gateways = guard.get("accepted_gateway_contacts") or []
            blockers = [
                str(x).strip() for x in (
                    (guard.get("hard_blocks") or []) + (guard.get("override_blocks") or [])
                ) if str(x).strip()
            ]
            if accepted_gateways:
                blocker_text = "；".join(blockers[:3]) or "Agent 自动推进条件尚未完全满足"
                hold_reason = (
                    "Provider 已确认与聚合物添加剂采购/评估相关，且已有 accepted 官网转介入口；"
                    f"但 Promotion Guard 尚未满足：{blocker_text}。转 30 天低频复核。"
                )
                outcome = "relevant_gateway_guard_blocked"
            else:
                hold_reason = (
                    "Provider 已确认与聚合物添加剂采购/评估相关，但经过有界联系人研究后"
                    "仍无可安全首触达的已验证联系人；转 30 天低频复核。"
                )
                outcome = "relevant_no_verified_contact"
            result = _review_triage_set_hold(
                conn, candidate_id, days=30,
                reason=hold_reason,
                outcome=outcome,
            )
            conn.commit()
            return {
                **result, "provider_triage": triage, "promotion_guard": guard,
                "state_after": "deferred", "created_outbox": False,
            }

        result = _review_triage_set_hold(
            conn, candidate_id, days=30,
            reason=(
                "官网/Provider 证据仍不足以安全判断采购相关性；不转人工、不继续高频抓取，"
                "30 天后仅在有新证据时复核。"
            ),
            outcome="uncertain_low_frequency",
        )
        conn.commit()
        return {**result, "provider_triage": triage, "state_after": "deferred", "created_outbox": False}
    finally:
        conn.close()


def _auto_close_unrelated_initial(conn, customer_id: str, candidate_id: str, decision: dict) -> dict:
    reason = str(decision.get("reason") or "官网证据明确为非目标行业")
    conn.execute(
        """UPDATE prospect_candidates
           SET discovery_status='rejected',hold_reason=?,review_priority=0,review_tier='low',
               review_priority_reason=?,updated_at=?
           WHERE id=?""",
        ("Agent自动停止首触达：" + reason, reason, now_str(), candidate_id),
    )
    closed = _clear_initial_human_gate(conn, customer_id, candidate_id, reason)
    _resolve_initial_ai_alert(conn, candidate_id)
    return {"auto_rejected": True, "reason": reason, "closed_human_gates": closed}


def _ensure_provider_wait_task(
    conn, customer_id: str, candidate_id: str, channel: str, reason: str,
    ai_result: dict | None = None, state: str | None = None,
) -> str:
    """Persist a retryable Provider failure without creating substitute copy."""
    marker = f"agent_source=prospect:{candidate_id}:initial-provider-wait"
    existing = conn.execute(
        """SELECT * FROM tasks WHERE customer_id=? AND status='open' AND note LIKE ?
           ORDER BY id LIMIT 1""",
        (customer_id, "%" + marker + "%"),
    ).fetchone()
    if (ai_result or {}).get("failure_kind")=="provider_quota_wait":
        if existing:return existing["id"]
        due=now_str()
        note=(f"{marker}\nagent_channel={channel}\nprovider_retryable=1\n"
              f"agent_initial_state={state or ''}\nprovider_attempts=0\nquota_wait=1")
        return C.add_structured_task(conn,IdGen(conn,"tasks","TSK"),customer_id,
            action="等待 Provider 额度恢复后准备原首封",due_date=due,kind="waiting",
            priority="A",note=note,is_send=0,task_type="provider_retry",
            trigger_type="retry_due",trigger_at=due,attempt_index=0,max_attempts=3,
            requires_approval=True,policy={"channel":channel,"allow_channel_switch":False,"requires_approval":True},
            next_worker_at=due)
    attempts = int((ai_result or {}).get("provider_attempts") or 0)
    errors = (ai_result or {}).get("provider_errors") or []
    note = (
        f"{marker}\nagent_channel={channel}\nprovider_retryable=1\n"
        f"agent_initial_state={state or ''}\n"
        f"provider_attempts={attempts}\n原因：{reason}\n"
        "Provider 已完成本轮有限重试但仍未返回可用结果；未生成任何替代草稿，"
        "未批准、未排程、未发送。保留此记录供后续 Agent 再次请求真实 Provider 结果。"
    )
    if errors:
        note += "\nprovider_errors=" + json.dumps(errors[-3:], ensure_ascii=False)
    if existing:
        tid = existing["id"]
        conn.execute(
            """UPDATE tasks SET kind='waiting',priority='A',is_send=0,
                      action='等待 Provider 恢复后重新获取个性化首触达结果',
                      due_date=?,note=?,updated_at=? WHERE id=?""",
            (now_str(), note, now_str(), tid),
        )
        TGS.upsert_gate(
            conn, task_id=tid, gate_type="provider_failure",
            gate_source="agent_initial_provider",
            evidence={
                "candidate_id": candidate_id, "channel": channel,
                "reason": reason, "provider_attempts": attempts,
                "provider_errors": errors[-3:],
            },
            actor="agent",
        )
        return tid
    due = now_str()
    rule_channel = channel if channel in {"email", "whatsapp"} else "any"
    tid = C.add_structured_task(
        conn, IdGen(conn, "tasks", "TSK"), customer_id,
        action="等待 Provider 恢复后重新获取个性化首触达结果",
        due_date=due, kind="waiting", priority="A", note=note, is_send=0,
        task_type="provider_retry", trigger_type="retry_due", trigger_at=due,
        attempt_index=attempts, max_attempts=max(3, attempts + 1),
        requires_approval=True,
        policy={
            "channel": rule_channel,
            "allow_channel_switch": False,
            "requires_approval": True,
        },
        next_worker_at=due,
    )
    TGS.upsert_gate(
        conn, task_id=tid, gate_type="provider_failure",
        gate_source="agent_initial_provider",
        evidence={
            "candidate_id": candidate_id, "channel": channel,
            "reason": reason, "provider_attempts": attempts,
            "provider_errors": errors[-3:],
        },
        actor="agent",
    )
    return tid


def _initial_ai_notice_key(candidate_id: str) -> str:
    return f"agent-initial-ai:{candidate_id}"


def _persist_initial_ai_alert(
    conn, customer: dict, candidate_id: str, channel: str, ai_result: dict, *, repository=None
) -> dict:
    failure_kind = str(ai_result.get("failure_kind") or "provider_error")
    blocked = str(ai_result.get("blocked") or "AI 个性化首轮开发失败").strip()
    provider = ai_result.get("provider") or {}
    model = provider.get("effective_model") or provider.get("model") or "未解析模型"
    if failure_kind == "safety_block":
        severity = "warning"
        title = "AI 首轮开发文案被安全检查拦截"
    elif failure_kind == "provider_unavailable":
        severity = "error"
        title = "AI 首轮开发 Provider 不可用"
    else:
        severity = "error"
        title = "AI 首轮开发调用失败"
    if failure_kind == "provider_error":
        disposition = "系统已完成本轮有限重试，仍未取得 Provider 结果；进入等待/异常，不生成替代草稿"
    elif failure_kind == "provider_unavailable":
        disposition = "Provider 当前不可用；进入等待/异常，不生成替代草稿"
    else:
        disposition = "文案安全检查未通过；转入人工门禁"
    body = (
        f"客户：{customer.get('name') or customer.get('id')}；渠道：{channel}；"
        f"模型：{model}；{blocked}。{disposition}；不会批准、排程或发送。"
    )
    return NS.upsert_notification(
        conn,
        dedupe_key=_initial_ai_notice_key(candidate_id),
        kind="agent_ai_failure" if failure_kind != "safety_block" else "agent_ai_safety_block",
        severity=severity,
        title=title,
        body=body,
        customer_id=customer.get("id"),
        **({"repository":repository} if repository is not None else {}),
    )


def _resolve_initial_ai_alert(conn, candidate_id: str, *, repository=None) -> bool:
    return NS.resolve_notification(conn, _initial_ai_notice_key(candidate_id),**({"repository":repository} if repository is not None else {}))


def _verify_email(conn, contact: dict) -> dict:
    if not contact.get("email"):
        return {"result": None}
    res = EC.check(contact.get("email"), check_mx=True)
    release_temp_dnd = (
        res.get("result") == "通过"
        and res.get("mx_status") == "ok"
        and _temporary_research_dnd(contact)
    )
    conn.execute(
        """UPDATE contacts SET email_mx=?,verify_result=?,verify_note=?,verified_at=?,
                   is_do_not_send=CASE
                     WHEN ?=1 THEN 0
                     WHEN ? IN ('无MX','语法非法') THEN 1
                     ELSE is_do_not_send
                   END
           WHERE id=?""",
        (
            1 if res.get("mx_status") == "ok" else (0 if res.get("mx_status") == "none" else None),
            res.get("result"), res.get("note"), now_str(),
            1 if release_temp_dnd else 0, res.get("result"), contact["id"],
        ),
    )
    return {**res, "released_temporary_dnd": bool(release_temp_dnd)}


def _approval_reserve_check(
    conn, channel: str, approval_limits: dict | None, customer_id=None
) -> dict:
    if not approval_limits:
        return {"allowed": True, "block_reason": None}
    owner=ABS.owner_for(conn,customer_id) if customer_id and ABS.CONFIG.enabled(conn) else None
    snap = ABS.snapshot(conn,owner_user_id=owner)
    return _approval_reserve_from_snapshot(snap,channel,approval_limits)


def _approval_reserve_from_snapshot(snap,channel,approval_limits):
    """Original reserve arithmetic, also usable with transactional PG counts."""
    if not approval_limits:return {"allowed":True,"block_reason":None}
    counts = snap.get("counts") or {}
    # New daily-acquisition plans transmit reserves, not aggregate ceilings.
    if "reserve_total" in approval_limits and snap["scope"]=="accounts_aggregate":
        return {**snap,"allowed":False,"block_reason":"approval_owner_unassigned_or_changed",
                "block_reasons":["approval_owner_unassigned_or_changed"],"approval_limits":dict(approval_limits)}
    if "reserve_total" in approval_limits:
        max_total=None if snap["caps"]["total"] is None else max(0,snap["caps"]["total"]-approval_limits["reserve_total"])
        max_channel=max(0,snap["caps"][channel]-approval_limits.get("reserve_"+channel,0))
    else:
        max_total = None if snap["caps"]["total"] is None else approval_limits.get("total")
        max_channel = approval_limits.get(channel)
    reasons = []
    if max_total is not None and int(counts.get("total") or 0) >= int(max_total):
        reasons.append("daily_acquisition_total_reserve")
    if max_channel is not None and int(counts.get(channel) or 0) >= int(max_channel):
        reasons.append(f"daily_acquisition_{channel}_reserve")
    return {
        **snap,
        "allowed": not reasons,
        "block_reason": reasons[0] if reasons else None,
        "block_reasons": reasons,
        "approval_limits": dict(approval_limits),
    }


def _email_draft_metadata(ai_draft,timing):
    metadata=ai_draft.get("metadata") or {}
    schedule_pending=not bool(timing.get("send_at_beijing"))
    metadata=dict(metadata)
    if schedule_pending:
        metadata["send_schedule_pending_timezone"]=True
        metadata["send_schedule_note"]=str(timing.get("note") or "")[:160]
    else:
        metadata.pop("send_schedule_pending_timezone",None)
        if timing.get("local"):
            metadata["planned_client_local"]=timing["local"]
        if timing.get("tz"):
            metadata["local_timezone"]=timing["tz"]
        if timing.get("note"):
            metadata["local_send_reason"]=str(timing["note"])[:200]
        if timing.get("inferred_tz"):
            metadata["tz_inferred"]=True
        if timing.get("tz_source"):
            metadata["tz_source"]=str(timing["tz_source"])[:80]
        if timing.get("fallback_default"):
            metadata["schedule_fallback_default"]=True
    if ai_draft.get("sender_binding"):
        metadata["sender_binding"]=dict(ai_draft["sender_binding"])
    return metadata


def _canonical_email_copy(authored):
    body=LBC.ensure_email_signature(authored)
    return body,LBC.ensure_email_html_signature(body)


def _canonical_email_fields(contact,ai_draft,timing,body,html):
    draft={
        "to_addr":contact.get("email") or "",
        "cc":"",
        "subject":str(ai_draft.get("subject") or "").strip(),
        "body_text":body,
        "body_html":html,
        "attachments_json":"[]",
        "send_at_beijing":timing["send_at_beijing"],
    }
    draft["content_hash"]=EOS.compute_content_hash(draft)
    return draft


from ai_mail_validation_log import audited as _audit_ai_mail
@_audit_ai_mail("canonical_outbox", persist=True)
def _create_email_draft(
    conn, customer: dict, contact: dict, task_id: str, candidate_id: str,
    state: str, ai_draft: dict, *,
    approval_limits: dict | None = None,
    actor: str = "agent",
    reuse_review_id: str | None = None,
    repository=None,
) -> dict:
    if repository is not None:
        if repository.conn is not conn or actor!="lanjing_intake_trial_worker" or state!="not_contacted" or reuse_review_id or approval_limits:
            raise PermissionError("Isolated ordinary Intake draft constructor only")
        repository.check_trial_draft(customer,contact,task_id,ai_draft)
    existing = repository.existing_task_draft(task_id) if repository else conn.execute(
        """SELECT * FROM email_outbox WHERE task_id=? AND status NOT IN ('sent','cancelled')
           ORDER BY updated_at DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    if existing and (not reuse_review_id or existing["id"]!=reuse_review_id):
        return {"channel": "email", "outbox_id": existing["id"], "created": False}
    # A final common guard for new autonomous, non-threaded cold outreach.
    # Do not reroute replies, existing sent threads, owner/manual drafts or
    # in-place revisions. This is NOT a send/approval prohibition.
    if state == "not_contacted" and not reuse_review_id and actor not in (
            "web", "manual", "employee", "employee_workspace"):
        from lanjing_generic_recipient_review import before_new_cold_draft
        from lanjing_generic_recipient_review import mailbox_kind_for_customer
        candidate_email=str(contact.get("email") or "")
        if candidate_email and not (repository.customer_sent(customer["id"]) if repository else conn.execute(
                """SELECT 1 FROM email_outbox
                   WHERE customer_id=? AND status IN ('sent','sent_archive_failed')
                   LIMIT 1""",(customer["id"],)).fetchone()):
            owner_authorized_info=(
                actor=="lanjing_intake_trial_worker"
                and (ai_draft.get("metadata") or {}).get(
                    "owner_manual_generic_override") is True
                and mailbox_kind_for_customer(
                    conn,customer["id"],candidate_email,repository=repository)=="info"
                and bool(repository.manual_trial(customer["id"]) if repository else conn.execute(
                    """SELECT 1 FROM crm_intake_trial_jobs WHERE customer_id=?
                       AND stage='manual_first_touch_authorized'""",
                    (customer["id"],)).fetchone())
            )
            if not owner_authorized_info:
                generic_review=before_new_cold_draft(
                    conn,customer["id"],candidate_email,repository=repository)
                if not generic_review["allowed"]:
                    return {"channel":"email","created":False,
                            "blocked":"better_contact_requires_review",
                            "recipient_review":generic_review}
    if reuse_review_id:
        if actor!="lanjing_intake_trial_worker":
            return {"channel":"email","created":False,"blocked":"inplace_actor_not_allowed"}
        import lanjing_inplace_grade_recovery as INPLACE
        revision=("natural" if (ai_draft.get("metadata") or {}).get(
            "inplace_natural_quality_revision") else "grade")
        if reuse_review_id!=INPLACE.SOURCE_ID or not INPLACE.eligible(
                conn,claimed=True,revision=revision):
            return {"channel":"email","created":False,"blocked":"inplace_source_invalid"}
    # All autonomously generated Lanjing customer email drafts must contain
    # a real AI Provider result. Template-only routes fail closed; a human can
    # still edit an existing approval draft in the normal UI.
    if LBC.PUBLIC_BRAND=="lanjing":
        origin=ai_draft.get("provider") or {}
        if (origin.get("mode") not in ("codex","http","antigravity")
                or not str(ai_draft.get("subject") or "").strip()
                or not str(ai_draft.get("body") or "").strip()):
            return {"channel":"email","created":False,
                    "blocked":"ai_provider_required_no_template"}
        # AI was generated asynchronously. Detect customer transfer or an
        # unscoped old Alex prompt before creating any pending mail record.
        import multi_sales_email_policy as PERSONAL_SCOPE
        if PERSONAL_SCOPE.native_employee_drafts_enabled():
            current_owner=PERSONAL_SCOPE._new_draft_owner(conn,customer["id"],repository=repository.identity_store if repository else None)
            expected=ai_draft.get("sender_binding") or {}
            # The unified 4193 cutover makes Alex a native employee too.
            # Reject a missing pre-Provider snapshot BEFORE outbox insertion.
            personal_required=bool(current_owner and
                (current_owner!="usr_alex" or PERSONAL_SCOPE.legacy_alex_retired()))
            if personal_required and (expected.get("user_id")!=current_owner
                    or not expected.get("mailbox_account_id")
                    or not expected.get("signature_hash")):
                return {"channel":"email","created":False,
                        "blocked":"personal_ai_sender_snapshot_stale"}
            if expected and expected.get("user_id")!=current_owner:
                return {"channel":"email","created":False,
                        "blocked":"personal_ai_customer_owner_changed"}
            if expected:
                try:
                    now_sender=PERSONAL_SCOPE.ai_sender_context(
                        conn,customer["id"],repository=repository.identity_store if repository else None)
                except Exception:
                    return {"channel":"email","created":False,
                            "blocked":"personal_ai_mailbox_changed"}
                if (not now_sender or any(
                    now_sender[k]!=expected.get(k)
                    for k in ("user_id","mailbox_account_id","signature_hash"))):
                    return {"channel":"email","created":False,
                            "blocked":"personal_ai_mailbox_changed"}
    lifecycle = CLS.automatic_outreach_guard(conn, customer["id"],repository=repository.lifecycle if repository else None)
    if not lifecycle["allowed"]:
        return {
            "channel": "email",
            "blocked": lifecycle["blocked"],
            "lifecycle": lifecycle,
            "created": False,
        }
    # Draft creation is NOT an act of scheduling or sending. Missing/ambiguous
    # geography must never discard expensive Provider work or convert a buyer
    # to a human research hold. Store an unscheduled review draft instead.
    # The local-hours approval and physical dispatch gates still require
    # a verified IANA zone and a fresh valid recipient-local workday slot.
    _expected_sender = ai_draft.get("sender_binding") or {}
    try:
        timing = _safe_send_time(
            customer,
            "email",
            conn=conn,
            mailbox_account_id=_expected_sender.get("mailbox_account_id"),
            owner_user_id=_expected_sender.get("user_id") or customer.get("owner_user_id"),
            exclude_email_id=reuse_review_id,
            to_addr=contact.get("email"),
        )
    except TypeError:
        timing = _safe_send_time(customer, "email")

    # Native multi-employee drafts use the SAME approval cap per customer
    # owner, never a shared global pool where Alex's backlog starves Iris.
    # The customer owner is canonical, not an untrusted web/email actor.
    import multi_sales_email_policy as PERSONAL_APPROVAL
    budget_owner=(PERSONAL_APPROVAL._new_draft_owner(conn,customer["id"],repository=repository.identity_store if repository else None)
                  if PERSONAL_APPROVAL.native_employee_drafts_enabled()
                  else None)
    budget = ABS.check(conn, "email", acquire_write_lock=True,
                       owner_user_id=budget_owner,customer_id=customer["id"],repository=repository.approval_store() if repository else None)
    # The owner explicitly requested exactly six known signed no-SMTP
    # failures become new REVIEW drafts. Only these distinct source IDs
    # can have a one-time backlog-limit exception, revalidated inside
    # the current transaction. Core identity/DNC/approval/send rules remain.
    recovery_source=str((ai_draft.get("metadata") or {}).get(
        "owner_requested_preflight_recovery_source") or "")
    deleted_review_source=str((ai_draft.get("metadata") or {}).get(
        "owner_requested_deleted_first_touch_source") or "")
    owner_review_exception=False
    deleted_review_exception=False
    if not budget["allowed"] and actor=="lanjing_intake_trial_worker" and repository is None:
        if deleted_review_source:
            import lanjing_deleted_first_touch_recovery as DELETED_REVIEW
            deleted_review_exception=DELETED_REVIEW.owner_requested_review_slot(
                conn,customer["id"],task_id,deleted_review_source)
        if not deleted_review_exception:
            import lanjing_preflight_redraft_recovery as PREFLIGHT_RECOVERY
            owner_review_exception=PREFLIGHT_RECOVERY.owner_requested_review_slot(
                conn,customer["id"],task_id,recovery_source)
    # A single verified in-place update leaves the number of pending
    # approvals UNCHANGED. The normal cap still blocks creation of any new
    # EML record; it does not block revising the existing one.
    if (not budget["allowed"] and not (owner_review_exception or deleted_review_exception)
            and not reuse_review_id):
        return {
            "channel": "email",
            "blocked": "approval_cap_reached",
            "approval_budget": budget,
            "created": False,
        }
    reserve = _approval_reserve_check(conn, "email", approval_limits,customer["id"])
    if not reserve["allowed"]:
        return {
            "channel": "email",
            "blocked": "approval_capacity_reserved",
            "approval_budget": budget,
            "acquisition_reserve": reserve,
            "created": False,
        }

    provider = ai_draft.get("provider") or {}
    # One canonical renderer for first-touch and subsequent AI drafts.  The
    metadata=_email_draft_metadata(ai_draft,timing)
    # previous raw signature concatenation created text/HTML variants with
    # different visible closings when the provider omitted 'Best regards'.
    authored=str(ai_draft.get("body") or "").strip()
    if reuse_review_id:
        # Existing employee identity is frozen; re-render from THAT account's
        # current saved text/HTML signature, never another employee's default.
        import multi_sales_mailbox as PERSONAL_SIGNATURE
        previous=conn.execute("SELECT mailbox_account_id FROM email_outbox "
                              "WHERE id=?",(reuse_review_id,)).fetchone()
        if not previous or not previous["mailbox_account_id"]:
            return {"channel":"email","created":False,
                    "blocked":"inplace_sender_mailbox_missing"}
        try:
            personal=PERSONAL_SIGNATURE.signature_snapshot(
                conn,previous["mailbox_account_id"])
        except PERSONAL_SIGNATURE.MailboxIdentityError:
            return {"channel":"email","created":False,
                    "blocked":"inplace_sender_signature_missing"}
        body=LBC.ensure_email_signature(authored,personal["signature_text"])
        html=LBC.ensure_email_html_signature(
            authored,personal["signature_text"],personal["signature_html"])
    else:
        body,html=_canonical_email_copy(authored)
    draft=_canonical_email_fields(contact,ai_draft,timing,body,html)
    if not repository:
        _target_mailbox = (
            previous["mailbox_account_id"]
            if reuse_review_id and previous
            else _expected_sender.get("mailbox_account_id")
        )
        final_slot = SV.finalize_outbox_schedule_slot(
            conn,
            country=timing.get("country") or customer.get("country"),
            tz=timing.get("tz") or customer.get("tz"),
            send_at_beijing=draft.get("send_at_beijing"),
            mailbox_account_id=_target_mailbox,
            owner_user_id=_expected_sender.get("user_id") or customer.get("owner_user_id"),
            exclude_email_id=reuse_review_id,
            is_reply=bool(ai_draft.get("reply_to_inbound_id")),
            is_manual=actor in ("web", "manual"),
        )
        if final_slot.get("collision_retry_needed"):
            draft["send_at_beijing"] = None
            metadata["schedule_collision_retry_needed"] = True
            metadata["schedule_collision_error"] = final_slot.get("collision_error")
            metadata["local_send_reason"] = "collision_check_retry_needed"
            draft["content_hash"] = EOS.compute_content_hash(draft)
        elif final_slot.get("send_at_beijing") != draft.get("send_at_beijing"):
            draft["send_at_beijing"] = final_slot.get("send_at_beijing")
            if final_slot.get("send_local"):
                metadata["planned_client_local"] = final_slot["send_local"]
            draft["content_hash"] = EOS.compute_content_hash(draft)
    if reuse_review_id:
        # Exact authorized quality test: same EML ID, full old content
        # preserved in immutable change_log, new copy requires fresh review.
        import lanjing_inplace_grade_recovery as INPLACE
        import lanjing_initial_outreach_service as FIRST_APPROVAL
        old=dict(conn.execute("SELECT * FROM email_outbox WHERE id=?",
                              (reuse_review_id,)).fetchone())
        if (old["customer_id"]!=customer["id"] or
                old["contact_id"]!=contact["id"] or
                old["task_id"]!=task_id or
                (old["to_addr"] or "").casefold()!=draft["to_addr"].casefold()):
            return {"channel":"email","created":False,
                    "blocked":"inplace_identity_changed"}
        next_values={
            "subject":draft["subject"],"body_text":draft["body_text"],
            "body_html":draft["body_html"],
            "attachments_json":draft["attachments_json"],
            "send_at_beijing":draft["send_at_beijing"],
            "ai_provider":provider.get("mode"),
            "ai_model":provider.get("effective_model") or provider.get("model"),
            "ai_prompt_version":ai_draft.get("prompt_version") or
                                provider.get("initial_outreach_prompt_version"),
            "ai_context_hash":ai_draft.get("context_hash"),
            "ai_metadata_json":json.dumps({
                **metadata,"inplace_quality_source":reuse_review_id,
                "inplace_previous_content_hash":old["content_hash"]},
                ensure_ascii=False)}
        preview={**old,**next_values}
        preview["content_hash"]=EOS.compute_content_hash(preview)
        errors=(FIRST_APPROVAL.approval_errors(conn,preview)+
                EOS.outbound_closing_errors(preview,conn=conn)+
                EOS.mandatory_ai_source_errors(preview,conn))
        if errors:
            return {"channel":"email","created":False,
                    "blocked":"inplace_new_copy_gate:"+",".join(errors[:4])}
        try:
            updated_hash=INPLACE.audit_and_replace(
                conn,old,next_values,validation=errors,revision=revision)
        except RuntimeError as exc:
            return {"channel":"email","created":False,
                    "blocked":str(exc)[:180]}
        return {"channel":"email","outbox_id":reuse_review_id,
                "created":True,"replaced_in_place":True,
                "content_hash":updated_hash,
                "ai_provider":provider.get("mode"),
                "ai_model":next_values["ai_model"]}
    eid = repository.allocate_trial_email() if repository else IdGen(conn, "email_outbox", "EML").next()
    now = now_str()
    if repository:
        repository.insert_trial_email(eid,customer,contact,task_id,draft,provider,ai_draft,metadata,now)
    else:conn.execute(
        """INSERT INTO email_outbox(
               id,customer_id,contact_id,task_id,to_addr,cc,subject,body_text,body_html,
               attachments_json,send_at_beijing,status,approval_status,content_hash,created_at,updated_at,
               ai_provider,ai_model,ai_prompt_version,ai_context_hash,ai_metadata_json
           ) VALUES (?,?,?,?,?,?,?,?,?,? ,?,'awaiting_approval','awaiting_approval',?,?,?,?,?,?,?,?)""",
        (
            eid, customer["id"], contact["id"], task_id, draft["to_addr"], draft["cc"],
            draft["subject"], draft["body_text"], draft["body_html"], draft["attachments_json"],
            draft["send_at_beijing"], draft["content_hash"], now, now,
            provider.get("mode"),
            provider.get("effective_model") or provider.get("model"),
            ai_draft.get("prompt_version") or provider.get("initial_outreach_prompt_version"),
            ai_draft.get("context_hash"),
            json.dumps(metadata, ensure_ascii=False),
        ),
    )
    import multi_sales_email_policy as MULTI_EMAIL
    MULTI_EMAIL.freeze_new_draft(conn, eid,repository=repository)
    if deleted_review_exception:
        SV.log_change(
            conn,"email_outbox",eid,
            "owner_deleted_first_touch_review_cap_exception",
            deleted_review_source,eid,
            reason=("本人明确删除旧首封待审核稿并请求对该客户重新使用已完成"
                    "的AI Provider证据生成新草稿；仅本客户旧编号允许一次"
                    "待审积压额度例外，不批准、不排程、不发送。"),
            actor="owner_requested_intake_redraft")
    if owner_review_exception:
        SV.log_change(
            conn,"email_outbox",eid,
            "owner_requested_preflight_review_cap_exception",
            budget["block_reason"],recovery_source,
            reason=("本人明确要求对6个已签名证明未调用SMTP的4193失败首封"
                    "重新使用真实AI Provider生成待审批稿；仅此原编号允许一次"
                    "待审数量例外，不沿用旧批准、不排程、不发信。"),
            actor="lanjing_intake_preflight_recovery_worker")
    SV.log_change(
        conn, "email_outbox", eid, "created", None, "awaiting_approval",
        reason=(ai_draft.get("audit_reason") or f"Agent 从潜客 {candidate_id} 使用真实 AI Provider 基于客户证据个性化生成首触达；未批准、未发送"),
        actor=actor,write_row=repository.trial_draft_audit if repository else None,
    )
    return {
        "channel": "email", "outbox_id": eid, "created": True, "timing": timing,
        "ai_provider": provider.get("mode"),
        "ai_model": provider.get("effective_model") or provider.get("model"),
        "ai_summary": metadata.get("summary"),
    }


def _create_wa_draft(
    conn, customer: dict, contact: dict, task_id: str, candidate_id: str,
    state: str, ai_draft: dict, *,
    approval_limits: dict | None = None,
    actor: str = "agent",
) -> dict:
    existing = conn.execute(
        """SELECT * FROM whatsapp_outbox WHERE task_id=? AND status NOT IN ('sent','cancelled')
           ORDER BY updated_at DESC LIMIT 1""",
        (task_id,),
    ).fetchone()
    if existing:
        return {"channel": "whatsapp", "outbox_id": existing["id"], "created": False}
    lifecycle = CLS.automatic_outreach_guard(conn, customer["id"])
    if not lifecycle["allowed"]:
        return {
            "channel": "whatsapp",
            "blocked": lifecycle["blocked"],
            "lifecycle": lifecycle,
            "created": False,
        }
    timing = _safe_send_time(customer, "whatsapp")
    if not timing["send_at_beijing"]:
        return {"channel": None, "blocked": "缺少客户时区，无法安全排发送时间"}
    budget = ABS.check(conn, "whatsapp", acquire_write_lock=True,customer_id=customer["id"])
    if not budget["allowed"]:
        return {
            "channel": "whatsapp",
            "blocked": "approval_cap_reached",
            "approval_budget": budget,
            "created": False,
        }
    reserve = _approval_reserve_check(conn, "whatsapp", approval_limits,customer["id"])
    if not reserve["allowed"]:
        return {
            "channel": "whatsapp",
            "blocked": "approval_capacity_reserved",
            "approval_budget": budget,
            "acquisition_reserve": reserve,
            "created": False,
        }
    provider = ai_draft.get("provider") or {}
    metadata = ai_draft.get("metadata") or {}
    payload = WOS.validate_payload({
        "recipient_name": contact.get("name") or customer["name"],
        "phone_e164": contact.get("whatsapp"),
        "message": str(ai_draft.get("message") or "").strip(),
        "send_at_beijing": timing["send_at_beijing"],
        "mode": "auto_send",
    })
    wid = IdGen(conn, "whatsapp_outbox", "WAO").next()
    now = now_str()
    conn.execute(
        """INSERT INTO whatsapp_outbox(
               id,customer_id,contact_id,task_id,recipient_name,phone_e164,message,
               send_at_beijing,mode,status,approval_status,content_hash,created_at,updated_at,
               ai_provider,ai_model,ai_prompt_version,ai_context_hash,ai_metadata_json
           ) VALUES (?,?,?,?,?,?,?,?,?,'awaiting_approval','awaiting_approval',?,?,?,?,?,?,?,?)""",
        (
            wid, customer["id"], contact["id"], task_id, payload["recipient_name"],
            payload["phone_e164"], payload["message"], payload["send_at_beijing"],
            payload["mode"], payload["content_hash"], now, now,
            provider.get("mode"),
            provider.get("effective_model") or provider.get("model"),
            ai_draft.get("prompt_version") or provider.get("initial_outreach_prompt_version"),
            ai_draft.get("context_hash"),
            json.dumps(metadata, ensure_ascii=False),
        ),
    )
    SV.log_change(
        conn, "whatsapp_outbox", wid, "created", None, "awaiting_approval",
        reason=(ai_draft.get("audit_reason") or f"Agent 从潜客 {candidate_id} 使用真实 AI Provider 基于客户证据个性化生成首触达；未批准、未发送"),
        actor=actor,
    )
    return {
        "channel": "whatsapp", "outbox_id": wid, "created": True, "timing": timing,
        "ai_provider": provider.get("mode"),
        "ai_model": provider.get("effective_model") or provider.get("model"),
        "ai_summary": metadata.get("summary"),
    }


_EXISTING_INITIAL_SOURCE_RE = re.compile(
    r"(?m)^agent_source=prospect:([^:\s]+):initial\s*$"
)
_EXISTING_OPPORTUNITY_SOURCE_RE = re.compile(
    r"(?m)^agent_source=opportunity:([^\s]+)\s*$"
)
_EXISTING_INITIAL_CHANNEL_RE = re.compile(
    r"(?m)^agent_channel=(email|whatsapp|auto)\s*$", re.I
)


def _active_task_outbox(conn, task_id: str) -> dict | None:
    """Return the one active Email/WhatsApp outbox for a Task, or fail closed."""
    active = []
    for channel, table in (("email", "email_outbox"), ("whatsapp", "whatsapp_outbox")):
        rows = [
            dict(r) for r in conn.execute(
                f"""SELECT * FROM {table}
                    WHERE task_id=? AND status NOT IN ('sent','cancelled')
                    ORDER BY updated_at DESC,id DESC""",
                (task_id,),
            ).fetchall()
        ]
        active.extend((channel, row) for row in rows)
    if not active:
        return None
    if len(active) != 1:
        return {
            "blocked": "multiple_active_outboxes",
            "active_outboxes": [
                {"channel": channel, "id": row.get("id"), "status": row.get("status")}
                for channel, row in active
            ],
        }
    channel, row = active[0]
    if (
        row.get("status") == "awaiting_approval"
        and row.get("approval_status") == "awaiting_approval"
    ):
        return {
            "channel": channel,
            "outbox_id": row["id"],
            "created": False,
            "reused": True,
        }
    return {
        "blocked": "existing_outbox_not_awaiting_approval",
        "channel": channel,
        "outbox_id": row.get("id"),
        "outbox_status": row.get("status"),
    }


def _wa_registration_ready(
    conn, candidate_id: str, option: dict, *, allow_queue: bool = True,
) -> dict:
    """Require a confirmed WA registration before proactive WA draft creation.

    At most one read-only Bridge lookup is queued by one call. A pending lookup
    is never duplicated. Registration evidence stays on prospect_contacts; the
    exact promoted CRM contact is synchronized only through deterministic
    Prospect/contact provenance.
    """
    prospect_id = str((option.get("prospect") or {}).get("id") or "").strip()
    formal_id = str((option.get("formal") or {}).get("id") or "").strip()
    if not prospect_id or not formal_id:
        return {"ready": False, "status": "missing_contact_mapping"}
    prospect_row = conn.execute(
        "SELECT * FROM prospect_contacts WHERE id=? AND candidate_id=?",
        (prospect_id, candidate_id),
    ).fetchone()
    formal_row = conn.execute(
        "SELECT * FROM contacts WHERE id=?",
        (formal_id,),
    ).fetchone()
    if not prospect_row or not formal_row:
        return {"ready": False, "status": "missing_contact_mapping"}
    prospect = dict(prospect_row)
    formal = dict(formal_row)
    if formal.get("is_do_not_send"):
        return {
            "ready": False, "status": "contact_do_not_send",
            "prospect_contact_id": prospect_id, "contact_id": formal_id,
        }

    status = str(prospect.get("wa_lookup_status") or "not_checked").strip().lower()
    if status == "registered":
        registered = str(prospect.get("whatsapp") or "").strip()
        if not registered:
            return {
                "ready": False, "status": "registered_without_number",
                "prospect_contact_id": prospect_id, "contact_id": formal_id,
            }
        registered_digits = PWL._digits(registered)
        formal_wa = str(formal.get("whatsapp") or "").strip()
        if formal_wa and PWL._digits(formal_wa) != registered_digits:
            return {
                "ready": False, "status": "registered_number_mismatch",
                "prospect_contact_id": prospect_id, "contact_id": formal_id,
            }
        if not formal_wa:
            if PWL._digits(formal.get("phone")) != registered_digits:
                return {
                    "ready": False, "status": "registered_number_not_mapped_to_crm_contact",
                    "prospect_contact_id": prospect_id, "contact_id": formal_id,
                }
            conn.execute(
                "UPDATE contacts SET whatsapp=? WHERE id=?",
                (registered, formal_id),
            )
            SV.log_change(
                conn, "contacts", formal_id, "whatsapp", formal.get("whatsapp"), registered,
                reason=(
                    f"WA Bridge 已确认 Prospect {candidate_id} / contact {prospect_id} "
                    "号码已注册 WhatsApp；同步到对应 CRM 联系人"
                ),
                actor="agent",
            )
            formal = dict(conn.execute(
                "SELECT * FROM contacts WHERE id=?", (formal_id,)
            ).fetchone())
        return {
            "ready": True,
            "status": "registered",
            "prospect_contact_id": prospect_id,
            "contact_id": formal_id,
            "contact": formal,
            "whatsapp": registered,
            "source": prospect.get("wa_lookup_source"),
        }

    if status == "pending":
        return {
            "ready": False,
            "status": "pending",
            "prospect_contact_id": prospect_id,
            "contact_id": formal_id,
            "job_id": prospect.get("wa_lookup_job_id"),
        }
    if status in {"not_registered", "invalid", "unavailable", "error"}:
        return {
            "ready": False,
            "status": status,
            "prospect_contact_id": prospect_id,
            "contact_id": formal_id,
        }
    if not allow_queue:
        return {
            "ready": False, "status": status or "not_checked",
            "prospect_contact_id": prospect_id, "contact_id": formal_id,
        }

    try:
        result = PWL.queue_contact(
            conn, candidate_id, prospect_id,
            # A manually populated whatsapp field is not registration evidence.
            # Force one targeted check in that case; pending jobs are handled
            # above and are never duplicated.
            force=bool(str(prospect.get("whatsapp") or "").strip()),
        )
    except ValueError as exc:
        return {
            "ready": False, "status": "invalid",
            "reason": str(exc),
            "prospect_contact_id": prospect_id, "contact_id": formal_id,
        }
    except PWL.WSC.WhatsAppSchedulerError as exc:
        return {
            "ready": False, "status": "error",
            "reason": str(exc),
            "prospect_contact_id": prospect_id, "contact_id": formal_id,
        }

    result_status = str(result.get("status") or "").strip().lower()
    if result_status == "registered":
        return _wa_registration_ready(
            conn, candidate_id, option, allow_queue=False
        )
    return {
        "ready": False,
        "status": result_status or "pending",
        "prospect_contact_id": prospect_id,
        "contact_id": formal_id,
        "job_id": result.get("job_id"),
        "reason": result.get("reason"),
    }


def _select_registered_whatsapp_contact(
    conn, candidate_id: str, options: list[dict],
) -> dict:
    """Pick a registered WA contact without bulk-checking phone numbers."""
    # Prefer already-confirmed registration and avoid any Bridge work.
    for option in options:
        result = _wa_registration_ready(
            conn, candidate_id, option, allow_queue=False
        )
        if result.get("ready"):
            return {"ready": True, "option": option, **result}

    # Existing pending lookup blocks new lookups this run; do not cause a burst
    # of WhatsApp Web number-check popups.
    for option in options:
        result = _wa_registration_ready(
            conn, candidate_id, option, allow_queue=False
        )
        if result.get("status") == "pending":
            return {"ready": False, "status": "pending", "option": option, **result}

    # Queue at most one new targeted lookup, skipping contacts that already have
    # terminal negative results.
    terminal = {"not_registered", "invalid", "unavailable", "error"}
    for option in options:
        probe = _wa_registration_ready(
            conn, candidate_id, option, allow_queue=False
        )
        if probe.get("status") in terminal:
            continue
        result = _wa_registration_ready(
            conn, candidate_id, option, allow_queue=True
        )
        return {"option": option, **result}
    return {"ready": False, "status": "no_registered_whatsapp"}


def _record_existing_initial_gate(
    conn, task: dict, gate_type: str, reason: str, evidence: dict | None = None,
) -> dict:
    return TGS.upsert_gate(
        conn,
        task_id=task["id"],
        gate_type=gate_type,
        gate_source="existing_first_touch_preflight",
        evidence={"reason": reason, **(evidence or {})},
        actor="agent",
    )


def prepare_existing_first_touch_draft(
    conn,
    task_id: str,
    *,
    allowed_channels: set[str] | None = None,
    approval_limits: dict | None = None,
    actor: str = "agent",
    recovery_task_id: str | None = None,
) -> dict:
    """Prepare an approval-gated first-touch draft for an existing CRM Task.

    This is intentionally narrower than the promotion-time initial-preparation
    flow: it never creates a Task, never approves/schedules/sends, and requires
    either an explicit promoted Prospect source or a V3 opportunity whose source
    Prospect is promoted to this same CRM customer. agent_channel=auto prefers
    Email and may fall back to WhatsApp only after WA Bridge registration is
    explicitly confirmed.
    """
    task_row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task_row:
        return {"blocked": "task_not_found"}
    task = dict(task_row)
    if task.get("status") != "open":
        return {"blocked": "task_not_open"}
    if not task.get("is_send"):
        return {"blocked": "task_not_send"}

    note = str(task.get("note") or "")
    source_match = _EXISTING_INITIAL_SOURCE_RE.search(note)
    opportunity_match = _EXISTING_OPPORTUNITY_SOURCE_RE.search(note)
    structured_opportunity_id = str(task.get("opportunity_id") or "").strip() or None
    note_opportunity_id = opportunity_match.group(1) if opportunity_match else None
    if structured_opportunity_id and note_opportunity_id and structured_opportunity_id != note_opportunity_id:
        _record_existing_initial_gate(
            conn, task, "ambiguous_identity", "opportunity_source_mismatch",
            {
                "structured_opportunity_id": structured_opportunity_id,
                "note_opportunity_id": note_opportunity_id,
            },
        )
        return {
            "blocked": "opportunity_source_mismatch",
            "opportunity_id": structured_opportunity_id,
            "note_opportunity_id": note_opportunity_id,
        }
    opportunity_id = structured_opportunity_id or note_opportunity_id
    if source_match and opportunity_id:
        _record_existing_initial_gate(
            conn, task, "ambiguous_identity", "ambiguous_agent_source",
            {"has_prospect_source": True, "has_opportunity_source": True},
        )
        return {"blocked": "ambiguous_agent_source"}
    if not source_match and not opportunity_id:
        # Preserve the legacy block code for callers/tests that use it as a
        # stable first-touch gate contract. New tasks should use opportunity_id.
        return {"blocked": "missing_prospect_source"}

    opportunity = None
    if opportunity_id:
        opportunity_row = conn.execute(
            "SELECT * FROM sales_opportunities WHERE id=?", (opportunity_id,)
        ).fetchone()
        if not opportunity_row:
            return {
                "blocked": "opportunity_not_found",
                "opportunity_id": opportunity_id,
            }
        opportunity = dict(opportunity_row)
        if opportunity.get("customer_id") != task["customer_id"]:
            return {
                "blocked": "opportunity_customer_link_mismatch",
                "opportunity_id": opportunity_id,
            }
        if opportunity.get("stage") in {"won", "lost"}:
            return {
                "blocked": "opportunity_closed",
                "opportunity_id": opportunity_id,
            }
        candidate_id = str(opportunity.get("source_candidate_id") or "").strip()
        if not candidate_id:
            return {
                "blocked": "opportunity_missing_source_candidate",
                "opportunity_id": opportunity_id,
            }
    else:
        candidate_id = source_match.group(1)

    channel_match = _EXISTING_INITIAL_CHANNEL_RE.search(note)
    if not channel_match:
        return {"blocked": "missing_explicit_channel", "candidate_id": candidate_id}
    requested_channel = channel_match.group(1).lower()
    allowed = set(allowed_channels or {"email", "whatsapp"})
    if requested_channel in {"email", "whatsapp"} and requested_channel not in allowed:
        return {
            "blocked": "outside_acquisition_channel_policy",
            "candidate_id": candidate_id,
            "channel": requested_channel,
            "allowed_channels": sorted(allowed),
        }

    customer_row = conn.execute(
        "SELECT * FROM customers WHERE id=?", (task["customer_id"],)
    ).fetchone()
    if not customer_row:
        return {"blocked": "customer_not_found", "candidate_id": candidate_id}
    customer = dict(customer_row)
    lifecycle = CLS.automatic_outreach_guard(conn, customer["id"])
    if not lifecycle["allowed"]:
        return {
            "blocked": lifecycle["blocked"],
            "candidate_id": candidate_id,
            "lifecycle": lifecycle,
        }

    candidate_row = conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)
    ).fetchone()
    if not candidate_row:
        return {"blocked": "prospect_not_found", "candidate_id": candidate_id}
    candidate = dict(candidate_row)
    if (
        candidate.get("discovery_status") != "promoted_to_crm"
        or candidate.get("crm_customer_id") != task["customer_id"]
    ):
        return {
            "blocked": "prospect_customer_link_mismatch",
            "candidate_id": candidate_id,
        }

    active = _active_task_outbox(conn, task_id)
    if active:
        return {
            **active,
            "candidate_id": candidate_id,
            "opportunity_id": opportunity_id,
        }

    recover=False
    if not opportunity:
        gate=TGS.current_gate(conn,task_id)
        recover=bool(actor!="daily_acquisition" and gate and gate.get("gate_type") in
            {"no_contact","no_valid_email","no_confirmed_whatsapp","no_timezone"}
            and not TGS.recovery_state(gate).get("exhausted"))
        if recovery_task_id:
            wait=conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=? AND status='open' AND task_type='provider_retry'",(recovery_task_id,task["customer_id"])).fetchone()
            wait_gate=TGS.current_gate(conn,recovery_task_id)
            recover=bool(wait and ":initial-provider-wait" in str(wait["note"] or "") and wait_gate and TGS.recovery_state(wait_gate).get("due"))
        initial_state=FIRST_V3.state(conn,task["customer_id"],task_id=task_id,allow_recovery=recover,allow_claimed=actor!="daily_acquisition")
        if not initial_state["eligible"]:
            return {"blocked":initial_state["state"],"candidate_id":candidate_id,"task_id":task_id,"first_touch_state":initial_state}

    if opportunity:
        recommendation = OPS.next_best_action(
            conn, opportunity_id, exclude_task_id=task_id
        )
        if (
            recommendation.get("blocked")
            or recommendation.get("action") != "prepare_outreach"
        ):
            return {
                "blocked": "opportunity_not_ready_for_outreach",
                "candidate_id": candidate_id,
                "opportunity_id": opportunity_id,
                "recommendation": recommendation,
            }

    state = "gateway" if "转介" in str(task.get("action") or "") else "recommended"
    options = _formal_contact_options(conn, task["customer_id"], candidate_id, state, None)
    import prospect_procurement_first_v3 as PROCUREMENT_STAGE
    if PROCUREMENT_STAGE.enabled():
        stage=PROCUREMENT_STAGE.assessment(conn,task["customer_id"])
        if stage["scoped"] and not stage["ready"]:
            return {"blocked":"procurement_research_wait","candidate_id":candidate_id,"procurement":stage}
    if "v3_legacy_official_route=1" in note and not (PROCUREMENT_STAGE.enabled() and PROCUREMENT_STAGE.linked(conn,task["customer_id"])):
        p=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(candidate_id,)).fetchone()
        ids={f["id"] for f in FIRST_V3.legacy_routes(conn,dict(p),task["customer_id"])} if p else set()
        options=[x for x in options if x["formal"]["id"] in ids]
    if not options:
        _record_existing_initial_gate(
            conn, task, "no_contact", "no_formal_prospect_contact",
            {"candidate_id": candidate_id, "channel": requested_channel},
        )
        return {
            "blocked": "no_formal_prospect_contact",
            "candidate_id": candidate_id,
            "channel": requested_channel,
        }

    contact = None
    channel = None
    verify = None
    verify_attempts = []
    wa_registration = None
    draft_state = state
    if "email" in allowed and requested_channel in {"email", "auto"}:
        for option in options:
            candidate_contact = option["formal"]
            if candidate_contact.get("is_do_not_send") and not _temporary_research_dnd(candidate_contact):
                continue
            if not candidate_contact.get("email"):
                continue
            check = _verify_email(conn, candidate_contact)
            verify_attempts.append({
                "contact_id": candidate_contact["id"],
                **check,
            })
            candidate_contact = dict(conn.execute(
                "SELECT * FROM contacts WHERE id=?", (candidate_contact["id"],)
            ).fetchone())
            if check.get("result") != "通过" or candidate_contact.get("is_do_not_send"):
                continue
            contact = candidate_contact
            channel = "email"
            draft_state = option["draft_state"]
            verify = check
            break

    if contact is None and "whatsapp" in allowed and requested_channel in {"whatsapp", "auto"}:
        wa_registration = _select_registered_whatsapp_contact(
            conn, candidate_id, options
        )
        if wa_registration.get("ready"):
            option = wa_registration["option"]
            contact = wa_registration["contact"]
            channel = "whatsapp"
            draft_state = option["draft_state"]
        else:
            status = str(wa_registration.get("status") or "unknown")
            blocked = (
                "wa_registration_pending"
                if status == "pending"
                else (
                    "wa_registration_error"
                    if status == "error"
                    else "wa_registration_not_confirmed"
                )
            )
            _record_existing_initial_gate(
                conn, task, "no_confirmed_whatsapp", blocked,
                {
                    "candidate_id": candidate_id,
                    "opportunity_id": opportunity_id,
                    "requested_channel": requested_channel,
                    "wa_registration": {
                        k: v for k, v in wa_registration.items() if k != "option"
                    },
                },
            )
            return {
                "blocked": blocked,
                "candidate_id": candidate_id,
                "opportunity_id": opportunity_id,
                "channel": "whatsapp",
                "requested_channel": requested_channel,
                "wa_registration": {
                    k: v for k, v in wa_registration.items()
                    if k != "option"
                },
                "email_verify_attempts": verify_attempts,
            }

    if not contact:
        gate_type = (
            "no_confirmed_whatsapp"
            if requested_channel == "whatsapp"
            else "no_valid_email"
        )
        _record_existing_initial_gate(
            conn, task, gate_type, "no_sendable_contact_for_explicit_channel",
            {
                "candidate_id": candidate_id,
                "opportunity_id": opportunity_id,
                "requested_channel": requested_channel,
                "email_verify_attempts": verify_attempts,
            },
        )
        return {
            "blocked": "no_sendable_contact_for_explicit_channel",
            "candidate_id": candidate_id,
            "opportunity_id": opportunity_id,
            "channel": requested_channel,
            "email_verify_attempts": verify_attempts,
        }

    timing = _safe_send_time(customer, channel)
    if not timing.get("send_at_beijing"):
        _record_existing_initial_gate(
            conn, task, "no_timezone",
            timing.get("note") or "missing_safe_send_time",
            {
                "candidate_id": candidate_id,
                "opportunity_id": opportunity_id,
                "channel": channel,
                "contact_id": contact.get("id"),
                "timing": timing,
            },
        )
        return {
            "blocked": timing.get("note") or "missing_safe_send_time",
            "candidate_id": candidate_id,
            "opportunity_id": opportunity_id,
            "channel": channel,
            "contact_id": contact.get("id"),
        }

    approval_budget = ABS.check(conn, channel,customer_id=customer["id"])
    if not approval_budget["allowed"]:
        return {
            "blocked": "approval_cap_reached",
            "approval_budget": approval_budget,
            "candidate_id": candidate_id,
            "opportunity_id": opportunity_id,
            "channel": channel,
            "contact_id": contact.get("id"),
        }
    reserve = _approval_reserve_check(conn, channel, approval_limits,customer["id"])
    if not reserve["allowed"]:
        return {
            "blocked": "approval_capacity_reserved",
            "approval_budget": approval_budget,
            "acquisition_reserve": reserve,
            "candidate_id": candidate_id,
            "opportunity_id": opportunity_id,
            "channel": channel,
            "contact_id": contact.get("id"),
        }

    conn.commit()
    claimed=False
    if not opportunity:
        claim=FIRST_V3.claim(conn,customer["id"],task_id,allow_recovery=recover,allow_claimed=actor!="daily_acquisition")
        if not claim["eligible"]:
            return {"blocked":claim["state"],"candidate_id":candidate_id,"task_id":task_id}
        claimed=True
    try:
        ai_draft = IOAI.generate(
            conn, candidate_id, customer, contact, channel, draft_state == "gateway"
        )
    except Exception as exc:
        conn.rollback()
        err_type = type(exc).__name__
        err_msg = str(exc)[:240]
        _record_first_touch_exception(
            customer_id=str(customer.get("id") or ""),
            task_id=str(task_id or ""),
            error_type=err_type,
            error_message=err_msg,
        )
        if claimed:
            FIRST_V3.finish(
                conn,
                task_id,
                state="needs_human",
                reason=f"provider_result_uncertain:{err_type}",
            )
            conn.commit()
        return {
            "blocked": "provider_result_uncertain",
            "error_type": err_type,
            "error": err_msg,
            "task_id": task_id,
            "candidate_id": candidate_id,
        }
    if ai_draft.get("failure_kind")=="provider_quota_wait":
        if claimed:
            FIRST_V3.finish(conn,task_id,state="idle",reason="provider_quota_wait")
            conn.commit()
        return {"blocked":"provider_quota_wait","failure_kind":"provider_quota_wait","provider_attempts":0,"task_id":task_id,"candidate_id":candidate_id}
    if not ai_draft.get("ok"):
        if claimed and channel=="email" and ai_draft.get("failure_kind")=="pre_provider_admission":
            import prospect_first_touch_qev as QDEP
            reason=ai_draft.get("blocked")
            if reason in QDEP.WAIT|QDEP.FAIL and QDEP.park(conn,task_id,customer,contact,reason):
                conn.commit()
                return {"blocked":reason,"failure_kind":"qev_dependency","auto_recovery":True,"provider_attempts":0,"task_id":task_id,"candidate_id":candidate_id,"contact_id":contact["id"]}
        if claimed:
            FIRST_V3.finish(conn,task_id,state="needs_human",reason=str(ai_draft.get("failure_kind") or "initial_ai_blocked"))
        notice = _persist_initial_ai_alert(
            conn, customer, candidate_id, channel, ai_draft
        )
        if ai_draft.get("failure_kind")=="personal_mailbox_not_ready":
            return {"blocked":ai_draft.get("blocked"),
                    "failure_kind":"personal_mailbox_not_ready",
                    "provider_attempts":0,"created":False,
                    "notification_id":notice.get("id"),
                    "customer_id":customer["id"],"channel":channel}
        if ai_draft.get("failure_kind") in {"provider_error", "provider_unavailable"}:
            if claimed:
                wait_id=_ensure_provider_wait_task(conn,customer["id"],candidate_id,channel,
                    ai_draft.get("blocked") or "initial_ai_provider_failure",ai_draft,state=draft_state)
                # Existing bounded provider gate owns retries; the original
                # first-touch task stays parked, and is reused after recovery.
            else:
                _record_existing_initial_gate(conn,task,"provider_failure",
                    ai_draft.get("blocked") or "initial_ai_provider_failure",
                    {"candidate_id":candidate_id,"contact_id":contact["id"],"channel":channel})
        elif claimed:
            _ensure_human_gate_task(conn,customer["id"],candidate_id,
                ai_draft.get("blocked") or "AI 首轮开发文案需要人工复核",
                evidence={"task_id":task_id})
        return {
            "blocked": ai_draft.get("blocked") or "initial_ai_blocked",
            "failure_kind": ai_draft.get("failure_kind"),
            "retryable": bool(ai_draft.get("retryable")),
            "provider_attempts": ai_draft.get("provider_attempts"),
            "notification_id": notice.get("id"),
            "candidate_id": candidate_id,
            "opportunity_id": opportunity_id,
            "contact_id": contact.get("id"),
            "channel": channel,
        }

    if claimed:
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        stale=FIRST_V3.recheck_claim(conn,customer,contact,task_id,channel=channel)
        if stale:
            FIRST_V3.finish(conn,task_id,state="needs_human",reason=stale)
            conn.commit()
            return {"blocked":stale,"task_id":task_id,"candidate_id":candidate_id}
    if channel == "email":
        draft = _create_email_draft(
            conn, customer, contact, task_id, candidate_id, draft_state, ai_draft,
            approval_limits=approval_limits, actor=actor,
        )
    else:
        draft = _create_wa_draft(
            conn, customer, contact, task_id, candidate_id, draft_state, ai_draft,
            approval_limits=approval_limits, actor=actor,
        )
    if claimed:
        FIRST_V3.finish(conn,task_id,state="awaiting_approval" if draft.get("outbox_id") else ("idle" if draft.get("blocked") in {"approval_cap_reached","approval_capacity_reserved"} else "needs_human"),
                        reason=None if draft.get("outbox_id") else str(draft.get("blocked") or "draft_not_created"))
    # The Gate is resolved only after an actual approval-gated outbox exists.
    # A race-time approval-cap block is capacity pressure, not recovery success.
    if draft.get("outbox_id"):
        TGS.resolve_gate(
            conn, task_id,
            reason="existing first-touch preflight recovered; approval-gated draft prepared",
            actor="agent",
        )
        _resolve_initial_ai_alert(conn, candidate_id)
    return {
        "task_id": task_id,
        "candidate_id": candidate_id,
        "opportunity_id": opportunity_id,
        "contact_id": contact.get("id"),
        "email_verify": verify,
        "email_verify_attempts": verify_attempts,
        "wa_registration": (
            {
                k: v for k, v in (wa_registration or {}).items()
                if k not in {"option", "contact"}
            }
            if channel == "whatsapp"
            else None
        ),
        "draft_state": draft_state,
        **draft,
    }


def prepare_daily_acquisition_first_touch(
    candidate_id: str, *, approval_limits: dict | None = None
) -> dict:
    """Create/reuse one Email first-touch Task and prepare an approval-only draft."""
    conn = get_conn()
    try:
        candidate_row = conn.execute(
            "SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)
        ).fetchone()
        if not candidate_row:
            return {"blocked": "prospect_not_found", "candidate_id": candidate_id}
        candidate = dict(candidate_row)
        customer_id = str(candidate.get("crm_customer_id") or "").strip()
        if candidate.get("discovery_status") != "promoted_to_crm" or not customer_id:
            return {"blocked": "prospect_not_promoted", "candidate_id": candidate_id}

        promoted_by_da = conn.execute(
            """SELECT 1 FROM change_log
               WHERE entity='prospect_candidates' AND entity_id=?
                 AND field='discovery_status' AND new_value='promoted_to_crm'
                 AND actor IN ('daily_acquisition','agent','worker')
               ORDER BY changed_at DESC,id DESC LIMIT 1""",
            (candidate_id,),
        ).fetchone()
        if not promoted_by_da:
            return {
                "blocked": "prospect_not_daily_acquisition_promotion",
                "candidate_id": candidate_id,
                "customer_id": customer_id,
            }

        customer_row = conn.execute(
            "SELECT * FROM customers WHERE id=?", (customer_id,)
        ).fetchone()
        if not customer_row:
            return {
                "blocked": "customer_not_found",
                "candidate_id": candidate_id,
                "customer_id": customer_id,
            }
        customer = dict(customer_row)
        if customer.get("source_primary")!="Prospect Discovery" or customer.get("source_ref")!=candidate_id:
            return {"blocked":"customer_promotion_identity_mismatch","candidate_id":candidate_id,"customer_id":customer_id}
        lifecycle = CLS.automatic_outreach_guard(conn, customer_id)
        if not lifecycle["allowed"]:
            return {
                "blocked": lifecycle["blocked"],
                "candidate_id": candidate_id,
                "customer_id": customer_id,
                "lifecycle": lifecycle,
            }

        eligibility=FIRST_V3.state(conn,customer_id)
        if not eligibility["eligible"]:
            if eligibility["state"]=="awaiting_approval":
                existing=conn.execute("SELECT task_id FROM email_outbox WHERE id=?",(eligibility.get("outbox_id"),)).fetchone()
                return {"created":False,"reused":True,"task_created":False,"task_id":existing["task_id"] if existing else None,
                        "outbox_id":eligibility["outbox_id"],"channel":eligibility["channel"],"daily_acquisition":True}
            return {"blocked":eligibility["state"],"candidate_id":candidate_id,"customer_id":customer_id}
        marker = f"agent_source=prospect:{candidate_id}:initial"
        task_rows = [
            dict(r)
            for r in conn.execute(
                """SELECT * FROM tasks
                   WHERE customer_id=? AND note LIKE ?
                   ORDER BY created_at,id""",
                (customer_id, marker + "\n%"),
            ).fetchall()
        ]
        if len(task_rows) > 1:
            return {
                "blocked": "duplicate_first_touch_tasks",
                "candidate_id": candidate_id,
                "customer_id": customer_id,
                "task_ids": [x["id"] for x in task_rows],
            }

        if task_rows:
            task = task_rows[0]
            if task.get("status") != "open" or not task.get("is_send"):
                return {
                    "blocked": "existing_first_touch_not_reusable",
                    "candidate_id": candidate_id,
                    "customer_id": customer_id,
                    "task_id": task.get("id"),
                    "task_status": task.get("status"),
                }
            task_id = task["id"]
            task_created = False
        else:
            if not INV.first_touch_clear(conn,customer_id):
                return {"blocked":"existing_communication_or_initial_work","candidate_id":candidate_id,"customer_id":customer_id}
            already_contacted = conn.execute(
                """SELECT 1
                   WHERE EXISTS(
                     SELECT 1 FROM email_outbox
                     WHERE customer_id=? AND status='sent'
                   ) OR EXISTS(
                     SELECT 1 FROM whatsapp_outbox
                     WHERE customer_id=? AND status='sent'
                   ) OR EXISTS(
                     SELECT 1 FROM events
                     WHERE customer_id=? AND direction IN ('out','outbound')
                       AND channel IN ('email','whatsapp','linkedin','phone')
                       AND COALESCE(event_type,'')<>'准备'
                   )
                   LIMIT 1""",
                (customer_id, customer_id, customer_id),
            ).fetchone()
            if already_contacted:
                return {
                    "blocked": "customer_already_contacted",
                    "candidate_id": candidate_id,
                    "customer_id": customer_id,
                }

            import prospect_procurement_first_v3 as PROCUREMENT_STAGE
            if PROCUREMENT_STAGE.enabled() and PROCUREMENT_STAGE.linked(conn,customer_id):
                stage=PROCUREMENT_STAGE.assessment(conn,customer_id)
                eligible_routes=[dict(x) for x in conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",(stage.get("selected_contact_id"),customer_id))]
            else:
                eligible_routes=FIRST_V3.legacy_routes(conn,candidate,customer_id)
            if not eligible_routes:
                return {"blocked":"no_source_bound_official_email","candidate_id":candidate_id,"customer_id":customer_id}
            route_ids={f["id"] for f in eligible_routes}
            state="recommended"
            options=[x for x in _formal_contact_options(conn,customer_id,candidate_id,state,None)
                     if x["formal"]["id"] in route_ids]
            sendable = None
            for option in options:
                formal = option["formal"]
                if not formal.get("email"):
                    continue
                if formal.get("is_do_not_send") and not _temporary_research_dnd(formal):
                    continue
                verified = _verify_email(conn, formal)
                formal = dict(
                    conn.execute(
                        "SELECT * FROM contacts WHERE id=?", (formal["id"],)
                    ).fetchone()
                )
                if verified.get("result") == "通过" and not formal.get("is_do_not_send"):
                    sendable = formal
                    state = option["draft_state"]
                    break
            if not sendable:
                conn.commit()
                return {
                    "blocked": "no_verified_email",
                    "candidate_id": candidate_id,
                    "customer_id": customer_id,
                }

            try:
                timing = _safe_send_time(
                    customer,
                    "email",
                    conn=conn,
                    owner_user_id=customer.get("owner_user_id"),
                )
            except TypeError:
                timing = _safe_send_time(customer, "email")
            due = timing.get("send_at_beijing")
            if not due:
                conn.commit()
                return {
                    "blocked": timing.get("note") or "missing_safe_send_time",
                    "candidate_id": candidate_id,
                    "customer_id": customer_id,
                }

            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            fresh=FIRST_V3.state(conn,customer_id)
            if fresh["state"]!="task_missing":
                conn.rollback()
                return {"blocked":fresh["state"],"candidate_id":candidate_id,"customer_id":customer_id}
            task_id, task_created = _ensure_task(
                conn, customer_id, candidate_id, state, due, "email"
            )
            if task_created:
                conn.execute("UPDATE tasks SET note=note||?\n WHERE id=?",("\nv3_legacy_official_route=1", task_id))
            conn.commit()

        out = prepare_existing_first_touch_draft(
            conn,
            task_id,
            allowed_channels={"email"},
            approval_limits=approval_limits,
            actor="daily_acquisition",
        )
        conn.commit()
        return {
            **out,
            "task_id": task_id,
            "task_created": task_created,
            "daily_acquisition": True,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _prepare_initial(customer_id: str, candidate_id: str, prospect_state: str, prospect_contact_id: str | None) -> dict:
    conn = get_conn()
    try:
        customer_row = conn.execute("SELECT * FROM customers WHERE id=?", (customer_id,)).fetchone()
        if not customer_row:
            return {"blocked": "正式 CRM 客户不存在"}
        customer = dict(customer_row)
        if PRODUCT_V3.research_only_admission(conn,customer_id) or FIRST_V3.v2_review_required(customer_id):
            return {"blocked":"category_research_only_admission_requires_human_contact_review","research_only":True,"created_outbox":False}
        if FIRST_V3.communication(conn,customer_id) or FIRST_V3.outboxes(conn,customer_id) or FIRST_V3.tasks(conn,customer_id):
            return {"blocked":"existing_communication_or_initial_work","created":False}
        # Re-check obvious non-buyers before spending work on contact/MX/timezone/AI.
        # Legacy prospects may have reached CRM under weaker discovery rules.
        unrelated = _obvious_unrelated_nonbuyer(conn, candidate_id)
        if unrelated:
            stopped = _auto_close_unrelated_initial(
                conn, customer_id, candidate_id, unrelated
            )
            conn.commit()
            return {
                "blocked": stopped["reason"],
                "failure_kind": "unrelated_nonbuyer",
                "auto_rejected": True,
                "closed_human_gates": stopped["closed_human_gates"],
            }
        import prospect_procurement_first_v3 as PROCUREMENT_STAGE
        if PROCUREMENT_STAGE.enabled():
            stage=PROCUREMENT_STAGE.assessment(conn,customer_id)
            if stage["scoped"] and not stage["ready"]:
                return {"blocked":"procurement_research_wait","research_only":True,"procurement":stage}
        options = _formal_contact_options(conn, customer_id, candidate_id, prospect_state, prospect_contact_id)
        if not options:
            tid = _ensure_human_gate_task(
                conn, customer_id, candidate_id, "入 CRM 后没有可用联系人",
                gate_type="no_contact",
                evidence={"prospect_state": prospect_state},
            )
            conn.commit()
            return {
                "blocked": "入 CRM 后没有可用联系人",
                "human_task_id": tid, "recovery_task_id": tid, "auto_recovery": True,
            }
        products = _products(conn, candidate_id, 3)

        contact = None
        channel = None
        draft_state = prospect_state
        verify = None
        verify_attempts = []
        for option in options:
            candidate_contact = option["formal"]
            if candidate_contact.get("is_do_not_send") and not _temporary_research_dnd(candidate_contact):
                continue
            if candidate_contact.get("email"):
                check = _verify_email(conn, candidate_contact)
                verify_attempts.append({"contact_id": candidate_contact["id"], **check})
                candidate_contact = dict(conn.execute(
                    "SELECT * FROM contacts WHERE id=?", (candidate_contact["id"],)
                ).fetchone())
                if check.get("result") == "通过" and not candidate_contact.get("is_do_not_send"):
                    contact = candidate_contact
                    channel = "email"
                    draft_state = option["draft_state"]
                    verify = check
                    break
            if candidate_contact.get("whatsapp") and not candidate_contact.get("is_do_not_send"):
                contact = candidate_contact
                channel = "whatsapp"
                draft_state = option["draft_state"]
                break

        if channel is None or contact is None:
            reason = "所有已确认联系人都没有通过 MX 的邮箱，也没有已确认 WhatsApp"
            tid = _ensure_human_gate_task(
                conn, customer_id, candidate_id, reason,
                gate_type="no_valid_email",
                evidence={
                    "email_verify": verify,
                    "email_verify_attempts": verify_attempts,
                    "also_missing_confirmed_whatsapp": True,
                },
            )
            conn.commit()
            return {
                "blocked": reason,
                "human_task_id": tid,
                "email_verify": verify,
                "recovery_task_id": tid,
                "auto_recovery": True,
                "email_verify_attempts": verify_attempts,
            }

        timing = _safe_send_time(customer, channel)
        if not timing.get("send_at_beijing"):
            reason = timing.get("note") or "无法计算安全发送时间"
            tid = _ensure_human_gate_task(
                conn, customer_id, candidate_id, reason,
                gate_type="no_timezone",
                evidence={"contact_id": contact.get("id"), "channel": channel, "timing": timing},
            )
            conn.commit()
            return {
                "blocked": reason,
                "human_task_id": tid,
                "contact_id": contact.get("id"),
                "recovery_task_id": tid,
                "auto_recovery": True,
            }
        approval_budget = ABS.check(conn, channel,customer_id=customer["id"])
        if not approval_budget["allowed"]:
            conn.commit()
            return {
                "blocked": "approval_cap_reached",
                "approval_budget": approval_budget,
                "contact_id": contact.get("id"),
                "channel": channel,
            }
        # Persist any MX verification before the model call so a slow Codex request
        # never holds a SQLite write transaction.
        conn.commit()
        ai_draft = IOAI.generate(
            conn, candidate_id, customer, contact, channel, draft_state == "gateway"
        )
        if ai_draft.get("failure_kind")=="provider_quota_wait":
            tid=_ensure_provider_wait_task(conn,customer_id,candidate_id,channel,"provider_quota_wait",ai_draft,draft_state)
            conn.commit()
            return {"blocked":"provider_quota_wait","failure_kind":"provider_quota_wait","provider_attempts":0,"retryable":True,"waiting_task_id":tid}
        if not ai_draft.get("ok"):
            reason = ai_draft.get("blocked") or "AI 个性化首轮开发文案未通过安全检查"
            if channel=="email" and ai_draft.get("failure_kind")=="pre_provider_admission":
                import prospect_first_touch_qev as QDEP
                if reason in QDEP.WAIT|QDEP.FAIL and not FIRST_V3.tasks(conn,customer_id) and not FIRST_V3.communication(conn,customer_id) and not FIRST_V3.outboxes(conn,customer_id):
                    tid,created=_ensure_task(conn,customer_id,candidate_id,draft_state,timing["send_at_beijing"],channel)
                    if created:
                        conn.execute("UPDATE tasks SET processing_state='prospect_draft_running' WHERE id=? AND status='open'",(tid,))
                        if QDEP.park(conn,tid,customer,contact,reason):
                            conn.commit()
                            return {"blocked":reason,"failure_kind":"qev_dependency","auto_recovery":True,"provider_attempts":0,"task_id":tid,"candidate_id":candidate_id,"contact_id":contact["id"]}
                        conn.rollback()
            notice = _persist_initial_ai_alert(
                conn, customer, candidate_id, channel, ai_draft
            )
            if ai_draft.get("failure_kind")=="personal_mailbox_not_ready":
                conn.commit()
                return {"blocked":reason,
                        "failure_kind":"personal_mailbox_not_ready",
                        "provider_attempts":0,"created":False,
                        "notification_id":notice.get("id"),
                        "customer_id":customer_id,"channel":channel}
            if ai_draft.get("failure_kind") == "provider_error":
                tid = _ensure_provider_wait_task(
                    conn, customer_id, candidate_id, channel, reason, ai_draft, draft_state
                )
                conn.commit()
                return {
                    "blocked": reason,
                    "failure_kind": "provider_error",
                    "waiting_task_id": tid,
                    "retryable": True,
                    "provider_attempts": ai_draft.get("provider_attempts"),
                    "notification_id": notice.get("id"),
                    "contact_id": contact.get("id"),
                    "channel": channel,
                    "ai_provider": (ai_draft.get("provider") or {}).get("mode"),
                }
            # The failure notice is durable before slow website/AI work.
            # Never hold the SQLite writer while another service is called.
            conn.commit()
            unrelated = _obvious_unrelated_nonbuyer(conn, candidate_id)
            if not unrelated:
                refresh = _refresh_official_site_evidence(conn, candidate_id)
                conn.commit()
                if refresh.get("refreshed"):
                    unrelated = _obvious_unrelated_nonbuyer(conn, candidate_id)
            if unrelated:
                stopped = _auto_close_unrelated_initial(
                    conn, customer_id, candidate_id, unrelated
                )
                conn.commit()
                return {
                    "blocked": stopped["reason"],
                    "failure_kind": "unrelated_nonbuyer",
                    "auto_rejected": True,
                    "closed_human_gates": stopped["closed_human_gates"],
                    "notification_id": notice.get("id"),
                    "contact_id": contact.get("id"),
                    "channel": channel,
                    "ai_provider": (ai_draft.get("provider") or {}).get("mode"),
                    "ai_metadata": ai_draft.get("metadata"),
                }

            # Deterministic rules could not settle the ambiguity. Ask the same real
            # Provider for a narrow evidence-grounded buyer/nonbuyer judgment before
            # involving the user. This triage has no draft/approval/send authority.
            triage = _provider_triage_decision(conn, candidate_id)
            if triage.get("auto_nonbuyer"):
                provider_nonbuyer = {
                    "kind": "provider_triage",
                    "signals": [x.get("excerpt") for x in triage.get("evidence_refs") or [] if x.get("excerpt")],
                    "reason": (
                        f"Provider 官网复核判断为非目标客户（{triage.get('business_role') or 'unknown'}，"
                        f"置信度 {float(triage.get('confidence') or 0):.2f}）："
                        f"{triage.get('reason') or '官网证据不支持聚合物添加剂采购角色'}"
                    ),
                }
                stopped = _auto_close_unrelated_initial(
                    conn, customer_id, candidate_id, provider_nonbuyer
                )
                conn.commit()
                return {
                    "blocked": stopped["reason"],
                    "failure_kind": "unrelated_nonbuyer",
                    "auto_rejected": True,
                    "closed_human_gates": stopped["closed_human_gates"],
                    "provider_triage": triage,
                    "notification_id": notice.get("id"),
                    "contact_id": contact.get("id"),
                    "channel": channel,
                }

            if triage.get("auto_relevant"):
                # The triage evidence insert opens a transaction. Release it
                # before the next Provider call, just like the first call.
                conn.commit()
                # Retry the actual outreach Provider once with the triage result as
                # business-role context only. The normal copy safety checks still apply.
                retried = IOAI.generate(
                    conn, candidate_id, customer, contact, channel,
                    draft_state == "gateway", prospect_triage=triage,
                )
                if retried.get("ok"):
                    ai_draft = retried
                else:
                    retry_reason = retried.get("blocked") or reason
                    if retried.get("failure_kind")=="provider_quota_wait":
                        tid=_ensure_provider_wait_task(conn,customer_id,candidate_id,channel,"provider_quota_wait",retried,draft_state)
                        conn.commit()
                        return {"blocked":"provider_quota_wait","failure_kind":"provider_quota_wait","provider_attempts":0,"retryable":True,"waiting_task_id":tid}
                    if retried.get("failure_kind") == "provider_error":
                        tid = _ensure_provider_wait_task(
                            conn, customer_id, candidate_id, channel, retry_reason, retried, draft_state
                        )
                        conn.commit()
                        return {
                            "blocked": retry_reason,
                            "failure_kind": "provider_error",
                            "waiting_task_id": tid,
                            "retryable": True,
                            "provider_triage": triage,
                            "notification_id": notice.get("id"),
                            "contact_id": contact.get("id"),
                            "channel": channel,
                        }
                    _append_provider_triage_notice(conn, candidate_id, triage)
                    gate_reason = (
                        retry_reason + "；Provider 客户类型复核已判断为相关采购场景，但首触达文案仍未通过安全检查："
                        + str(triage.get("reason") or "")
                    )
                    tid = _ensure_human_gate_task(
                        conn, customer_id, candidate_id, gate_reason,
                        evidence={"provider_triage": triage, "ai_metadata": retried.get("metadata") or {}},
                    )
                    conn.commit()
                    return {
                        "blocked": gate_reason,
                        "failure_kind": retried.get("failure_kind"),
                        "human_task_id": tid,
                        "provider_triage": triage,
                        "notification_id": notice.get("id"),
                        "contact_id": contact.get("id"),
                        "channel": channel,
                        "ai_provider": (retried.get("provider") or {}).get("mode"),
                        "ai_metadata": retried.get("metadata"),
                    }
            else:
                _append_provider_triage_notice(conn, candidate_id, triage)
                triage_note = str(triage.get("reason") or "Provider 未能给出可靠结论")
                gate_reason = (
                    reason + f"；Provider 客户类型复核仍不确定（置信度 {float(triage.get('confidence') or 0):.2f}）：{triage_note}"
                )
                tid = _ensure_human_gate_task(
                    conn, customer_id, candidate_id, gate_reason,
                    evidence={"provider_triage": triage, "ai_metadata": ai_draft.get("metadata") or {}},
                )
                conn.commit()
                return {
                    "blocked": gate_reason,
                    "failure_kind": ai_draft.get("failure_kind"),
                    "human_task_id": tid,
                    "provider_triage": triage,
                    "notification_id": notice.get("id"),
                    "contact_id": contact.get("id"),
                    "channel": channel,
                    "ai_provider": (ai_draft.get("provider") or {}).get("mode"),
                    "ai_metadata": ai_draft.get("metadata"),
                }

        _resolve_initial_ai_alert(conn, candidate_id)
        task_id, task_created = _ensure_task(
            conn, customer_id, candidate_id, draft_state, timing["send_at_beijing"], channel
        )
        if channel == "email":
            draft = _create_email_draft(
                conn, customer, contact, task_id, candidate_id, draft_state, ai_draft
            )
        else:
            draft = _create_wa_draft(
                conn, customer, contact, task_id, candidate_id, draft_state, ai_draft
            )
        if draft.get("outbox_id"):
            old = customer.get("status")
            if old != "待审批":
                conn.execute("UPDATE customers SET status='待审批',updated_at=? WHERE id=?", (now_str(), customer_id))
                SV.log_change(
                    conn, "customers", customer_id, "status", old, "待审批",
                    reason=f"Agent 已准备 {draft['channel']} 待审批首触达；未发送", actor="agent",
                )
        conn.commit()
        return {
            "task_id": task_id,
            "task_created": task_created,
            "contact_id": contact.get("id"),
            "email_verify": verify,
            "email_verify_attempts": verify_attempts,
            "draft_state": draft_state,
            **draft,
        }
    finally:
        conn.close()


def _promote(candidate_id: str, state: str) -> dict:
    conn = get_conn()
    try:
        guard = PPS.promotion_guard(conn, candidate_id)
        if not guard.get("automatic_can_promote",guard.get("can_promote")):
            return {
                "action": "promote",
                "promoted": False,
                "blocked": True,
                "hard_blocks": guard.get("hard_blocks") or [],
                "override_blocks": guard.get("override_blocks") or [],
                "warnings": guard.get("warnings") or [],
            }
        preferred = _preferred_prospect_contact(conn, candidate_id, state)
        result = PPS.promote_candidate(conn, candidate_id, actor="agent")
        conn.commit()
    finally:
        conn.close()

    if result.get("next_action")=="first_touch":
        conn=get_conn()
        try:
            initial=prepare_existing_first_touch_draft(conn,result["task_id"],allowed_channels={"email"},actor="agent")
            conn.commit()
        finally:conn.close()
    elif result.get("research_only_admission") or FIRST_V3.v2_review_required(result["customer_id"]):
        initial={"research_only":True,"created":False}
    else:
        initial=_prepare_initial(result["customer_id"],candidate_id,state,preferred.get("id") if preferred else None)
    return {
        "action": "promote_and_prepare",
        "promoted": True,
        "customer_id": result["customer_id"],
        "promotion": result,
        "initial": initial,
    }


def promote_only(candidate_id: str, *, actor: str = "daily_acquisition") -> dict:
    """Guard-clean Promotion without Task/outbox preparation."""
    conn = get_conn()
    try:
        guard = PPS.promotion_guard(conn, candidate_id)
        if not guard.get("automatic_can_promote",guard.get("can_promote")) or guard.get("requires_mixed_confirmation"):
            return {
                "action": "promote_only",
                "promoted": False,
                "blocked": True,
                "candidate_id": candidate_id,
                "requires_mixed_confirmation": bool(
                    guard.get("requires_mixed_confirmation")
                ),
                "hard_blocks": guard.get("hard_blocks") or [],
                "override_blocks": guard.get("override_blocks") or [],
                "warnings": guard.get("warnings") or [],
            }
        result = PPS.promote_candidate(conn, candidate_id, actor=actor)
        conn.commit()
        return {
            "action": "promote_only",
            "promoted": bool(result.get("created") or result.get("idempotent")),
            "candidate_id": candidate_id,
            "customer_id": result.get("customer_id"),
            "promotion": result,
            "creates_outbound_drafts": False,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _provider_retry_state(conn, candidate_id: str, stored_state: str | None) -> str:
    if stored_state in {"recommended", "gateway"}:
        return str(stored_state)
    rows = conn.execute(
        """SELECT role_type,is_gateway FROM prospect_contacts
           WHERE candidate_id=? AND verification_status='accepted'
           ORDER BY is_primary DESC,confidence DESC,created_at,id""",
        (candidate_id,),
    ).fetchall()
    if any(str(r["role_type"] or "") in RELEVANT_ROLES for r in rows):
        return "recommended"
    if any(bool(r["is_gateway"]) for r in rows):
        return "gateway"
    return "gateway"


def _close_provider_wait_task(task_id: str, outcome: str) -> None:
    conn = get_conn()
    try:
        row = conn.execute("SELECT status,note FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row or row["status"] != "open":
            return
        note = str(row["note"] or "")
        if ":initial-provider-wait" not in note:
            return
        stamp = now_str()
        note = note.rstrip() + f"\nprovider_wait_resolved={outcome}\nprovider_wait_resolved_at={stamp}"
        conn.execute(
            """UPDATE tasks
               SET status='closed',done_at=?,updated_at=?,note=?,processing_state='idle'
               WHERE id=? AND status='open'""",
            (stamp, stamp, note, task_id),
        )
        TGS.resolve_gate(
            conn, task_id,
            reason=f"Provider wait resolved: {outcome}",
            actor="agent",
        )
        conn.commit()
    finally:
        conn.close()


def _retry_initial_provider_wait(item: dict) -> dict:
    candidate_id = str(item.get("source_ref") or "")
    customer_id = str(item.get("customer_id") or "")
    task_id = str(item.get("task_id") or "")
    conn = get_conn()
    try:
        task = conn.execute(
            "SELECT * FROM tasks WHERE id=? AND customer_id=? AND status='open'",
            (task_id, customer_id),
        ).fetchone()
        if not task or ":initial-provider-wait" not in str(task["note"] or ""):
            return {"item": item, "status": "skipped", "reason": "provider_wait_not_open"}
        prospect = conn.execute(
            "SELECT crm_customer_id FROM prospect_candidates WHERE id=?",
            (candidate_id,),
        ).fetchone()
        if not prospect or prospect["crm_customer_id"] != customer_id:
            return {"item": item, "status": "needs_human", "reason": "provider_wait_customer_mismatch"}
        gate = TGS.current_gate(conn, task_id)
        if gate:
            recovery = TGS.recovery_state(gate)
            if recovery.get("state") == "exhausted":
                return {
                    "item": item, "status": "needs_human",
                    "reason": "provider_gate_exhausted", "gate": gate,
                }
            if not recovery.get("due"):
                return {
                    "item": item, "status": "waiting",
                    "reason": "provider_gate_not_due",
                    "next_check_at": recovery.get("next_check_at"),
                    "gate": gate,
                }
        retry_state = _provider_retry_state(conn, candidate_id, item.get("retry_state"))
        preferred = _preferred_prospect_contact(conn, candidate_id, retry_state)
        preferred_id = preferred.get("id") if preferred else None
    finally:
        conn.close()

    conn=get_conn()
    try:
        prior=FIRST_V3.tasks(conn,customer_id)
        if FIRST_V3.communication(conn,customer_id) or FIRST_V3.outboxes(conn,customer_id):
            initial={"blocked":"existing_communication_or_initial_work"}
        elif len(prior)==1 and prior[0]["status"]=="open":
            initial=prepare_existing_first_touch_draft(conn,prior[0]["id"],actor="agent",
                recovery_task_id=task_id,allowed_channels={"email","whatsapp"})
            conn.commit()
        elif prior:
            initial={"blocked":"duplicate_or_terminal_first_touch"}
        else:
            initial=None
    finally:conn.close()
    if initial is None:
        initial = _prepare_initial(customer_id,candidate_id,retry_state,preferred_id)
    if initial.get("failure_kind")=="provider_quota_wait":
        return {"item":item,"initial":initial,"status":"waiting","reason":"provider_quota_wait","retryable":True}
    if initial.get("failure_kind") == "provider_error":
        conn = get_conn()
        try:
            gate = TGS.current_gate(conn, task_id)
            recovery_result = None
            if gate:
                recovery_result = TGS.record_recovery_check(
                    conn, task_id,
                    result="provider_still_unavailable",
                    actor="agent",
                )
                updated_gate = recovery_result.get("gate") or gate
                recovery = recovery_result.get("recovery") or TGS.recovery_state(updated_gate)
                next_check = recovery.get("next_check_at")
                finalization = None
                if recovery.get("state") == "exhausted":
                    finalization = TGF.finalize_exhausted(
                        conn, task_id, actor="agent"
                    )
                elif next_check:
                    conn.execute(
                        """UPDATE tasks
                           SET due_date=?,next_worker_at=?,updated_at=?
                           WHERE id=? AND status='open'""",
                        (next_check, next_check, now_str(), task_id),
                    )
                conn.commit()
            else:
                recovery = None
        finally:
            conn.close()
        return {
            "item": item,
            "initial": initial,
            "status": (
                "needs_human"
                if recovery and recovery.get("state") == "exhausted"
                else "waiting"
            ),
            "retryable": not bool(recovery and recovery.get("state") == "exhausted"),
            "gate_recovery": recovery_result,
            "finalization": finalization if gate else None,
        }

    outbox_id = initial.get("outbox_id")
    if outbox_id:
        _close_provider_wait_task(task_id, f"awaiting_approval:{outbox_id}")
        return {"item": item, "initial": initial, "status": "processed"}

    if initial.get("blocked") == "approval_cap_reached":
        return {
            "item": item,
            "initial": initial,
            "status": "waiting",
            "reason": "approval_cap_reached",
            "retryable": True,
        }

    if initial.get("blocked"):
        _close_provider_wait_task(
            task_id, f"human_gate:{initial.get('failure_kind') or 'blocked'}"
        )
        return {"item": item, "initial": initial, "status": "needs_human"}

    return {
        "item": item,
        "initial": initial,
        "status": "error",
        "error": "provider_retry_finished_without_outbox_or_block",
    }


def _initial_work_status(initial: dict, *, promoted: bool = True) -> str:
    if initial.get("auto_recovery"):
        return "waiting"
    if initial.get("blocked") == "approval_cap_reached":
        return "waiting"
    if initial.get("failure_kind") in ("provider_error","provider_quota_wait"):
        return "waiting"
    if not promoted or initial.get("blocked"):
        return "needs_human"
    return "processed"


def process_one(item: dict) -> dict:
    candidate_id = item["source_ref"]
    state = item["state"]
    if item.get("inventory_fingerprint"):
        conn=get_conn()
        try:
            authorized=INV.recheck(conn,item)
        finally:conn.close()
        if not authorized:return {"item":item,"status":"waiting","inventory_skipped":True,"reason":"inventory_evidence_or_identity_changed"}
    if item.get("qg08_research_only"):
        conn=get_conn()
        try:
            authorized=QG08.recheck_research(
                conn,candidate_id,item.get("qg08_evidence_hash"))
        finally:
            conn.close()
        if not authorized:
            return {"item":item,"status":"waiting",
                    "reason":"QG-08 research evidence/stage changed, not authorized"}
        research=_research(candidate_id)
        # CATEGORY research is deliberately separate from the existing
        # 'recommended' or 'gateway' CRM promotion and first-touch path.
        return {"item":item,"research":research,"status":"researched",
                "qg08_research_only":True,"promoted":False,
                "created_outbox":False}
    if state == "provider_retry":
        return _retry_initial_provider_wait(item)
    if state=="cached_channel_verification":
        verified=_reuse_discovery_verified_gateway(candidate_id)
        return {
            "item":item,"status":"researched" if verified else "waiting",
            "research":{
                "action":"cached_company_contact_verified",
                "accepted_contact_ids":verified,"website_requests":0,
                "created_outbox":False,"no_customer_promotion":True,
            },
        }
    if state == "review_triage":
        triage = _review_triage(candidate_id)
        return {
            "item": item,
            "triage": triage,
            "status": (
                "waiting" if triage.get("state_after") == "deferred" or triage.get("action")=="provider_quota_wait" else "researched"
            ),
        }
    if state in {"contacts", "deep_research"}:
        research = _research(candidate_id)
        # Continue in the same run if research safely converted the prospect.
        if research.get("state_after") in {"recommended", "gateway"}:
            follow = _promote(candidate_id, research["state_after"])
            initial = follow.get("initial") or {}
            status = _initial_work_status(initial)
            return {"item": item, "research": research, "followup": follow, "status": status}
        return {
            "item": item,
            "research": research,
            "status": (
                "needs_human"
                if research.get("state_after") in {"review", "identity_repair"}
                else "researched"
            ),
        }
    if state in {"recommended", "gateway"}:
        out = _promote(candidate_id, state)
        return {
            "item": item,
            "result": out,
            "status": _initial_work_status(
                out.get("initial") or {},
                promoted=bool(out.get("promoted")),
            ),
        }
    return {"item": item, "status": "skipped", "reason": "not an auto-process state"}


DEFAULT_AI_RESEARCH_WORKERS_PG = 3
MAX_AI_RESEARCH_WORKERS = 5


def _ai_research_workers(dialect: str = "sqlite") -> int:
    env_raw = os.environ.get("CRM_AI_RESEARCH_WORKERS")
    if env_raw is None or not str(env_raw).strip():
        return DEFAULT_AI_RESEARCH_WORKERS_PG if dialect == "postgresql" else 1
    try:
        return max(1, min(int(env_raw), MAX_AI_RESEARCH_WORKERS))
    except (TypeError, ValueError):
        return DEFAULT_AI_RESEARCH_WORKERS_PG if dialect == "postgresql" else 1


def _execute_reserved_research_item(item: dict) -> dict:
    try:
        if item.get("state") == "review_triage":
            triage = _review_triage(item["source_ref"])
            return {
                "item": item,
                "triage": triage,
                "status": (
                    "waiting"
                    if triage.get("state_after") == "deferred"
                    or triage.get("action") == "provider_quota_wait"
                    else "researched"
                ),
            }
        if item.get("state") == "cached_channel_verification":
            verified = _reuse_discovery_verified_gateway(item["source_ref"])
            return {
                "item": item,
                "status": "researched" if verified else "waiting",
                "research": {
                    "action": "cached_company_contact_verified",
                    "accepted_contact_ids": verified,
                    "website_requests": 0,
                    "created_outbox": False,
                    "no_customer_promotion": True,
                },
            }
        verified = _reuse_discovery_verified_gateway(item["source_ref"])
        if verified:
            current = next(
                (
                    x
                    for x in _prospect_items([item["source_ref"]])
                    if x.get("id") == item["source_ref"]
                ),
                None,
            )
            if current and current.get("agent_state") in {
                "category_review",
                "category_evidence_wait",
                "recommended",
                "gateway",
            }:
                return {
                    "item": item,
                    "status": "researched",
                    "research": {
                        "action": "cached_company_contact_verified",
                        "accepted_contact_ids": verified,
                        "state_after": current["agent_state"],
                        "website_requests": 0,
                        "created_outbox": False,
                    },
                }
        research = _research(item["source_ref"])
        return {
            "item": item,
            "research": research,
            "status": (
                "needs_human"
                if research.get("state_after") in {"review", "identity_repair"}
                else "researched"
            ),
        }
    except Exception as exc:
        return {"item": item, "status": "error", "error": str(exc)}


def _process_research_only_unlocked(
    limit: int = 5, *, states: set[str] | None = None,
    actor: str = "agent_work", acquisition_run_id: str | None = None,
    triage_slots: int | None = None,
    new_slots: int | None = None,
) -> dict:
    limit = max(1, min(int(limit or 5), 20))
    allowed = set(states or {
        "cached_channel_verification","contacts","deep_research","review_triage"
    })
    import time as _time
    import database_access as DB_ACCESS
    before = queue_snapshot(limit=500)
    triage_stock_captured_at = _time.monotonic()
    triage_stock_backlog = int((before.get("counts") or {}).get("review_triage") or 0)
    conn = get_conn()
    try:
        dialect = DB_ACCESS.db_dialect(conn)
        candidates=RESEARCH_CONTINUITY.eligible_items(
            conn, before["auto"], stock_backlog=triage_stock_backlog
        )
        selected = _select_research_work(
            candidates, limit=limit, allowed=allowed,
            triage_slots=triage_slots, new_slots=new_slots,
        )
        run_id = IdGen(conn, "agent_work_runs", "AWR").next()
        started = now_str()
        conn.execute(
            """INSERT INTO agent_work_runs(
                 id,status,requested_limit,actor,acquisition_run_id,started_at,result_json
               ) VALUES(?,'running',?,?,?,?,?)""",
            (run_id, limit, actor, acquisition_run_id, started, "{}"),
        )
        conn.commit()
    finally:
        conn.close()

    import release_drain as DRAIN
    workers = _ai_research_workers(dialect)
    results = []
    idx = 0
    while idx < len(selected):
        if DRAIN.holding("crm"):
            break
        wave_start = idx
        wave_ready: list[tuple[int, dict]] = []
        wave_results: dict[int, dict] = {}
        # Reserve daily budget & verify inventory atomically on the main thread
        # before dispatching distinct candidates concurrently to I/O/AI workers.
        while idx < len(selected) and len(wave_ready) < workers:
            if DRAIN.holding("crm"):
                break
            item = selected[idx]
            slot = idx
            idx += 1
            try:
                conn = get_conn()
                try:
                    reserved = RESEARCH_CONTINUITY.reserve(
                        conn, run_id, item,
                        stock_backlog=triage_stock_backlog,
                        stock_backlog_captured_at=triage_stock_captured_at,
                    )
                    if reserved is None:
                        wave_results[slot] = {
                            "item": item,
                            "status": "waiting",
                            "research_budget_blocked": True,
                            "reason": "prospect_daily_budget_unavailable",
                        }
                        continue
                    item = reserved
                    authorized = INV.recheck(conn, item)
                    if authorized and item.get("qg08_research_only"):
                        authorized = QG08.recheck_research(
                            conn, item["source_ref"], item.get("qg08_evidence_hash")
                        )
                finally:
                    conn.close()
                if not authorized:
                    wave_results[slot] = {
                        "item": item,
                        "status": "waiting",
                        "inventory_skipped": True,
                        "reason": "inventory_evidence_or_identity_changed",
                    }
                    continue
                if item.get("state") == "cached_channel_verification":
                    wave_results[slot] = _execute_reserved_research_item(item)
                    continue
                wave_ready.append((slot, item))
            except Exception as exc:
                wave_results[slot] = {"item": item, "status": "error", "error": str(exc)}

        if len(wave_ready) == 1:
            slot, item = wave_ready[0]
            wave_results[slot] = _execute_reserved_research_item(item)
        elif len(wave_ready) > 1:
            with ThreadPoolExecutor(max_workers=len(wave_ready), thread_name_prefix="crm-ai-research") as pool:
                futs = [
                    (slot, item, pool.submit(contextvars.copy_context().run, _execute_reserved_research_item, item))
                    for slot, item in wave_ready
                ]
                for slot, item, fut in futs:
                    try:
                        wave_results[slot] = fut.result()
                    except Exception as exc:
                        wave_results[slot] = {"item": item, "status": "error", "error": str(exc)}

        for slot in range(wave_start, idx):
            if slot in wave_results:
                results.append(wave_results[slot])

    after = queue_snapshot(limit=500)
    summary = {
        "selected": len(selected),
        "processed": 0,
        "researched": sum(1 for x in results if x.get("status") == "researched"),
        "needs_human": sum(1 for x in results if x.get("status") == "needs_human"),
        "waiting": sum(1 for x in results if x.get("status") == "waiting"),
        "errors": sum(1 for x in results if x.get("status") == "error"),
        "approval_delta": 0,
        "auto_before": before["counts"]["auto"],
        "auto_after": after["counts"]["auto"],
        "research_only": True,
        "states": sorted(allowed),
        "triage_selected":sum(x["state"]=="review_triage" for x in selected),
        "triage_slots":triage_slots,
        "concurrency_workers": workers,
    }
    payload = {"run_id": run_id, "summary": summary, "results": results,
               "prospect_budget_ledger":1 if any((x.get("item") or {}).get("research_budget_day") for x in results) else 0}
    conn = get_conn()
    try:
        conn.execute(
            """UPDATE agent_work_runs SET status=?,finished_at=?,result_json=? WHERE id=?""",
            ("completed" if summary["errors"] == 0 else "completed_with_errors",
             now_str(), json.dumps(payload, ensure_ascii=False), run_id),
        )
        conn.commit()
    finally:
        conn.close()
    return payload


def _select_research_work(auto: list[dict], *, limit: int,
                          allowed: set[str], triage_slots: int | None = None,
                          new_slots: int | None = None) -> list[dict]:
    """Final execution-side split quota (new vs stock triage) + quality/market ranking."""
    selected = []
    triage_left = None if triage_slots is None else max(0, int(triage_slots))
    new_left = None if new_slots is None else max(0, int(new_slots))
    # Consume previously grounded AI research instructions BEFORE repeating
    # a generic cold website pass. Cached verified-channel checks still go
    # first because they reuse evidence with zero provider/network requests.
    # Within each bucket (including review_triage stock backlog), rank strictly
    # by market priority + customer quality + review priority + v2 score.
    prioritized = sorted(
        auto,
        key=lambda x: (
            INV.priority(x),
            _market_priority_rank(x),
            -RESEARCH_CONTINUITY.quality_priority(x),
            -int(x.get("review_priority") or 0),
            -float((x.get("v2_score") or {}).get("total_score") or 0),
        ),
    )
    seen=set()
    if int(limit)<=0:return []
    if "cached_channel_verification" in allowed and any(x.get("state") in {"contacts","deep_research"} and x.get("state") in allowed for x in prioritized):
        cache_cap=int(limit)//3
        cached=[x for x in prioritized if x.get("state")=="cached_channel_verification"]
        prioritized=cached[:cache_cap]+[x for x in prioritized if x.get("state")!="cached_channel_verification"]+cached[cache_cap:]
    for item in prioritized:
        state = item.get("state")
        if state not in allowed or item.get("source_ref") in seen:
            continue
        if state == "review_triage" and triage_left is not None:
            if triage_left <= 0:
                continue
            triage_left -= 1
        elif state in {"contacts", "deep_research"} and new_left is not None:
            if new_left <= 0:
                continue
            new_left -= 1
        selected.append(item)
        seen.add(item.get("source_ref"))
        if len(selected) >= max(0, int(limit)):
            break
    return selected


def _process_deep_research_unlocked(limit: int = 5) -> dict:
    return _process_research_only_unlocked(limit, states={"deep_research"})


def _process_batch_unlocked(limit: int = 5, *, provider_only: bool = False) -> dict:
    limit = max(1, min(int(limit or 5), 20))
    import time as _time
    before = queue_snapshot(limit=500)
    triage_stock_captured_at = _time.monotonic()
    triage_stock_backlog = int((before.get("counts") or {}).get("review_triage") or 0)
    conn = get_conn()
    try:
        candidates=before["auto"]
        from outreach_conversion_recovery import provider_candidates
        eligible_provider_ids={x["task_id"] for x in provider_candidates(conn,candidates)}
        candidates=[item for item in candidates if (item.get("state")=="provider_retry" and item.get("task_id") in eligible_provider_ids) or (not provider_only and item.get("state")!="provider_retry")]
        candidates=RESEARCH_CONTINUITY.eligible_items(
            conn, candidates, stock_backlog=triage_stock_backlog
        )
        selected=candidates[:limit]
        run_id = IdGen(conn, "agent_work_runs", "AWR").next()
        started = now_str()
        conn.execute(
            """INSERT INTO agent_work_runs(id,status,requested_limit,started_at,result_json)
               VALUES(?,'running',?,?,?)""",
            (run_id, limit, started, "{}"),
        )
        conn.commit()
    finally:
        conn.close()

    import release_drain as DRAIN
    results = []
    for item in selected:
        if DRAIN.holding("crm"):
            break
        try:
            if RESEARCH_CONTINUITY.research_item(item):
                conn=get_conn()
                try:
                    reserved=RESEARCH_CONTINUITY.reserve(
                        conn, run_id, item,
                        stock_backlog=triage_stock_backlog,
                        stock_backlog_captured_at=triage_stock_captured_at,
                    )
                finally:conn.close()
                if reserved is None:
                    results.append({"item":item,"status":"waiting","research_budget_blocked":True,"reason":"prospect_daily_budget_unavailable"})
                    continue
                item=reserved
            parent_audit = SV.current_audit_context()
            with SV.audit_scope(
                run_id=run_id,
                evidence={
                    "parent_worker_run_id": parent_audit.get("worker_run_id"),
                    "agent_work_kind": item.get("kind"),
                    "agent_source_ref": item.get("source_ref"),
                    "agent_state": item.get("state"),
                    "customer_id": item.get("customer_id"),
                },
            ):
                results.append(process_one(item))
        except Exception as exc:
            results.append({
                "item": item,
                "status": "error",
                "error": str(exc),
            })

    after = queue_snapshot(limit=500)
    summary = {
        "selected": len(selected),
        "processed": sum(1 for x in results if x.get("status") == "processed"),
        "researched": sum(1 for x in results if x.get("status") == "researched"),
        "needs_human": sum(1 for x in results if x.get("status") == "needs_human"),
        "waiting": sum(1 for x in results if x.get("status") == "waiting"),
        "errors": sum(1 for x in results if x.get("status") == "error"),
        "approval_delta": after["counts"]["approval"] - before["counts"]["approval"],
        "auto_before": before["counts"]["auto"],
        "auto_after": after["counts"]["auto"],
    }
    payload = {"run_id": run_id, "summary": summary, "results": results,
               "prospect_budget_ledger":1 if any((x.get("item") or {}).get("research_budget_day") for x in results) else 0}
    conn = get_conn()
    try:
        conn.execute(
            """UPDATE agent_work_runs SET status=?,finished_at=?,result_json=? WHERE id=?""",
            ("completed" if summary["errors"] == 0 else "completed_with_errors",
             now_str(), json.dumps(payload, ensure_ascii=False), run_id),
        )
        conn.commit()
    finally:
        conn.close()
    return payload


def process_research_only_batch(
    limit: int = 5, *, actor: str = "agent_work",
    acquisition_run_id: str | None = None,
    triage_slots: int | None = None,
    new_slots: int | None = None,
) -> dict:
    """Research contacts/deep-review Prospects without Promotion or drafts."""
    if not _PROCESS_LOCK.acquire(blocking=False):
        return {
            "run_id": None,
            "status": "busy",
            "summary": {
                "selected": 0,
                "research_only": True,
                "states": ["contacts", "deep_research", "review_triage"],
            },
            "results": [],
        }
    try:
        return _process_research_only_unlocked(
            limit, actor=actor, acquisition_run_id=acquisition_run_id,
            triage_slots=triage_slots,
            new_slots=new_slots,
        )
    finally:
        _PROCESS_LOCK.release()


def process_deep_research_batch(limit: int = 5) -> dict:
    if not _PROCESS_LOCK.acquire(blocking=False):
        return {"run_id": None, "status": "busy", "summary": {"selected": 0, "research_only": True}, "results": []}
    try:
        return _process_deep_research_unlocked(limit)
    finally:
        _PROCESS_LOCK.release()


def process_batch(limit: int = 5, *, provider_only: bool = False) -> dict:
    if not _PROCESS_LOCK.acquire(blocking=False):
        snap = queue_snapshot(limit=1)
        return {
            "run_id": None,
            "status": "busy",
            "summary": {
                "selected": 0,
                "processed": 0,
                "researched": 0,
                "needs_human": 0,
                "waiting": 0,
                "errors": 0,
                "approval_delta": 0,
                "auto_before": snap["counts"]["auto"],
                "auto_after": snap["counts"]["auto"],
            },
            "results": [],
        }
    try:
        return _process_batch_unlocked(limit, provider_only=provider_only)
    finally:
        _PROCESS_LOCK.release()
