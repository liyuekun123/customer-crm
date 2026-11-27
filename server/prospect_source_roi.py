"""Deterministic source ROI for Prospect Discovery cohorts.

Primary attribution is single-touch and mutually exclusive. Assisted attribution
credits every acquisition/enrichment source that touched the same candidate.
Market-reference rows are intentionally excluded because they are country-level
context, not company acquisition sources.
"""
from __future__ import annotations
import json
from collections import defaultdict

DECISION_THRESHOLDS={"discovered":100,"qualified":30,"promoted":15,"real_replies":1}
EARLY_SOURCE_COMPARISON_DISCOVERED = 10
SOURCE_MATURE_THRESHOLDS = dict(DECISION_THRESHOLDS)
V2_REVIEWED_QUALIFIED_THRESHOLD=45
VALID_REPLY_EXCLUDED_INTENTS={"自动回复","休假中","无关推销"}
WON_STATUSES={"成交","已成交","won","closed won"}


def _safe_json(raw, default):
    try:
        value=json.loads(raw or "")
        return value if isinstance(value,type(default)) else default
    except (TypeError,json.JSONDecodeError): return default


def _source_from_evidence(row: dict) -> tuple[str,str,str] | None:
    et=str(row.get("evidence_type") or "")
    raw=_safe_json(row.get("raw_text"),{})
    if et=="exhibition_directory":
        key=str(raw.get("source_id") or raw.get("provider_id") or "exhibition_directory")
        return key,str(raw.get("source_name") or "Exhibition Directory"),"acquisition"
    if et=="association_directory":
        key=str(raw.get("source_id") or raw.get("provider_id") or "association_directory")
        return key,str(raw.get("source_name") or "Association Directory"),"acquisition"
    if et in {"public_directory","trade_directory","trade_council_directory"}:
        key=str(raw.get("source_id") or raw.get("provider_id") or et)
        return key,str(raw.get("source_name") or "Public / Trade Directory"),"acquisition"
    if et=="web_search_result":
        if raw.get("lookalike_profile_id"):return "lookalike_pilot","Lookalike Pilot","acquisition"
        key=str(raw.get("provider_id") or raw.get("provider") or "web_search")
        return key,"Web Search","acquisition"
    if et=="importyeti_trade": return "importyeti_trade","ImportYeti Trade Evidence","enrichment"
    if et=="manual_trade_public": return "manual_trade_public","Public Trade Evidence","enrichment"
    if et in {"manual_public_source","linkedin_profile"}: return et,"Manual Evidence","enrichment"
    return None


def candidate_sources(conn,candidate_id:str) -> dict:
    rows=[dict(r) for r in conn.execute("SELECT * FROM prospect_evidence WHERE candidate_id=? ORDER BY created_at,id",(candidate_id,))]
    touches=[]
    for row in rows:
        if row.get("evidence_type") in {"importyeti_trade","manual_trade_public"}:
            import prospect_multisource_v3 as MS
            candidate=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(candidate_id,)).fetchone()
            if not candidate or not MS.validated_trade(conn,dict(candidate),row)["purchase_evidence_eligible"]:continue
        src=_source_from_evidence(row)
        if src and row.get("provenance") in {"prospect-multisource-v3","discovery_run_enrichment"}:src=(src[0],src[1],"assisted")
        if src and src[0] not in [x["source_key"] for x in touches]:
            touches.append({"source_key":src[0],"source_label":src[1],"source_role":src[2]})
    acquisitions=[x for x in touches if x["source_role"]=="acquisition"]
    primary=acquisitions[0] if acquisitions else ({"source_key":"unknown","source_label":"Unknown/Legacy","source_role":"acquisition"})
    return {"primary":primary,"assisted":touches or [primary]}


def _candidate_outcomes(conn,c:dict)->dict:
    cid=c.get("crm_customer_id")
    if not cid:
        return {"contacted":False,"replied":False,"quoted":False,"won":False}
    contacted=bool(conn.execute("SELECT 1 FROM email_outbox WHERE customer_id=? AND status IN ('sent','sent_archive_failed') LIMIT 1",(cid,)).fetchone())
    contacted=contacted or bool(conn.execute("SELECT 1 FROM whatsapp_outbox WHERE customer_id=? AND status='sent' LIMIT 1",(cid,)).fetchone())
    if not contacted:
        contacted=bool(conn.execute("""SELECT 1 FROM events WHERE customer_id=? AND direction='out'
          AND COALESCE(event_type,'') NOT IN ('准备','状态变更','退信','自动回复') LIMIT 1""",(cid,)).fetchone())
    replied=bool(conn.execute("SELECT 1 FROM email_inbound WHERE customer_id=? AND kind='reply' AND match_status='applied' LIMIT 1",(cid,)).fetchone())
    if not replied:
        rows=conn.execute("""SELECT intent,event_type FROM events WHERE customer_id=? AND direction='in'
          AND event_type IN ('客户回复','询价')""",(cid,)).fetchall()
        replied=any(str(r["intent"] or "") not in VALID_REPLY_EXCLUDED_INTENTS for r in rows)
    quoted=bool(conn.execute("SELECT 1 FROM quotes WHERE customer_id=? LIMIT 1",(cid,)).fetchone())
    customer=conn.execute("SELECT status FROM customers WHERE id=?",(cid,)).fetchone()
    won=bool(customer and str(customer["status"] or "").strip().lower() in WON_STATUSES)
    return {"contacted":contacted,"replied":replied,"quoted":quoted,"won":won}


def _blank(key,label,role="acquisition"):
    return {"source_key":key,"source_label":label,"source_role":role,
      "discovered":0,"qualified":0,"promoted":0,"contacted":0,"replied":0,"quoted":0,"won":0}


def _candidate_qualified_threshold(conn, c: dict) -> int:
    """Use the threshold snapshotted by the candidate's own Discovery Run.

    Legacy candidates without a run keep the historical default of 60.  This
    keeps Source ROI aligned with the same immutable Run settings used when the
    candidate was originally scored.
    """
    run_id = str(c.get("discovery_run_id") or "").strip()
    if not run_id:
        return 60
    row = conn.execute(
        "SELECT settings_snapshot_json FROM discovery_runs WHERE id=?", (run_id,)
    ).fetchone()
    if not row:
        return 60
    try:
        snap = json.loads(row["settings_snapshot_json"] or "{}")
        value = int(((snap.get("core") or {}).get("qualified_threshold")) or 60)
    except (TypeError, ValueError, json.JSONDecodeError):
        value = 60
    return max(40, min(value, 90))


def _is_qualified_candidate(conn, c: dict) -> bool:
    """Count only Run-qualified candidates that remain valid buyer prospects.

    Rejected/on-hold records, supplier peers and confirmed country mismatches are
    preserved for audit/source analysis but must not satisfy the decision gate.
    """
    if int(c.get("total_score") or 0) < _candidate_qualified_threshold(conn, c):
        return False
    if str(c.get("discovery_status") or "") in {"rejected", "on_hold"}:
        return False
    if str(c.get("buyer_fit") or "") == "supplier_peer":
        return False
    if str(c.get("country_validation_status") or "") == "mismatch":
        return False
    return True


def _is_v2_reviewed_qualified(conn, c: dict) -> bool:
    """Informational V2 validation metric; never replaces Discovery qualification."""
    if str(c.get("discovery_status") or "") in {"rejected", "on_hold"}:
        return False
    if str(c.get("buyer_fit") or "") not in {"target_buyer", "distributor_buyer", "mixed_peer_buyer"}:
        return False
    if str(c.get("country_validation_status") or "") == "mismatch":
        return False
    row = conn.execute(
        "SELECT total_score,product_score FROM prospect_scores WHERE candidate_id=?",
        (c.get("id"),),
    ).fetchone()
    return bool(
        row
        and int(row["total_score"] or 0) >= V2_REVIEWED_QUALIFIED_THRESHOLD
        and int(row["product_score"] or 0) > 0
    )


def _add(row,c,outcome,qualified):
    row["discovered"]+=1
    promoted=bool(c.get("crm_customer_id") or c.get("discovery_status")=="promoted_to_crm")
    if qualified: row["qualified"]+=1
    if promoted: row["promoted"]+=1
    if promoted:
        for k in ("contacted","replied","quoted","won"):
            if outcome[k]: row[k]+=1


def _rates(row):
    def rate(n,d): return round(n/d,4) if d else None
    row["rates"]={
      "qualification_rate":rate(row["qualified"],row["discovered"]),
      "promotion_rate":rate(row["promoted"],row["discovered"]),
      "contact_rate":rate(row["contacted"],row["promoted"]),
      "reply_rate":rate(row["replied"],row["contacted"]),
      "quote_rate":rate(row["quoted"],row["contacted"]),
      "win_rate":rate(row["won"],row["quoted"]),
    }
    row["denominators"]={"qualification":"discovered","promotion":"discovered","contact":"promoted","reply":"contacted","quote":"contacted","win":"quoted"}
    return row


def _source_maturity(row: dict) -> dict:
    early_actual=int(row.get("discovered") or 0)
    early_met=early_actual >= EARLY_SOURCE_COMPARISON_DISCOVERED
    mature_threshold={}
    for key, required in SOURCE_MATURE_THRESHOLDS.items():
        metric="replied" if key=="real_replies" else key
        actual=int(row.get(metric) or 0)
        mature_threshold[key]={"required":required,"actual":actual,"met":actual>=required}
    mature=all(x["met"] for x in mature_threshold.values())
    if mature:
        stage="mature_roi"
    elif early_met:
        stage="early_comparison"
    else:
        stage="insufficient_data"
    missing=[
        f"{key} {value['actual']}/{value['required']}"
        for key,value in mature_threshold.items() if not value["met"]
    ]
    return {
        "stage":stage,
        "early_comparison":{
            "required_discovered":EARLY_SOURCE_COMPARISON_DISCOVERED,
            "actual_discovered":early_actual,
            "met":early_met,
        },
        "mature_threshold":mature_threshold,
        "mature":mature,
        "missing_for_mature":missing,
        "statistics_only":True,
        "allocation_allowed":False,
        "winner_selection_allowed":False,
    }


def calculate(conn,*,country="",product_code="",source="",provider="",date_from="",date_to="") -> dict:
    where=["1=1"]; args=[]
    if country: where.append("(c.country=? OR c.target_country=?)"); args.extend([country,country])
    if date_from: where.append("COALESCE(c.created_at,'')>=?"); args.append(date_from)
    if date_to: where.append("COALESCE(c.created_at,'')<=?"); args.append(date_to+" 23:59:59" if len(date_to)==10 else date_to)
    if product_code:
        where.append("EXISTS(SELECT 1 FROM prospect_product_matches pm WHERE pm.candidate_id=c.id AND pm.product_code=?)"); args.append(product_code)
    candidates=[dict(r) for r in conn.execute("SELECT c.* FROM prospect_candidates c WHERE "+" AND ".join(where),args)]
    primary_rows={}; assisted_rows={}; unique={"discovered":0,"qualified":0,"promoted":0,"contacted":0,"replied":0,"quoted":0,"won":0}
    v2_reviewed_qualified=0
    for c in candidates:
        attrs=candidate_sources(conn,c["id"]); keys=[x["source_key"] for x in attrs["assisted"]]
        if source and source not in keys and attrs["primary"]["source_label"]!=source: continue
        if provider and provider not in keys: continue
        outcome=_candidate_outcomes(conn,c)
        qualified=_is_qualified_candidate(conn,c)
        if _is_v2_reviewed_qualified(conn,c): v2_reviewed_qualified+=1
        _add(unique,c,outcome,qualified)
        p=attrs["primary"]; pr=primary_rows.setdefault(p["source_key"],_blank(p["source_key"],p["source_label"],p["source_role"])); _add(pr,c,outcome,qualified)
        for a in attrs["assisted"]:
            ar=assisted_rows.setdefault(a["source_key"],_blank(a["source_key"],a["source_label"],a["source_role"])); _add(ar,c,outcome,qualified)
    for r in primary_rows.values():
        _rates(r)
        r["maturity"]=_source_maturity(r)
    for r in assisted_rows.values():
        _rates(r)
        r["maturity"]=_source_maturity(r)
    _rates(unique)
    sufficient=unique["discovered"]>=100 and unique["qualified"]>=30 and unique["promoted"]>=15 and unique["replied"]>=1
    threshold={k:{"required":v,"actual": unique["replied"] if k=="real_replies" else unique[k],"met":(unique["replied"] if k=="real_replies" else unique[k])>=v} for k,v in DECISION_THRESHOLDS.items()}
    v2_validation_threshold={
      "discovered":{"required":100,"actual":unique["discovered"],"met":unique["discovered"]>=100},
      "reviewed_qualified":{"required":30,"actual":v2_reviewed_qualified,"met":v2_reviewed_qualified>=30},
      "promoted":{"required":15,"actual":unique["promoted"],"met":unique["promoted"]>=15},
      "real_replies":{"required":1,"actual":unique["replied"],"met":unique["replied"]>=1},
    }
    v2_operational_ready=all(x["met"] for x in v2_validation_threshold.values())
    primary_values=list(primary_rows.values())
    comparable_sources=sum(1 for r in primary_values if (r.get("maturity") or {}).get("early_comparison",{}).get("met"))
    mature_sources=sum(1 for r in primary_values if (r.get("maturity") or {}).get("mature"))
    return {
      "status":"sufficient_data" if sufficient else "insufficient_data",
      "decision_ready":sufficient,"threshold":threshold,"totals":unique,
      "roi_maturity":{
        "mode":"statistics_only",
        "early_comparison_min_discovered":EARLY_SOURCE_COMPARISON_DISCOVERED,
        "mature_source_thresholds":SOURCE_MATURE_THRESHOLDS,
        "primary_source_count":len(primary_values),
        "comparable_source_count":comparable_sources,
        "mature_source_count":mature_sources,
        "allocation_enabled":False,
        "winner_selection_enabled":False,
        "auto_source_enable_disable":False,
      },
      "safety":{
        "read_only":True,
        "statistics_only":True,
        "source_allocation_enabled":False,
        "winner_selection_enabled":False,
        "auto_source_enable_disable":False,
        "outbound_side_effects":False,
      },
      "v2_validation":{
        "operational_ready":v2_operational_ready,
        "informational_only":True,
        "reviewed_score_threshold":V2_REVIEWED_QUALIFIED_THRESHOLD,
        "threshold":v2_validation_threshold,
      },
      "primary_attribution":sorted(primary_rows.values(),key=lambda x:(-x["discovered"],x["source_key"])),
      "assisted_attribution":sorted(assisted_rows.values(),key=lambda x:(-x["discovered"],x["source_key"])),
      "definitions":{
        "cohort":"candidate created_at within filters; downstream outcomes observed to date",
        "primary":"first company-acquisition evidence among Exhibition/Association/Web Search; one candidate counted once",
        "assisted":"all company acquisition plus ImportYeti/public/manual evidence touches; a candidate may count for multiple sources; assisted.discovered means touched candidates, not first discovery",
        "qualified":"MVP candidate total_score meets its Discovery Run snapshotted qualified_threshold (legacy default 60) and remains a valid buyer prospect; rejected/on_hold, supplier_peer and confirmed country mismatch candidates are excluded. Legacy/manual-override promoted candidates can exist below this threshold, so promotion_rate uses discovered as denominator",
        "v2_reviewed_qualified":"Informational V2 validation only: current prospect_scores total_score >=45 (grade C+) with product_score>0, explicit buyer-fit target/distributor/mixed, and no rejected/on_hold/country-mismatch state. It does not replace Discovery qualified or Source ROI decision_ready.",
        "contacted":"real sent Email/WhatsApp or non-preparation outbound CRM event; drafts/pending do not count",
        "replied":"matched real email reply or inbound 客户回复/询价; auto/vacation/promotional system-like intents excluded",
        "quoted":"at least one structured CRM quote",
        "won":"only explicit customer status 成交/已成交/won/closed won; no inference from quote/reply",
        "market_reference":"Trade Map/Comtrade market references are excluded from company Source ROI",
        "source_maturity":"Per-source maturity is statistics-only: <10 discovered = insufficient_data; >=10 discovered = early_comparison; mature_roi additionally requires 100 discovered / 30 qualified / 15 promoted / 1 real reply. No source allocation, winner selection, enable/disable, or outbound action is derived from these stages.",
      }
    }
