"""Deterministic decision gate for evaluating paid trade-intelligence sources.

This module never purchases, enables, logs into, or queries Volza/Panjiva/
ImportGenius. It only decides whether the current CRM evidence justifies a
separate paid-source evaluation.
"""
from __future__ import annotations
from collections import Counter

import prospect_source_roi as ROI

PAID_SOURCE_CANDIDATES=("Volza","Panjiva","ImportGenius")
MIN_SOURCE_COMPARISON_DISCOVERED=10
MIN_TRADE_ASSISTED_SAMPLE=5
FREE_QUALIFICATION_FLOOR=0.20
FREE_PROMOTION_FLOOR=0.10
TRADE_QUALIFICATION_LIFT=0.10
TRADE_PROMOTION_LIFT=0.05


def _safe_rate(v):
    return None if v is None else float(v)


def _trade_assisted_rows(roi:dict)->list[dict]:
    return [r for r in roi.get("assisted_attribution") or [] if r.get("source_key") in {"importyeti_trade","manual_trade_public"}]


def _evidence_stats(conn)->dict:
    import prospect_multisource_v3 as MS
    from collections import defaultdict
    by_type=defaultdict(set)
    for raw in conn.execute("SELECT * FROM prospect_evidence WHERE evidence_type IN ('importyeti_trade','manual_trade_public')"):
        ev=dict(raw)
        c=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(ev["candidate_id"],)).fetchone()
        if c and MS.validated_trade(conn,dict(c),ev)["purchase_evidence_eligible"]:
            by_type[ev["evidence_type"]].add(ev["candidate_id"])
    trade_by_type={k:len(v) for k,v in by_type.items()}
    trade_total=len(set().union(*by_type.values())) if by_type else 0
    market_count=int(conn.execute("SELECT COUNT(*) FROM discovery_market_references").fetchone()[0])
    market_countries=int(conn.execute("SELECT COUNT(DISTINCT country) FROM discovery_market_references").fetchone()[0])
    market_products=int(conn.execute("SELECT COUNT(DISTINCT COALESCE(product_code,category)) FROM discovery_market_references").fetchone()[0])
    providers=[dict(r) for r in conn.execute("SELECT provider_id,provider_type,is_enabled,config_json FROM discovery_providers ORDER BY provider_id")]
    enabled_nonweb=[p["provider_id"] for p in providers if int(p.get("is_enabled") or 0) and p.get("provider_type") in {"exhibition_directory","association_directory"}]
    disabled_nonweb=[p["provider_id"] for p in providers if not int(p.get("is_enabled") or 0) and p.get("provider_type") in {"exhibition_directory","association_directory"}]
    return {"trade_evidence_candidates":trade_total,"trade_evidence_by_type":trade_by_type,
            "market_reference_count":market_count,"market_reference_countries":market_countries,"market_reference_products":market_products,
            "configured_providers":providers,"enabled_nonweb_free_providers":enabled_nonweb,"disabled_nonweb_free_providers":disabled_nonweb}


def decide_from_inputs(roi:dict,evidence:dict,*,provider_candidates=None,monthly_cost=None,currency=None,coverage_notes=None)->dict:
    candidates=[str(x).strip() for x in (provider_candidates or PAID_SOURCE_CANDIDATES) if str(x).strip()]
    rates=(roi.get("totals") or {}).get("rates") or {}
    q=_safe_rate(rates.get("qualification_rate")); p=_safe_rate(rates.get("promotion_rate")); reply=_safe_rate(rates.get("reply_rate")); quote=_safe_rate(rates.get("quote_rate"))
    primary=roi.get("primary_attribution") or []
    comparable=[r for r in primary if int(r.get("discovered") or 0)>=MIN_SOURCE_COMPARISON_DISCOVERED]
    trade_rows=_trade_assisted_rows(roi); trade_sample=sum(int(r.get("discovered") or 0) for r in trade_rows)
    trade_q=max([_safe_rate((r.get("rates") or {}).get("qualification_rate")) or 0 for r in trade_rows] or [0])
    trade_p=max([_safe_rate((r.get("rates") or {}).get("promotion_rate")) or 0 for r in trade_rows] or [0])
    criteria=[]
    def add(key,met,value,rule,meaning): criteria.append({"key":key,"met":bool(met),"value":value,"rule":rule,"meaning":meaning})
    add("source_roi_gate",bool(roi.get("decision_ready")),roi.get("status"),"Source ROI thresholds all met","No paid-source decision before enough real funnel data")
    add("free_qualification_floor",q is not None and q>=FREE_QUALIFICATION_FLOOR,q,f">={FREE_QUALIFICATION_FLOOR:.0%}","Free discovery produces a usable qualified-candidate rate")
    add("free_promotion_floor",p is not None and p>=FREE_PROMOTION_FLOOR,p,f">={FREE_PROMOTION_FLOOR:.0%}","Free discovery converts a usable share of discovered candidates into CRM")
    add("free_source_comparison",len(comparable)>=2,[{"source_key":r.get("source_key"),"discovered":r.get("discovered")} for r in comparable],f">=2 primary sources with >= {MIN_SOURCE_COMPARISON_DISCOVERED} discovered each","Avoid blaming Web Search before testing other free acquisition sources")
    trade_lift=(trade_sample>=MIN_TRADE_ASSISTED_SAMPLE and ((q is not None and trade_q>=q+TRADE_QUALIFICATION_LIFT) or (p is not None and trade_p>=p+TRADE_PROMOTION_LIFT)))
    add("trade_enrichment_signal",trade_lift,{"sample":trade_sample,"qualification_rate":trade_q,"promotion_rate":trade_p},f">={MIN_TRADE_ASSISTED_SAMPLE} trade-assisted candidates and +{TRADE_QUALIFICATION_LIFT:.0%} qualification or +{TRADE_PROMOTION_LIFT:.0%} promotion lift","Evidence that trade data may improve prospect quality")
    free_adequate=(q is not None and p is not None and q>=FREE_QUALIFICATION_FLOOR and p>=FREE_PROMOTION_FLOOR)
    if not roi.get("decision_ready"):
        status="defer_insufficient_data"
        reasons=["Source ROI minimum sample gate is not met; paid trade-intelligence evaluation would be premature."]
    elif free_adequate:
        status="keep_free_sources"
        reasons=["Free-source qualification and promotion rates meet the current transparent floors; there is no objective need to add a paid trade source yet."]
    elif trade_lift or len(comparable)>=2:
        status="evaluate_paid_trade_data"
        reasons=["Source ROI gate is met, free-source quality is below the current floors, and there is enough comparison/trade-enrichment evidence to justify a separate paid-source pilot evaluation."]
    else:
        status="keep_free_sources"
        reasons=["Source ROI gate is met but free-source comparison is not mature enough to attribute the gap to missing trade data; exercise free Exhibition/Association sources or collect trade-assisted samples first."]
    missing=[]
    threshold=roi.get("threshold") or {}
    for k in ("discovered","qualified","promoted","real_replies"):
        x=threshold.get(k) or {}
        if not x.get("met"): missing.append(f"{k}: {x.get('actual',0)}/{x.get('required',0)}")
    if roi.get("decision_ready") and not free_adequate and len(comparable)<2: missing.append(f"compare >=2 free acquisition sources with >= {MIN_SOURCE_COMPARISON_DISCOVERED} discovered each")
    if roi.get("decision_ready") and not free_adequate and trade_sample<MIN_TRADE_ASSISTED_SAMPLE: missing.append(f"collect >= {MIN_TRADE_ASSISTED_SAMPLE} trade-assisted candidates before judging trade-data lift")
    return {
      "status":status,"decision_ready":status!="defer_insufficient_data","action":"evaluate_only" if status=="evaluate_paid_trade_data" else "no_paid_provider_action",
      "reasons":reasons,"criteria":criteria,"threshold":threshold,"current_rates":{"qualification_rate":q,"promotion_rate":p,"reply_rate":reply,"quote_rate":quote},
      "free_source_coverage":{"primary_sources":len(primary),"comparable_primary_sources":len(comparable),"rows":primary},
      "trade_evidence":{"distinct_candidate_touches":evidence.get("trade_evidence_candidates",trade_sample),"assisted_sample":trade_sample,"assisted_rows":trade_rows,"lift_signal":trade_lift},
      "market_reference":{"count":evidence.get("market_reference_count",0),"countries":evidence.get("market_reference_countries",0),"products_or_categories":evidence.get("market_reference_products",0),"role":"market selection only; not company acquisition ROI"},
      "provider_gap":{"enabled_nonweb_free_providers":evidence.get("enabled_nonweb_free_providers",[]),"disabled_nonweb_free_providers":evidence.get("disabled_nonweb_free_providers",[]),"comparable_primary_sources":len(comparable),"meaning":"Paid-source evaluation should not substitute for untested free Exhibition/Association coverage."},
      "provider_candidates":{"names":candidates,"monthly_cost":monthly_cost,"currency":currency,"coverage_notes":coverage_notes,"credentials_stored":False,"enabled":False},
      "next_data_needed":missing,
      "safety":{"auto_purchase":False,"auto_enable":False,"auto_run":False,"customer_mutation":False},
      "rules":{"free_qualification_floor":FREE_QUALIFICATION_FLOOR,"free_promotion_floor":FREE_PROMOTION_FLOOR,"min_source_comparison_discovered":MIN_SOURCE_COMPARISON_DISCOVERED,"min_trade_assisted_sample":MIN_TRADE_ASSISTED_SAMPLE,"trade_qualification_lift":TRADE_QUALIFICATION_LIFT,"trade_promotion_lift":TRADE_PROMOTION_LIFT},
    }


def calculate(conn,*,country="",product_code="",date_from="",date_to="",provider_candidates=None,monthly_cost=None,currency=None,coverage_notes=None)->dict:
    roi=ROI.calculate(conn,country=country,product_code=product_code,date_from=date_from,date_to=date_to)
    evidence=_evidence_stats(conn)
    out=decide_from_inputs(roi,evidence,provider_candidates=provider_candidates,monthly_cost=monthly_cost,currency=currency,coverage_notes=coverage_notes)
    out["source_roi"]={"status":roi.get("status"),"totals":roi.get("totals"),"definitions":roi.get("definitions")}
    out["evidence_inputs"]=evidence
    return out
