"""QG-02: commercial evidence tiers for research *prioritization* only.

Only Lanjing-origin quotes are strong demand signals. Legacy Luoke customer
quotes remain an explicitly separate, weaker hypothesis; neither creates a
purchase claim for an unrelated prospect or changes eligibility/outbound.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from zoneinfo import ZoneInfo
import prospect_exact_grade_evidence as EXACT

VERSION = "qg02-commercial-priority-v1"
TZ = ZoneInfo("Asia/Shanghai")
FOCUS_WINDOW = 4
FOCUS_SLOTS = 3
RECENT_DAYS = 90


def demand_signals(conn, *, now=None, active_codes=None):
    now=now or dt.datetime.now(TZ)
    cutoff=(now-dt.timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    allowed={str(code).upper():str(code) for code in (active_codes or [
        r["product_code"] for r in conn.execute(
            "SELECT product_code FROM discovery_products WHERE is_active=1"
        )
    ])}
    records=defaultdict(lambda:{"lanjing_quotes":0,"legacy_quotes":0,
                                "latest_quote":"","evidence":[]})
    for r in conn.execute(
        """SELECT q.id,q.product_code,q.created_at,c.source_primary
           FROM quotes q JOIN customers c ON c.id=q.customer_id
           WHERE q.created_at>=? ORDER BY q.created_at DESC,q.id DESC""",
        (cutoff,),
    ):
        code=allowed.get(str(r["product_code"] or "").upper())
        if not code:continue
        origin=str(r["source_primary"] or "")
        strong=origin in {"Email Inquiry","Website Inquiry","Prospect Discovery"}
        key="lanjing_quotes" if strong else "legacy_quotes"
        item=records[code]
        item[key]+=1
        item["latest_quote"]=max(item["latest_quote"],r["created_at"] or "")
        item["evidence"].append({"record_type":"quote","id":r["id"],
            "origin":"lanjing" if strong else "legacy","date":str(r["created_at"] or "")[:10]})
    ranked=[]
    for code,item in records.items():
        tier="lanjing_direct_quote" if item["lanjing_quotes"] else "legacy_reference_only"
        ranked.append({"product_code":code,"tier":tier,**item,
            "research_weight":6 if item["lanjing_quotes"] else 1,
            "sufficient_for_purchase_proof":False})
    ranked.sort(key=lambda x:(
        -int(x["lanjing_quotes"]>0),-x["lanjing_quotes"],
        -x["legacy_quotes"],-int(x["latest_quote"].replace("-","").replace(" ","").replace(":","") or "0"),
        x["product_code"]
    ))
    return {"version":VERSION,"quote_window_days":RECENT_DAYS,"signals":ranked,
        "lanjing_focus_codes":[x["product_code"] for x in ranked if x["lanjing_quotes"]>0],
        "historical_reference_codes":[x["product_code"] for x in ranked if not x["lanjing_quotes"]],
        "confidence":"low_sample" if sum(x["lanjing_quotes"] for x in ranked)<5 else "developing",
        "safety":{"no_customer_purchase_inference":True,
                  "legacy_sources_not_treated_as_lanjing_proof":True,
                  "cannot_approve_schedule_or_send":True}}


def choose_search_scope(conn, original_codes, active_codes, selected_country,
                        completed_runs, *, now=None):
    """Bounded 3/4 focus, 1/4 exploration; never changes enabled countries."""
    profile=demand_signals(conn,now=now,active_codes=active_codes)
    focus=profile["lanjing_focus_codes"]
    out={"version":VERSION,"applied":False,"mode":"original_selection",
         "original_product_codes":list(original_codes),"focus_codes":focus,
         "focus_slots_per_four":FOCUS_SLOTS,"evidence_sample":sum(
             x["lanjing_quotes"] for x in profile["signals"]),
         "legacy_is_advisory_only":True,
         "no_quality_gate_change":True}
    if not focus:
        out["reason"]="no_recent_lanjing_direct_quote"
        return list(original_codes),out
    recent=[r for r in reversed(completed_runs) if str(r.get("created_by") or "")=="daily_acquisition"][:FOCUS_WINDOW-1]
    # SELECT may carry only some columns; this function is called with complete
    # scope records from a guarded read, not source-import data.
    recent_focus=sum(1 for r in recent if any(
        code in focus for code in _list(r.get("product_scope"))
    ))
    if len(recent)>=FOCUS_WINDOW-1 and recent_focus>=FOCUS_SLOTS:
        # Do not accidentally spend the exploration slot on a focus product
        # merely because the original controller also selected one.
        others=sorted(set(active_codes)-set(focus))
        selected=(
            list(original_codes)
            if original_codes and not any(code in focus for code in original_codes)
            else ([min(others,key=lambda code:(
                max((str(r.get("started_at") or "") for r in completed_runs
                     if code in _list(r.get("product_scope"))),default=""),
                code))] if others else list(original_codes))
        )
        out.update({"mode":"explore","reason":"focus_budget_satisfied",
                    "applied":selected!=list(original_codes),
                    "selected_product_codes":selected,
                    "country_priority_unchanged":True})
        return selected,out
    def latest(code):
        return max((str(r.get("started_at") or "") for r in completed_runs
                if str(selected_country) in _list(r.get("country_scope"))
                and code in _list(r.get("product_scope"))),default="")
    codes=sorted(focus,key=lambda code:(latest(code),code))
    selected=[codes[0]]
    out.update({"mode":"direct_quote_focus","applied":selected!=list(original_codes),
                "selected_product_codes":selected,
                "reason":"recent_real_lanjing_quote_priority",
                "recent_focus_runs":recent_focus,
                "country_priority_unchanged":True})
    return selected,out


def _list(value):
    import json
    if isinstance(value,list):return [str(x) for x in value]
    try:r=json.loads(value or "[]")
    except (TypeError,ValueError):return []
    return [str(x) for x in r] if isinstance(r,list) else []


def report(conn, *, now=None):
    """Read-only triage suggestions; scores never become hard qualification."""
    from urllib.parse import urlparse
    from prospect_category_promotion_service import eligible_contact
    demand=demand_signals(conn,now=now)
    strong=set(demand["lanjing_focus_codes"])
    legacy=set(demand["historical_reference_codes"])
    out=[]
    for row in conn.execute(
        """SELECT p.id,p.company_name,p.domain,p.website,p.country,p.buyer_fit,
                  p.country_validation_status,p.discovery_status,p.total_score,
                  p.contact_research_attempts,p.crm_customer_id,
                  qs.grade,qs.total_score AS quality_score
           FROM prospect_candidates p
           LEFT JOIN prospect_quality_scores qs ON qs.candidate_id=p.id
           WHERE p.discovery_status NOT IN ('rejected','promoted_to_crm')
             AND p.crm_customer_id IS NULL
           ORDER BY p.id DESC LIMIT 300"""
    ):
        p=dict(row)
        host=(urlparse(p["website"] or "https://"+str(p["domain"] or "")).hostname or "").lower().removeprefix("www.")
        verified_contact=any(eligible_contact(dict(c), p["domain"] or p["website"] or "")
             for c in conn.execute(
                 "SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'",
                 (p["id"],),
             ))
        matched=set()
        for m in conn.execute(
            """SELECT product_code,match_type,match_score FROM prospect_product_matches
               WHERE candidate_id=? AND (match_type='strong' OR
                    (match_type='medium' AND match_score>=25))""",
            (p["id"],),
        ):
            from urllib.parse import urlparse
            official=any(
                (urlparse(str(e["source_url"] or "")).hostname or "").lower().removeprefix("www.")==host
                and EXACT.evidence_mentions_grade(e["raw_text"],m["product_code"])
                for e in conn.execute(
                    "SELECT source_url,raw_text FROM prospect_evidence WHERE candidate_id=? "
                    "AND product_code=? AND evidence_type='website_product_match'",
                    (p["id"],m["product_code"]),
                )
            )
            if official:matched.add(m["product_code"])
        buyer=p["buyer_fit"] in {"target_buyer","distributor_buyer"}
        country=p["country_validation_status"] in {"confirmed","likely"}
        active=p["discovery_status"] in {"discovered","qualified"}
        relevant=sorted(matched&strong)
        reference=sorted(matched&legacy)
        score=(20 if buyer else 0)+(15 if country else 0)+(
            25 if matched else 0)+(20 if verified_contact else 0)+(
            15 if relevant else 0)+(5 if p["grade"] in {"A","B"} else 0)
        blocked=not active or not buyer or not country or not matched or not verified_contact
        reasons=[]
        if not active:reasons.append("existing_hold_must_respect_AQ03_recovery")
        if not buyer:reasons.append("buyer_fit_missing")
        if not country:reasons.append("country_unconfirmed")
        if not matched:reasons.append("specific_official_grade_evidence_missing")
        if not verified_contact:reasons.append("eligible_official_contact_missing")
        if relevant:reasons.append("matches_recent_lanjing_quoted_product")
        if reference:reasons.append("legacy_product_reference_only")
        out.append({
            "candidate_id":p["id"],"company_name":p["company_name"],
            "country":p["country"],"discovery_status":p["discovery_status"],
            "research_priority_score":score,"research_priority_only":True,
            "actionable_now":not blocked,
            "ready_for_auto_research":bool(
                active and buyer and p["website"] and
                p["country_validation_status"]!="mismatch" and
                int(p["contact_research_attempts"] or 0)<2
            ),
            "official_grade_codes":sorted(matched),
            "lanjing_quote_match_codes":relevant,
            "legacy_reference_codes":reference,
            "eligible_official_contact":verified_contact,
            "reasons":reasons,
        })
    out.sort(key=lambda x:(
        -int(x["ready_for_auto_research"]),-int(x["actionable_now"]),
        -x["research_priority_score"],x["company_name"],x["candidate_id"]
    ))
    return {
        **demand,"candidate_count":len(out),
        "research_eligible_count":sum(int(x["ready_for_auto_research"]) for x in out),
        "ready_for_guard_review_count":sum(int(x["actionable_now"]) for x in out),
        "top_candidates":out[:15],
        "confidence_note":"Few unique Lanjing RFQs: prioritize tests, not inferred purchases",
        "learning_policy":{"focus_slots":FOCUS_SLOTS,"window":FOCUS_WINDOW,
           "alternate_exploration_slots":FOCUS_WINDOW-FOCUS_SLOTS,
           "country_manual_priority_authoritative":True,
           "prospect_qualification_unchanged":True,
           "no_automatic_promotion_or_sending":True},
    }
