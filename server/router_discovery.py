"""Prospect Discovery MVP API.

Discovery itself never sends Email/WhatsApp. Promotion is a separate explicit
POST action and is the only bridge into formal CRM customers.
"""
from __future__ import annotations

import json
import re
import datetime

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from db import get_conn, now_str
import prospect_discovery_run_service as RUN
import prospect_discovery_worker as DWORK
import prospect_promotion_service as PPS
import multi_sales_identity as MULTI_SALES
import prospect_discovery_service as PDS
import prospect_contact_service as PCS
import prospect_website_research as PWR
import prospect_score_service as PSS
import prospect_official_match_refresh as MATCH_REFRESH
import prospect_trade_evidence as PTE
import prospect_market_reference as PMR
import prospect_source_roi as PSR
import outcome_learning_service as OLS
import outcome_strategy_advisory as OSA
import outcome_stability_service as OST
import prospect_discovery_settings as PSET
import prospect_source_registry as PSRC
import prospect_source_pilot as PSPILOT
import prospect_source_quality as PSQ
import prospect_trade_data_decision as PTD
import prospect_purchase_application_evidence as HPE
import prospect_category_fit_service as PCFS
import prospect_category_promotion_service as CPS
import aq03_evidence_recovery_policy as AQ03
import aq03_conversion_funnel as AQ03C
import aq04_buyer_product_strategy as AQ04
import aq04b_feedback_calibration as AQ04B
import aq04c_commercial_pilot as AQ04C
import aq04d_outbox_handoff as AQ04D
import prospect_source_allocation as PSA
import prospect_trade_enrichment as PTEA
import prospect_trade_first_acquisition as PTFA
import prospect_growth_readiness as PGR
import prospect_whatsapp_lookup as PWL
import whatsapp_scheduler_client as WSC


router = APIRouter(prefix="/api", tags=["discovery"])

_RELEVANT_CONTACT_ROLES = {"procurement","supply_chain","rd","technical","product","management"}


def _loads(raw):
    try:
        return json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []


def _run(row, conn=None) -> dict:
    d = dict(row)
    d["product_scope"] = _loads(d.get("product_scope"))
    d["country_scope"] = _loads(d.get("country_scope"))
    d["queries"] = _loads(d.pop("queries_json", "[]"))
    raw_stats = d.pop("intent_stats_json", "{}")
    try:
        d["intent_stats"] = json.loads(raw_stats or "{}")
    except (TypeError, json.JSONDecodeError):
        d["intent_stats"] = {}
    raw_funnel = d.pop("funnel_stats_json", "{}")
    try:
        d["funnel_stats"] = json.loads(raw_funnel or "{}")
    except (TypeError, json.JSONDecodeError):
        d["funnel_stats"] = {}
    raw_progress = d.pop("progress_json", "{}")
    try:
        d["progress"] = json.loads(raw_progress or "{}")
    except (TypeError, json.JSONDecodeError):
        d["progress"] = {}
    raw_settings=d.pop("settings_snapshot_json", "{}")
    try:
        d["settings_snapshot"]=json.loads(raw_settings or "{}")
    except (TypeError,json.JSONDecodeError):
        d["settings_snapshot"]={}
    funnel = d.get("funnel_stats") or {}
    rejection_keys = (
        "excluded_host", "duplicate_domain_in_run", "noncommercial_result",
        "existing_prospect_or_crm", "website_fetch_failed", "directory_or_portal",
        "nonbuyer_service", "country_mismatch", "supplier_peer",
        "no_worthy_product_match", "research_budget_skipped", "final_duplicate",
        "existing_prospect_proactive_rejected",
    )
    rejection_breakdown = {k: int(funnel.get(k) or 0) for k in rejection_keys if int(funnel.get(k) or 0) > 0}
    summary = {
        "new_candidates": int(d.get("new_candidates") or 0),
        "qualified_created": int(d.get("qualified_candidates") or 0),
        "existing_prospect_enriched": int(funnel.get("existing_prospect_enriched") or 0),
        "existing_prospect_already_matched": int(funnel.get("existing_prospect_already_matched") or 0),
        "existing_prospect_proactive_scanned": int(funnel.get("existing_prospect_proactive_scanned") or 0),
        "existing_prospect_proactive_rejected": int(funnel.get("existing_prospect_proactive_rejected") or 0),
        "filtered_count": sum(rejection_breakdown.values()),
        "rejection_breakdown": rejection_breakdown,
    }
    if conn is not None:
        rows = conn.execute(
            """SELECT discovery_status,COUNT(*) n FROM prospect_candidates
               WHERE discovery_run_id=? GROUP BY discovery_status""", (d["id"],)
        ).fetchall()
        summary["candidate_status_counts"] = {r["discovery_status"]: r["n"] for r in rows}
    d["summary"] = summary
    return d


def _candidate_fields(d: dict) -> dict:
    raw = d.pop("country_validation_signals_json", "[]")
    try:
        d["country_validation_signals"] = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        d["country_validation_signals"] = []
    raw_buyer = d.pop("buyer_fit_signals_json", "[]")
    try:
        d["buyer_fit_signals"] = json.loads(raw_buyer or "[]")
    except (TypeError, json.JSONDecodeError):
        d["buyer_fit_signals"] = []
    d["review_due"] = False
    next_review = str(d.get("next_contact_review_at") or "").strip()
    if d.get("discovery_status") == "on_hold" and next_review:
        try:
            d["review_due"] = datetime.datetime.fromisoformat(next_review[:19]) <= datetime.datetime.fromisoformat(now_str()[:19])
        except ValueError:
            d["review_due"] = False
    return d


def _decode_source_context(row) -> dict:
    if not row:
        return {
            "source_key": "unknown",
            "source_name": "来源待确认",
            "source_type": "unknown",
            "source_url": None,
            "source_id": None,
            "source_context_text": None,
            "source_country_clue": None,
            "prefilter": None,
        }

    x = dict(row)
    try:
        payload = json.loads(x.get("raw_text") or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except (TypeError, json.JSONDecodeError):
        payload = {}

    source_type = str(x.get("evidence_type") or "unknown")
    source_id = str(payload.get("source_id") or "").strip() or None
    provider_id = str(payload.get("provider_id") or payload.get("provider") or "").strip() or None
    if source_id:
        source_key = source_id
    elif source_type == "web_search_result":
        source_key = provider_id or "web_search"
    else:
        source_key = source_type

    generic_names = {
        "web_search_result": "Web Search",
        "exhibition_directory": "Exhibition Directory",
        "association_directory": "Association Directory",
    }
    source_name = (
        str(payload.get("source_name") or "").strip()
        or (provider_id if source_type == "web_search_result" and provider_id else "")
        or generic_names.get(source_type, source_type)
    )
    prefilter = payload.get("source_prefilter")
    if not isinstance(prefilter, dict):
        prefilter = None

    return {
        "source_key": source_key,
        "source_id": source_id,
        "source_name": source_name,
        "source_type": source_type,
        "source_url": x.get("source_url"),
        "source_company_name": payload.get("source_company_name"),
        "source_country_clue": payload.get("source_country_clue"),
        "source_context_text": str(payload.get("source_context_text") or "").strip()[:1200] or None,
        "prefilter": prefilter,
    }


def _candidate_source_context(conn, candidate_id: str) -> dict:
    row = conn.execute(
        """SELECT evidence_type,source_url,source_title,raw_text,confidence,created_at
           FROM prospect_evidence
           WHERE candidate_id=?
             AND evidence_type IN ('exhibition_directory','association_directory','web_search_result')
           ORDER BY created_at,id LIMIT 1""",
        (candidate_id,),
    ).fetchone()
    return _decode_source_context(row)


def _decode_buyer_icp_signal(row) -> dict:
    if not row:
        return {"retained": False}
    x = dict(row)
    return {
        "retained": True,
        "reason": str(x.get("raw_text") or "").strip(),
        "confidence": float(x.get("confidence") or 0),
        "source_url": x.get("source_url"),
    }


def _prospect_buyer_icp_signal(conn, candidate_id: str) -> dict:
    row = conn.execute(
        """SELECT source_url,source_title,raw_text,confidence,created_at
           FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='candidate_signal'
             AND source_title='Audited Source Buyer ICP'
           ORDER BY created_at DESC,id DESC LIMIT 1""",
        (candidate_id,),
    ).fetchone()
    return _decode_buyer_icp_signal(row)


def _decode_category_opportunities(rows) -> list[dict]:
    by_category: dict[str, dict] = {}
    for row in rows:
        x = dict(row)
        try:
            metadata = json.loads(x.get("metadata_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        category = str(metadata.get("category") or x.get("source_title") or "").strip()
        if not category or category in by_category:
            continue
        by_category[category] = {
            "category": category,
            "reason": x.get("raw_text") or "",
            "opportunity_type": metadata.get("opportunity_type") or "category_only",
            "opportunity_score": int(metadata.get("opportunity_score") or 0),
            "source_product_code": metadata.get("source_product_code"),
            "provenance": x.get("provenance"),
            "observed_at": x.get("observed_at") or x.get("created_at"),
        }
    return list(by_category.values())


def _category_opportunities(conn, candidate_id: str) -> list[dict]:
    rows = conn.execute(
        """SELECT source_title,raw_text,metadata_json,provenance,observed_at,created_at
           FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type='category_opportunity'
           ORDER BY created_at DESC,id DESC""",
        (candidate_id,),
    ).fetchall()
    return _decode_category_opportunities(rows)


def _prospect(conn, candidate_id: str) -> dict:
    row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)).fetchone()
    if not row:
        raise HTTPException(404, "prospect not found")
    d = _candidate_fields(dict(row))
    d["matches"] = [dict(r) for r in conn.execute(
        """SELECT * FROM prospect_product_matches WHERE candidate_id=?
           ORDER BY match_score DESC,product_code""", (candidate_id,)
    )]
    d["category_opportunities"] = _category_opportunities(conn, candidate_id)
    d["evidence"] = []
    for row in conn.execute("SELECT * FROM prospect_evidence WHERE candidate_id=? ORDER BY created_at,id", (candidate_id,)):
        ev=dict(row)
        try: ev["metadata"]=json.loads(ev.pop("metadata_json") or "{}")
        except (TypeError,json.JSONDecodeError): ev["metadata"]={}
        d["evidence"].append(ev)
    return d


class RunIn(BaseModel):
    product_codes: list[str]
    country: str


class PromoteIn(BaseModel):
    confirm_mixed: bool = False
    override: bool = False
    override_reason: str | None = None


class CategoryPromoteIn(BaseModel):
    review_hash: str
    confirmation: str
    review_note: str


class AQ04BFeedbackIn(BaseModel):
    category: str
    signal: str
    source_kind: str = 'manual_review'
    source_ref: str | None = None
    note: str
    review_hash: str
    policy_hash: str


class AQ04CProposalIn(BaseModel):
    subject: str
    body_text: str
    revision: int
    review_hash: str
    policy_hash: str


class AQ04DHandoffIn(BaseModel):
    revision: int
    review_hash: str
    policy_hash: str
    confirmation: str


class ProspectDeferIn(BaseModel):
    days: int = 30
    reason: str | None = None


class ProspectContactIn(BaseModel):
    name: str | None = None
    job_title: str | None = None
    department: str | None = None
    email: str | None = None
    phone: str | None = None
    whatsapp: str | None = None
    linkedin: str | None = None
    source_type: str = "manual"
    source_url: str | None = None
    source_text: str | None = None

class ProspectContactPatch(ProspectContactIn):
    verification_status: str | None = None


class DiscoverySettingsIn(BaseModel):
    core: dict | None = None
    products: list[dict] | None = None
    countries: list[dict] | None = None
    providers: list[dict] | None = None


class MarketReferenceIn(BaseModel):
    country: str
    product_code: str | None = None
    category: str | None = None
    source_name: str | None = None
    source_url: str
    period: str | None = None
    metric: str | None = None
    value: str | None = None
    unit: str | None = None
    hs_code: str | None = None
    commodity_description: str | None = None
    reporter: str | None = None
    partner: str | None = None
    notes: str | None = None
    provenance: str = "manual:web"


class ManualEvidenceIn(BaseModel):
    evidence_type: str = "manual_public_source"
    source_url: str
    source_title: str | None = None
    raw_text: str | None = None
    product_code: str | None = None
    confidence: float = 0.70
    relation: str | None = None
    counterparty: str | None = None
    product_description: str | None = None
    shipment_date: str | None = None
    source_country: str | None = None
    notes: str | None = None
    observed_at: str | None = None
    access_basis: str | None = None
    access_authorized: bool = False
    record_ref: str | None = None
    buyer_name: str | None = None
    buyer_domain: str | None = None
    direction: str | None = None
    loading_port: str | None = None
    loading_country: str | None = None
    destination_country: str | None = None
    quantity: str | None = None
    quantity_unit: str | None = None
    hs_code: str | None = None


@router.post("/discovery/runs")
def start_run(payload: RunIn):
    if not payload.product_codes:
        raise HTTPException(400, "product_codes 不能为空")
    conn = get_conn()
    try:
        PSET.seed_defaults(conn)
        try:
            created = RUN.create_run(
                conn, product_codes=payload.product_codes, country=payload.country,
                created_by="manual_api",
            )
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc))
        row = conn.execute("SELECT * FROM discovery_runs WHERE id=?", (created["id"],)).fetchone()
        DWORK.wake()
        return {"ok": True, "run": _run(row, conn)}
    finally:
        conn.close()


@router.get("/discovery/runs")
def list_runs(limit: int = 30):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM discovery_runs ORDER BY started_at DESC,id DESC LIMIT ?",
            (max(1, min(limit, 100)),),
        ).fetchall()
        return {"items": [_run(r, conn) for r in rows]}
    finally:
        conn.close()


@router.get("/discovery/worker/status")
def discovery_worker_status():
    return DWORK.status()


@router.post("/discovery/runs/{run_id}/continue")
def continue_run(run_id: str):
    conn = get_conn()
    try:
        try:
            result = RUN.execute_run_batch(conn, run_id)
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc))
        row = conn.execute("SELECT * FROM discovery_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise HTTPException(404, "run not found")
        return {"ok": True, "run": _run(row, conn), "result": result}
    finally:
        conn.close()


@router.get("/discovery/runs/{run_id}")
def get_run(run_id: str):
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM discovery_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise HTTPException(404, "run not found")
        return _run(row, conn)
    finally:
        conn.close()


@router.get("/discovery/settings")
def get_discovery_settings():
    conn=get_conn()
    try:
        # GET must never seed/write. Database initialization and explicit
        # settings mutations own seed_defaults; reads must not contend with
        # the CRM worker or fail on SQLite query_only connections.
        return PSET.get_settings(conn, seed=False)
    finally: conn.close()


@router.put("/discovery/settings")
def put_discovery_settings(payload: DiscoverySettingsIn):
    conn=get_conn()
    try:
        try:
            return PSET.save_settings(conn,payload.model_dump(exclude_none=True),actor="web")
        except ValueError as exc:
            conn.rollback(); raise HTTPException(400,str(exc))
    finally: conn.close()


@router.get("/discovery/providers")
def list_discovery_providers():
    conn=get_conn()
    try:
        items=[]
        for row in conn.execute("SELECT * FROM discovery_providers ORDER BY provider_type,provider_id"):
            d=dict(row)
            try: d["config"]=json.loads(d.pop("config_json") or "{}")
            except (TypeError,json.JSONDecodeError): d["config"]={}
            items.append(d)
        return {"items":items}
    finally: conn.close()


@router.get("/discovery/source-registry")
def list_discovery_source_registry(
    source_type: str = "",
    country: str = "",
    crawl_health: str = "",
    enabled: int | None = None,
    limit: int = 200,
):
    if enabled not in (None, 0, 1):
        raise HTTPException(400, "enabled must be 0 or 1")
    conn=get_conn()
    try:
        return PSRC.read_model(
            conn,
            source_type=source_type.strip(),
            country=country.strip(),
            crawl_health=crawl_health.strip(),
            enabled=None if enabled is None else bool(enabled),
            limit=limit,
        )
    finally:
        conn.close()


@router.get("/discovery/source-pilot")
def get_discovery_source_pilot(run_id: str = ""):
    conn=get_conn()
    try:
        return PSPILOT.read_model(conn, run_id=run_id.strip())
    finally:
        conn.close()


@router.get("/discovery/conversion-funnel")
def get_discovery_conversion_funnel(business_date: str = ""):
    conn=get_conn()
    try:
        try:
            return AQ03C.calculate(conn,business_date or None)
        except ValueError as exc:
            raise HTTPException(400,str(exc))
    finally:
        conn.close()


@router.get("/discovery/source-quality")
def get_discovery_source_quality():
    import acquisition_supply_controller as SUPPLY
    conn=get_conn()
    try:
        conn.execute("PRAGMA query_only=ON")
        health=SUPPLY.source_health(conn,{"timezone":"Asia/Shanghai"})
        return PSQ.build_dashboard(conn,source_health_model=health)
    finally:
        conn.close()


@router.get("/discovery/source-allocation")
def get_discovery_source_allocation():
    conn=get_conn()
    try:
        return PSA.calculate(conn)
    finally:
        conn.close()


@router.get("/discovery/trade-enrichment")
def get_trade_enrichment_queue(limit: int = 50):
    conn=get_conn()
    try:
        return PTEA.queue(conn, limit=limit)
    finally:
        conn.close()


@router.post("/discovery/trade-enrichment/run")
def run_trade_enrichment(limit: int = 2):
    return PTEA.run_batch(limit=limit)


@router.get("/discovery/trade-first")
def get_trade_first_readiness(country: str = "", product_code: str = ""):
    conn=get_conn()
    try:
        return PTFA.calculate(conn, country=country, product_code=product_code)
    finally:
        conn.close()


class TradeRecordPreviewIn(BaseModel):
    records: list[dict]

@router.post("/discovery/trade-first/preview")
def preview_trade_records(payload: TradeRecordPreviewIn):
    """Authorized operator-supplied data only; no live source access or writes."""
    if len(payload.records)>1000:raise HTTPException(400,"每批最多1000条原始记录")
    import prospect_multisource_v3 as MS
    conn=get_conn()
    try:
        conn.execute("PRAGMA query_only=ON")
        return MS.plan_records(conn,payload.records)
    finally:conn.close()


class LookalikePilotIn(BaseModel):
    profile_id: str
    country: str
    confirm: bool = False

@router.get("/discovery/lookalike/preview")
def preview_lookalike(profile_id: str, country: str):
    import prospect_lookalike_v3 as LOOK
    conn=get_conn()
    try:
        conn.execute("PRAGMA query_only=ON")
        return LOOK.plan(conn,profile_id,country)
    finally:conn.close()

@router.post("/discovery/lookalike/start")
def start_lookalike(payload: LookalikePilotIn):
    import prospect_lookalike_v3 as LOOK
    if not payload.confirm:raise HTTPException(400,"必须明确确认有限相似客户试点")
    conn=get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result=RUN.create_run(conn,product_codes=[],country=payload.country,created_by=LOOK.ORIGIN,
                strategy_context={"lookalike_profile_id":payload.profile_id,"manual_confirmed":True})
        except (ValueError,KeyError) as exc:
            conn.rollback()
            raise HTTPException(409,str(exc))
        # Existing Discovery worker consumes the persisted run, no new worker.
        DWORK.wake()
        return {"ok":True,"run_id":result["id"],"candidate_limit":result["candidate_limit"],"isolated_pilot":True}
    finally:conn.close()

@router.get("/discovery/growth-readiness")
def get_growth_readiness():
    conn=get_conn()
    try:
        return PGR.calculate(conn)
    finally:
        conn.close()


@router.get("/discovery/market-references")
def list_market_references(country: str = "", product_code: str = "", category: str = "", limit: int = 100):
    conn=get_conn()
    try:
        where=["1=1"]; args=[]
        if country: where.append("country=?"); args.append(country)
        if product_code: where.append("product_code=?"); args.append(product_code)
        if category: where.append("category=?"); args.append(category)
        rows=conn.execute("SELECT * FROM discovery_market_references WHERE " + " AND ".join(where) + " ORDER BY period DESC,updated_at DESC,id DESC LIMIT ?", (*args,max(1,min(limit,200)))).fetchall()
        items=[dict(r) for r in rows]
        summary={"count":len(items)}
        if items:
            x=items[0]; summary.update({"latest_period":x.get("period"),"source_name":x.get("source_name"),"metric":x.get("metric"),"value":x.get("value"),"unit":x.get("unit"),"product_code":x.get("product_code"),"category":x.get("category")})
        return {"items":items,"summary":summary}
    finally: conn.close()


@router.post("/discovery/market-references")
def upsert_market_reference(payload: MarketReferenceIn):
    conn=get_conn()
    try:
        data=payload.model_dump()
        if data.get("product_code"):
            row=conn.execute("SELECT category FROM discovery_products WHERE product_code=?",(data["product_code"],)).fetchone()
            if not row: raise HTTPException(400,"product_code 不存在")
            if not data.get("category"): data["category"]=row["category"]
        try: norm,warnings=PMR.normalize(data)
        except ValueError as exc: raise HTTPException(400,str(exc))
        existing=conn.execute("SELECT id FROM discovery_market_references WHERE identity_key=?",(norm["identity_key"],)).fetchone()
        now=now_str()
        if existing:
            rid=existing["id"]; conn.execute("""UPDATE discovery_market_references SET country=?,product_code=?,category=?,source_kind=?,source_name=?,source_url=?,period=?,metric=?,value=?,unit=?,hs_code=?,commodity_description=?,reporter=?,partner=?,notes=?,provenance=?,updated_at=? WHERE id=?""",(norm["country"],norm["product_code"],norm["category"],norm["source_kind"],norm["source_name"],norm["source_url"],norm["period"],norm["metric"],norm["value"],norm["unit"],norm["hs_code"],norm["commodity_description"],norm["reporter"],norm["partner"],norm["notes"],norm["provenance"],now,rid)); created=False
        else:
            from db import IdGen
            rid=IdGen(conn,"discovery_market_references","MKT").next(); conn.execute("""INSERT INTO discovery_market_references(id,identity_key,country,product_code,category,source_kind,source_name,source_url,period,metric,value,unit,hs_code,commodity_description,reporter,partner,notes,provenance,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",(rid,norm["identity_key"],norm["country"],norm["product_code"],norm["category"],norm["source_kind"],norm["source_name"],norm["source_url"],norm["period"],norm["metric"],norm["value"],norm["unit"],norm["hs_code"],norm["commodity_description"],norm["reporter"],norm["partner"],norm["notes"],norm["provenance"],now,now)); created=True
        conn.commit(); row=conn.execute("SELECT * FROM discovery_market_references WHERE id=?",(rid,)).fetchone()
        return {"ok":True,"created":created,"item":dict(row),"warnings":warnings}
    finally: conn.close()


@router.get("/discovery/roi")
def get_discovery_roi(country: str = "", product_code: str = "", source: str = "", provider: str = "", date_from: str = "", date_to: str = ""):
    conn=get_conn()
    try:
        return PSR.calculate(conn,country=country,product_code=product_code,source=source,provider=provider,date_from=date_from,date_to=date_to)
    finally: conn.close()


@router.get("/discovery/outcome-learning")
def get_outcome_learning(country: str = "", product_code: str = "", date_from: str = "", date_to: str = "", limit: int = 1000):
    conn=get_conn()
    try:
        return OLS.snapshot(
            conn, country=country, product_code=product_code,
            date_from=date_from, date_to=date_to, limit=limit,
        )
    finally: conn.close()


@router.get("/discovery/outcome-advisory")
def get_outcome_advisory(country: str = "", product_code: str = "", date_from: str = "", date_to: str = "", limit: int = 1000):
    conn=get_conn()
    try:
        return OSA.calculate(
            conn, country=country, product_code=product_code,
            date_from=date_from, date_to=date_to, limit=limit,
        )
    finally: conn.close()


@router.get("/discovery/commercial-feedback-v3")
def get_commercial_feedback_v3(as_of: str = ""):
    import acquisition_commercial_feedback_v3 as V311
    conn=get_conn()
    try:
        conn.execute("PRAGMA query_only=ON")
        return V311.report(conn,as_of=as_of or None)
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc
    finally:conn.close()


@router.get("/discovery/procurement-first-v3")
def get_procurement_first_v3():
    import prospect_procurement_first_v3 as PROCUREMENT_STAGE
    conn=get_conn()
    try:
        conn.execute("PRAGMA query_only=ON")
        result=PROCUREMENT_STAGE.report(conn)
        import shared_business_evidence as SHARED
        result["shared_business_evidence"]=SHARED.metrics(conn)
        import outreach_conversion_recovery as CONV
        result["account_conversion"]=CONV.account_funnel(conn)
        return result
    finally:conn.close()


@router.get("/discovery/outcome-stability")
def get_outcome_stability(as_of: str = "", window_days: int = 30, maturity_lag_days: int = 30, windows: int = 3, country: str = "", product_code: str = "", limit: int = 1000):
    conn=get_conn()
    try:
        return OST.calculate(
            conn, as_of=as_of or None, window_days=window_days,
            maturity_lag_days=maturity_lag_days, windows=windows,
            country=country, product_code=product_code, limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(400,str(exc)) from exc
    finally: conn.close()


@router.get("/discovery/trade-data-decision")
def get_trade_data_decision(country: str = "", product_code: str = "", date_from: str = "", date_to: str = "", provider_candidates: str = "", monthly_cost: float | None = None, currency: str = "", coverage_notes: str = ""):
    if monthly_cost is not None and monthly_cost < 0:
        raise HTTPException(400,"monthly_cost must be >= 0")
    conn=get_conn()
    try:
        candidates=[x.strip() for x in provider_candidates.split(",") if x.strip()] if provider_candidates else None
        return PTD.calculate(conn,country=country,product_code=product_code,date_from=date_from,date_to=date_to,provider_candidates=candidates,monthly_cost=monthly_cost,currency=currency or None,coverage_notes=coverage_notes or None)
    finally: conn.close()


@router.get("/discovery/products")
def list_products(compact: int = 0):
    conn = get_conn()
    try:
        # Products were seeded by init_db; a UI GET cannot write.
        items = []
        catalog={}
        alias_owner={}
        for product in conn.execute("SELECT code,name,aliases,source FROM products ORDER BY code"):
            p=dict(product); catalog[p["code"]]=p
            for alias in [x.strip() for x in re.split(r"[,;]", str(p.get("aliases") or "")) if x.strip()]:
                alias_owner.setdefault(alias,p)
        for row in conn.execute(
            "SELECT * FROM discovery_products WHERE is_active=1 ORDER BY category,product_code"
        ):
            d = dict(row)
            for key in (
                "exact_keywords_json", "generic_keywords_json", "application_keywords_json",
                "buyer_type_keywords_json", "negative_keywords_json",
            ):
                d[key[:-5]] = _loads(d.pop(key))
            own=catalog.get(d["product_code"])
            owner=alias_owner.get(d["product_code"])
            if own:
                d["display_label"]=own.get("name") or d["product_code"]
                d["catalog_code"]=own.get("code")
                d["catalog_source"]=own.get("source")
            elif owner:
                d["display_label"]=f'{owner.get("code")} / {d["product_code"]}'
                d["catalog_code"]=owner.get("code")
                d["catalog_source"]=owner.get("source")
            else:
                d["display_label"]=d["product_code"]
            if compact:
                d = {k: d.get(k) for k in ("product_code", "category", "display_label")}
            items.append(d)
        return {"items": items}
    finally:
        conn.close()


@router.get("/discovery/countries")
def list_discovery_countries():
    conn=get_conn()
    try:
        # Keep the entire listing transaction read-only.
        rows=[dict(r) for r in conn.execute("SELECT * FROM discovery_countries WHERE is_enabled=1 ORDER BY region,CASE priority WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END,country")]
        by_region={}
        for r in rows: by_region.setdefault(r["region"],[]).append(r["country"])
        groups=[{"region":region,"countries":by_region.get(region,[])} for region in PDS.COUNTRY_REGIONS if by_region.get(region)]
        return {"items":rows,"groups":groups}
    finally: conn.close()


def _achievement_bucket(row: dict) -> str:
    status = str(row.get("discovery_status") or "")
    if status == "promoted_to_crm":
        return "promoted"
    if status == "rejected":
        return "excluded"
    if str(row.get("review_tier") or "").lower() == "high":
        return "high"
    return "research"


@router.get("/discovery/achievements")
def discovery_achievements(run_id: str = "", view: str = "all", limit: int = 200, compact: int = 0):
    """Lightweight read-only Discovery result history.

    Unlike the daily prospect work queue, this intentionally keeps promoted
    candidates visible so users can answer "what did this Run actually find?"
    after the customer has already moved into the formal CRM.
    """
    conn = get_conn()
    try:
        base_where, base_args = ["1=1"], []
        if run_id:
            base_where.append("discovery_run_id=?")
            base_args.append(run_id)
        base_sql = " AND ".join(base_where)

        counts_row = conn.execute(
            f"""SELECT
                  COUNT(*) AS all_n,
                  SUM(CASE WHEN review_tier='high' AND discovery_status<>'rejected' THEN 1 ELSE 0 END) AS high_n,
                  SUM(CASE WHEN discovery_status='promoted_to_crm' THEN 1 ELSE 0 END) AS promoted_n,
                  SUM(CASE WHEN discovery_status='rejected' THEN 1 ELSE 0 END) AS excluded_n,
                  SUM(CASE WHEN discovery_status NOT IN ('promoted_to_crm','rejected')
                            AND COALESCE(review_tier,'')<>'high' THEN 1 ELSE 0 END) AS research_n
                FROM prospect_candidates WHERE {base_sql}""",
            base_args,
        ).fetchone()
        counts = {
            "all": int(counts_row["all_n"] or 0),
            "high": int(counts_row["high_n"] or 0),
            "promoted": int(counts_row["promoted_n"] or 0),
            "research": int(counts_row["research_n"] or 0),
            "excluded": int(counts_row["excluded_n"] or 0),
        }

        allowed = {"all", "high", "promoted", "research", "excluded"}
        if view not in allowed:
            view = "all"
        where, args = list(base_where), list(base_args)
        if view == "high":
            where.extend(["review_tier='high'", "discovery_status<>'rejected'"])
        elif view == "promoted":
            where.append("discovery_status='promoted_to_crm'")
        elif view == "excluded":
            where.append("discovery_status='rejected'")
        elif view == "research":
            where.extend([
                "discovery_status NOT IN ('promoted_to_crm','rejected')",
                "COALESCE(review_tier,'')<>'high'",
            ])

        safe_limit = max(1, min(int(limit), 300))
        args.append(safe_limit)
        rows = conn.execute(
            f"""SELECT * FROM prospect_candidates
                WHERE {' AND '.join(where)}
                ORDER BY
                  CASE
                    WHEN discovery_status='promoted_to_crm' THEN 0
                    WHEN review_tier='high' THEN 1
                    WHEN discovery_status='rejected' THEN 3
                    ELSE 2
                  END,
                  review_priority DESC,total_score DESC,updated_at DESC,id DESC
                LIMIT ?""",
            args,
        ).fetchall()
        items = [_candidate_fields(dict(row)) for row in rows]
        by_id = {x["id"]: x for x in items}
        for item in items:
            item["achievement_bucket"] = _achievement_bucket(item)
            item["matches"] = []
        if by_id:
            placeholders = ",".join("?" for _ in by_id)
            match_rows = conn.execute(
                f"""SELECT candidate_id,product_code,match_type,match_score,reason,evidence_count
                    FROM prospect_product_matches
                    WHERE candidate_id IN ({placeholders})
                    ORDER BY candidate_id,
                             CASE match_type WHEN 'strong' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                             match_score DESC,product_code""",
                list(by_id),
            ).fetchall()
            for match in match_rows:
                d = dict(match)
                candidate_id = d.pop("candidate_id")
                by_id[candidate_id]["matches"].append(d)

        if compact:
            keys = {
                "id", "company_name", "domain", "website", "country", "target_country",
                "review_tier", "discovery_status", "review_priority", "total_score",
                "buyer_fit", "buyer_fit_reason", "review_priority_reason", "crm_customer_id",
                "discovery_run_id", "achievement_bucket", "matches",
            }
            compact_items = []
            for item in items:
                d = {k: item.get(k) for k in keys if k in item}
                d["matches"] = (d.get("matches") or [])[:5]
                compact_items.append(d)
            items = compact_items
        return {
            "run_id": run_id or None,
            "view": view,
            "counts": counts,
            "items": items,
        }
    finally:
        conn.close()


class _BatchedDedupRepository:
    """In-memory batch preload adapter for PDS.dedup_from_repository()."""

    def __init__(self, conn, candidates: list[dict]):
        from prospect_discovery_repository import DiscoveryRepository
        from importers.common import norm_name

        self._conn = conn
        self._fallback = None
        self._norm_name = norm_name
        self._prospect_by_domain: dict[str, str] = {}
        self._prospect_by_name: dict[str, str] = {}
        self._prospect_by_name_domainless: dict[str, str] = {}
        self._customer_by_domain: dict[str, str] = {}
        self._customer_by_name: dict[str, str] = {}
        self._alias_checked = False
        self._alias_by_norm: dict[str, str] = {}

        domains: list[str] = []
        seen_domains: set[str] = set()
        norm_names: list[str] = []
        seen_names: set[str] = set()
        need_customer_name = False
        for c in candidates:
            ident = PDS.normalize_candidate_identity(c.get("company_name"), c.get("website"))
            dom = ident["domain"]
            nn = ident["normalized_name"]
            if dom and dom not in seen_domains:
                seen_domains.add(dom)
                domains.append(dom)
            if nn and nn not in seen_names:
                seen_names.add(nn)
                norm_names.append(nn)
            if not dom and nn and not PDS.company_identity_quality(c.get("company_name"), dom)["suspicious"]:
                need_customer_name = True

        if domains:
            ph = ",".join("?" * len(domains))
            for row in conn.execute(
                f"SELECT id, domain FROM prospect_candidates WHERE domain IN ({ph})",
                domains,
            ):
                dom = row["domain"]
                rid = row["id"]
                cur = self._prospect_by_domain.get(dom)
                if cur is None or rid < cur:
                    self._prospect_by_domain[dom] = rid
            for row in conn.execute(
                f"SELECT id, domain FROM customers WHERE domain IN ({ph})",
                domains,
            ):
                dom = row["domain"]
                rid = row["id"]
                cur = self._customer_by_domain.get(dom)
                if cur is None or rid < cur:
                    self._customer_by_domain[dom] = rid

        if norm_names:
            ph = ",".join("?" * len(norm_names))
            for row in conn.execute(
                f"SELECT id, normalized_name, domain FROM prospect_candidates WHERE normalized_name IN ({ph})",
                norm_names,
            ):
                nn = row["normalized_name"]
                rid = row["id"]
                cur = self._prospect_by_name.get(nn)
                if cur is None or rid < cur:
                    self._prospect_by_name[nn] = rid
                if not str(row["domain"] or "").strip():
                    cur_dl = self._prospect_by_name_domainless.get(nn)
                    if cur_dl is None or rid < cur_dl:
                        self._prospect_by_name_domainless[nn] = rid

            if need_customer_name:
                for row in conn.execute(
                    f"SELECT id, norm_name FROM customers WHERE norm_name IN ({ph})",
                    norm_names,
                ):
                    nn = row["norm_name"]
                    rid = row["id"]
                    cur = self._customer_by_name.get(nn)
                    if cur is None or rid < cur:
                        self._customer_by_name[nn] = rid

        self._DiscoveryRepository = DiscoveryRepository

    def prospect_domain(self, domain):
        rid = self._prospect_by_domain.get(domain)
        return {"id": rid} if rid else None

    def prospect_name(self, name, *, without_domain):
        rid = (
            self._prospect_by_name_domainless.get(name)
            if without_domain
            else self._prospect_by_name.get(name)
        )
        return {"id": rid} if rid else None

    def customer_domain(self, domain):
        rid = self._customer_by_domain.get(domain)
        return {"id": rid} if rid else None

    def customer_name(self, name):
        nn = self._norm_name(name)
        if not nn:
            return None
        rid = self._customer_by_name.get(nn)
        if rid:
            return rid
        if not self._alias_checked:
            self._alias_checked = True
            for row in self._conn.execute(
                "SELECT id, aliases FROM customers WHERE aliases IS NOT NULL AND aliases<>''"
            ):
                try:
                    aliases = json.loads(row["aliases"] or "[]")
                except (ValueError, TypeError):
                    aliases = []
                if isinstance(aliases, list):
                    rid_row = row["id"]
                    for a in aliases:
                        an = self._norm_name(a)
                        if an:
                            cur = self._alias_by_norm.get(an)
                            if cur is None or rid_row < cur:
                                self._alias_by_norm[an] = rid_row
        return self._alias_by_norm.get(nn)


def _decode_evidence_profile_rows(candidate_id: str, rows: list[dict]) -> dict:
    out = {
        "version": HPE.VERSION,
        "candidate_id": candidate_id,
        "application": None,
        "purchase": None,
        "candidate_products": [],
        "needs_evidence": True,
    }
    for d in rows:
        meta = HPE._json(d.get("metadata_json"), {})
        if d["evidence_type"] == "application_signal" and out["application"] is None:
            out["application"] = meta
            out["candidate_products"] = meta.get("candidate_products") or []
        elif d["evidence_type"] == "purchase_signal" and out["purchase"] is None:
            out["purchase"] = meta
    app = out["application"] or {}
    purchase = out["purchase"] or {}
    out["application_ready"] = app.get("strength") == "strong"
    out["purchase_verified"] = bool(
        str(purchase.get("level") or "P0") in {"P2", "P3"}
        and purchase.get("has_confirmed_trade_buyer")
    )
    out["needs_purchase_evidence"] = not out["purchase_verified"]
    out["needs_evidence"] = not (out["application_ready"] and out["purchase_verified"])
    return out


def _preload_prospect_list_context(
    conn,
    candidates: list[dict],
    *,
    compact: int,
    summary_only: int,
) -> dict:
    cids = [c["id"] for c in candidates]
    ph = ",".join("?" * len(cids))

    scores: dict[str, dict] = {}
    for row in conn.execute(f"SELECT * FROM prospect_scores WHERE candidate_id IN ({ph})", cids):
        sd = dict(row)
        sd["score_reason"] = json.loads(sd.pop("score_reason_json") or "[]")
        sd["score_signals"] = json.loads(sd.pop("score_signals_json") or "[]")
        scores[sd["candidate_id"]] = sd

    v3_scores: dict[str, dict] = {}
    for row in conn.execute(f"SELECT * FROM prospect_quality_scores WHERE candidate_id IN ({ph})", cids):
        vd = dict(row)
        vd["reason"] = HPE._json(vd.pop("reason_json"), [])
        vd["signals"] = HPE._json(vd.pop("signal_json"), [])
        vd["shadow_only"] = True
        vd["changes_v2"] = False
        vd["changes_promotion"] = False
        v3_scores[vd["candidate_id"]] = vd

    profile_rows: dict[str, list[dict]] = {}
    for row in conn.execute(
        f"""SELECT candidate_id, evidence_type, metadata_json, observed_at, created_at
            FROM prospect_evidence
            WHERE candidate_id IN ({ph})
              AND evidence_type IN ('application_signal','purchase_signal')
              AND provenance IN ('hq03:application:v1','hq03:purchase:v1')
            ORDER BY COALESCE(created_at,'') DESC, id DESC""",
        cids,
    ):
        d = dict(row)
        profile_rows.setdefault(d["candidate_id"], []).append(d)

    source_rows: dict[str, dict] = {}
    for row in conn.execute(
        f"""SELECT candidate_id, evidence_type, source_url, source_title, raw_text, confidence, created_at
            FROM prospect_evidence
            WHERE candidate_id IN ({ph})
              AND evidence_type IN ('exhibition_directory','association_directory','web_search_result')
            ORDER BY COALESCE(created_at,'') ASC, id ASC""",
        cids,
    ):
        cid = row["candidate_id"]
        if cid not in source_rows:
            source_rows[cid] = dict(row)

    icp_rows: dict[str, dict] = {}
    for row in conn.execute(
        f"""SELECT candidate_id, source_url, source_title, raw_text, confidence, created_at
            FROM prospect_evidence
            WHERE candidate_id IN ({ph})
              AND evidence_type='candidate_signal'
              AND source_title='Audited Source Buyer ICP'
            ORDER BY COALESCE(created_at,'') DESC, id DESC""",
        cids,
    ):
        cid = row["candidate_id"]
        if cid not in icp_rows:
            icp_rows[cid] = dict(row)

    contacts_by_cid: dict[str, list[dict]] = {}
    if summary_only:
        for row in conn.execute(
            f"""SELECT candidate_id, role_type, is_gateway, verification_status
                FROM prospect_contacts WHERE candidate_id IN ({ph})""",
            cids,
        ):
            d = dict(row)
            cid = d.pop("candidate_id")
            contacts_by_cid.setdefault(cid, []).append(d)
        match_counts: dict[str, int] = {}
        for row in conn.execute(
            f"""SELECT candidate_id, COUNT(*) AS n
                FROM prospect_product_matches
                WHERE candidate_id IN ({ph})
                GROUP BY candidate_id""",
            cids,
        ):
            match_counts[row["candidate_id"]] = int(row["n"] or 0)
        return {
            "scores": scores,
            "v3_scores": v3_scores,
            "profile_rows": profile_rows,
            "source_rows": source_rows,
            "icp_rows": icp_rows,
            "contacts": contacts_by_cid,
            "match_counts": match_counts,
        }

    for row in conn.execute(
        f"""SELECT candidate_id, id, name, job_title, department, role_type, email, phone, whatsapp, linkedin,
                   is_gateway, gateway_reason, wa_lookup_status, wa_checked_at, wa_lookup_source,
                   confidence, verification_status, is_primary, is_fallback
            FROM prospect_contacts WHERE candidate_id IN ({ph})
            ORDER BY is_primary DESC,
                     CASE verification_status WHEN 'accepted' THEN 0 WHEN 'likely' THEN 1 ELSE 2 END,
                     confidence DESC, id""",
        cids,
    ):
        d = dict(row)
        cid = d.pop("candidate_id")
        contacts_by_cid.setdefault(cid, []).append(d)

    matches_by_cid: dict[str, list[dict]] = {}
    for row in conn.execute(
        f"""SELECT candidate_id, product_code, match_type, match_score, reason, evidence_count
            FROM prospect_product_matches WHERE candidate_id IN ({ph})
            ORDER BY match_score DESC, product_code""",
        cids,
    ):
        d = dict(row)
        cid = d.pop("candidate_id")
        matches_by_cid.setdefault(cid, []).append(d)

    cat_opps_rows: dict[str, list[dict]] = {}
    for row in conn.execute(
        f"""SELECT candidate_id, source_title, raw_text, metadata_json, provenance, observed_at, created_at
            FROM prospect_evidence
            WHERE candidate_id IN ({ph}) AND evidence_type='category_opportunity'
            ORDER BY COALESCE(created_at,'') DESC, id DESC""",
        cids,
    ):
        d = dict(row)
        cid = d.pop("candidate_id")
        cat_opps_rows.setdefault(cid, []).append(d)

    url_limit = 5 if compact else 200
    evidence_urls: dict[str, list] = {}
    for row in conn.execute(
        f"""SELECT DISTINCT candidate_id, source_url
            FROM prospect_evidence
            WHERE candidate_id IN ({ph})
            ORDER BY candidate_id, source_url""",
        cids,
    ):
        cid = row["candidate_id"]
        bucket = evidence_urls.setdefault(cid, [])
        if len(bucket) < url_limit:
            bucket.append(row["source_url"])

    evidence_types: dict[str, list] = {}
    for row in conn.execute(
        f"""SELECT DISTINCT candidate_id, evidence_type
            FROM prospect_evidence
            WHERE candidate_id IN ({ph})
            ORDER BY candidate_id, evidence_type""",
        cids,
    ):
        evidence_types.setdefault(row["candidate_id"], []).append(row["evidence_type"])

    evidence_details: dict[str, list[dict]] = {}
    if compact:
        ev_sql = (
            f"""SELECT candidate_id, evidence_type, source_url, metadata_json, observed_at
                FROM prospect_evidence
                WHERE candidate_id IN ({ph})
                  AND evidence_type IN ('importyeti_trade','manual_trade_public')
                ORDER BY COALESCE(created_at,'') ASC, id ASC"""
        )
    else:
        ev_sql = (
            f"""SELECT candidate_id, evidence_type, source_url, source_title, raw_text,
                       confidence, metadata_json, provenance, observed_at
                FROM prospect_evidence
                WHERE candidate_id IN ({ph})
                ORDER BY COALESCE(created_at,'') ASC, id ASC"""
        )
    for ev in conn.execute(ev_sql, cids):
        x = dict(ev)
        cid = x.pop("candidate_id")
        bucket = evidence_details.setdefault(cid, [])
        if compact and len(bucket) >= 8:
            continue
        try:
            x["metadata"] = json.loads(x.pop("metadata_json") or "{}")
        except (TypeError, json.JSONDecodeError):
            x["metadata"] = {}
        bucket.append(x)

    dedup_repo = _BatchedDedupRepository(conn, candidates)
    return {
        "scores": scores,
        "v3_scores": v3_scores,
        "profile_rows": profile_rows,
        "source_rows": source_rows,
        "icp_rows": icp_rows,
        "contacts": contacts_by_cid,
        "matches": matches_by_cid,
        "cat_opps_rows": cat_opps_rows,
        "evidence_urls": evidence_urls,
        "evidence_types": evidence_types,
        "evidence_details": evidence_details,
        "dedup_repo": dedup_repo,
    }


@router.get("/prospects")
def list_prospects(status: str = "", country: str = "", q: str = "", buyer_fit: str = "",
                   min_priority: int = 0, reviewable_only: bool = False,
                   discovery_run_id: str = "", limit: int = 100, compact: int = 0,
                   summary_only: int = 0, ids: str = ""):
    conn = get_conn()
    try:
        import database_access as DB_ACCESS
        read_only = DB_ACCESS.is_readonly(conn)
        where, args = ["1=1"], []
        selected_ids = [x.strip() for x in str(ids or "").split(",") if x.strip()][:200]
        if selected_ids:
            where.append("id IN (%s)" % ",".join("?" * len(selected_ids)))
            args.extend(selected_ids)
        if status:
            where.append("discovery_status=?")
            args.append(status)
        if country:
            where.append("country=?")
            args.append(country)
        if buyer_fit:
            where.append("buyer_fit=?")
            args.append(buyer_fit)
        if discovery_run_id:
            where.append("discovery_run_id=?")
            args.append(discovery_run_id)
        if min_priority > 0:
            where.append("review_priority>=?")
            args.append(max(0, min(int(min_priority), 100)))
        if reviewable_only:
            where.append("discovery_status NOT IN ('rejected','promoted_to_crm')")
            where.append("country_validation_status<>'mismatch'")
            where.append("buyer_fit<>'supplier_peer'")
        if q:
            where.append("(company_name LIKE ? OR domain LIKE ?)")
            args.extend([f"%{q}%", f"%{q}%"])
        args.append(max(1, min(limit, 300)))
        rows = conn.execute(
            f"""SELECT * FROM prospect_candidates WHERE {' AND '.join(where)}
                ORDER BY review_priority DESC,total_score DESC,updated_at DESC,id DESC LIMIT ?""", args
        ).fetchall()
        if not rows:
            return {"items": []}

        candidates = [_candidate_fields(dict(row)) for row in rows]
        ctx = _preload_prospect_list_context(
            conn, candidates, compact=compact, summary_only=summary_only
        )
        scores_map = ctx["scores"]
        v3_map = ctx["v3_scores"]
        profile_rows_map = ctx["profile_rows"]
        source_rows_map = ctx["source_rows"]
        icp_rows_map = ctx["icp_rows"]
        contacts_map = ctx["contacts"]

        items = []
        relevant_roles = _RELEVANT_CONTACT_ROLES
        for d in candidates:
            cid = d["id"]
            score = scores_map.get(cid)
            if score is None:
                score = (PSS.get_score(conn, cid, recalculate_if_missing=not read_only) or {}) if not read_only else {}
            source_summary = _decode_source_context(source_rows_map.get(cid))
            buyer_icp_signal = _decode_buyer_icp_signal(icp_rows_map.get(cid))
            evidence_profile = _decode_evidence_profile_rows(cid, profile_rows_map.get(cid) or [])
            v3_score = v3_map.get(cid)
            contacts = contacts_map.get(cid) or []

            if summary_only:
                accepted = [x for x in contacts if x.get("verification_status") == "accepted"]
                accepted_relevant = [x for x in accepted if x.get("role_type") in relevant_roles]
                accepted_gateways = [x for x in accepted if x.get("is_gateway")]
                product_match_count = int(ctx["match_counts"].get(cid, 0))
                items.append({
                    "id": cid,
                    "company_name": d.get("company_name"),
                    "discovery_status": d.get("discovery_status"),
                    "next_contact_review_at": d.get("next_contact_review_at"),
                    "review_due": bool(d.get("review_due")),
                    "buyer_fit": d.get("buyer_fit"),
                    "country_validation_status": d.get("country_validation_status"),
                    "review_priority": d.get("review_priority"),
                    "v2_score": {
                        k: score.get(k) for k in ("total_score","product_score","industry_score") if k in score
                    },
                    "contact_summary": {
                        "accepted_relevant": len(accepted_relevant),
                        "accepted_gateway": len(accepted_gateways),
                        "gateway": sum(1 for x in contacts if x.get("is_gateway")),
                        "accepted": len(accepted),
                        "total": len(contacts),
                    },
                    "source_summary": source_summary,
                    "buyer_icp_signal": buyer_icp_signal,
                    "product_match_count": product_match_count,
                    "evidence_profile": evidence_profile,
                    "v3_quality_score": v3_score,
                })
                continue

            d["matches"] = ctx["matches"].get(cid) or []
            d["category_opportunities"] = _decode_category_opportunities(ctx["cat_opps_rows"].get(cid) or [])
            d["source_summary"] = source_summary
            d["buyer_icp_signal"] = buyer_icp_signal
            d["product_match_count"] = len(d["matches"])
            d["evidence_profile"] = evidence_profile
            d["v3_quality_score"] = v3_score
            d["evidence_urls"] = ctx["evidence_urls"].get(cid) or []
            d["evidence_types"] = ctx["evidence_types"].get(cid) or []
            d["evidence_details"] = ctx["evidence_details"].get(cid) or []
            # Current CRM duplicate warning is read-only; promotion re-checks it transactionally.
            dup = PDS.dedup_from_repository(
                ctx["dedup_repo"], company_name=d["company_name"], website=d.get("website")
            )
            if dup.get("prospect_id") == cid:
                dup = {**dup, "status": "new", "prospect_id": None}
            d["duplicate"] = dup
            d["v2_score"] = score
            accepted = [x for x in contacts if x.get("verification_status") == "accepted"]
            accepted_relevant = [x for x in accepted if x.get("role_type") in relevant_roles]
            gateways = [x for x in contacts if x.get("is_gateway")]
            accepted_gateways = [x for x in accepted if x.get("is_gateway")]
            primary = next(
                (x for x in contacts if x.get("is_primary") and x.get("verification_status") == "accepted"),
                accepted[0] if accepted else next((x for x in contacts if x.get("is_primary")), None),
            )
            primary_relevant = next(
                (x for x in accepted_relevant if x.get("is_primary")),
                accepted_relevant[0] if accepted_relevant else None,
            )
            primary_gateway = next(
                (x for x in accepted_gateways if x.get("is_primary")),
                accepted_gateways[0] if accepted_gateways else next(iter(gateways), None),
            )
            d["contact_summary"] = {
                "total": len(contacts),
                "accepted": len(accepted),
                "accepted_relevant": len(accepted_relevant),
                "gateway": len(gateways),
                "accepted_gateway": len(accepted_gateways),
                "likely": sum(1 for x in contacts if x.get("verification_status") == "likely"),
                "accepted_with_email": sum(1 for x in accepted if str(x.get("email") or "").strip()),
                "primary": primary,
                "primary_relevant": primary_relevant,
                "primary_gateway": primary_gateway,
            }
            if compact:
                slim_contact_keys = {"id", "name", "job_title", "role_type", "email", "phone", "whatsapp", "is_gateway"}
                def slim_contact(value):
                    return ({k: value.get(k) for k in slim_contact_keys if k in value} if value else None)
                for key in ("primary", "primary_relevant", "primary_gateway"):
                    d["contact_summary"][key] = slim_contact(d["contact_summary"].get(key))
                score_keys = {
                    "total_score", "grade", "trade_score", "product_score", "industry_score",
                    "contact_score", "china_source_score", "freshness_score", "score_version", "calculated_at",
                }
                d["v2_score"] = {k: score.get(k) for k in score_keys if k in score}
                d["duplicate"] = {k: dup.get(k) for k in ("status", "crm_customer_id", "prospect_id") if k in dup}
                d["matches"] = (d.get("matches") or [])[:5]
                d["category_opportunities"] = (d.get("category_opportunities") or [])[:4]
                keys = {
                    "id", "company_name", "domain", "website", "country", "target_country",
                    "discovery_status", "buyer_fit", "buyer_fit_reason", "review_priority",
                    "review_tier", "review_priority_reason", "total_score", "crm_customer_id",
                    "country_validation_status", "country_validation_reason", "email", "phone",
                    "hold_reason", "review_due", "contact_research_attempts", "contact_research_status",
                    "contact_research_outcome", "last_contact_research_at", "next_contact_review_at",
                    "matches", "category_opportunities", "evidence_urls", "evidence_types",
                    "evidence_details", "duplicate", "v2_score", "contact_summary", "discovery_run_id",
                    "source_summary", "buyer_icp_signal", "product_match_count",
                    "evidence_profile", "v3_quality_score",
                }
                d = {k: d.get(k) for k in keys if k in d}
            items.append(d)
        return {"items": items}
    finally:
        conn.close()


def _contact_out(row) -> dict:
    d = dict(row)
    for key in ("verification_signals_json", "role_signals_json"):
        raw = d.pop(key, "[]")
        try: d[key[:-5]] = json.loads(raw or "[]")
        except (TypeError, json.JSONDecodeError): d[key[:-5]] = []
    return d


def _candidate_or_404(conn, candidate_id):
    row = conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)).fetchone()
    if not row: raise HTTPException(404, "prospect not found")
    return dict(row)


def _contact_or_404(conn, candidate_id, contact_id):
    row = conn.execute("SELECT * FROM prospect_contacts WHERE id=? AND candidate_id=?", (contact_id,candidate_id)).fetchone()
    if not row: raise HTTPException(404, "prospect contact not found")
    return dict(row)


@router.get("/prospects/{candidate_id}/contacts")
def list_prospect_contacts(candidate_id: str):
    conn=get_conn()
    try:
        _candidate_or_404(conn,candidate_id)
        rows=conn.execute("SELECT * FROM prospect_contacts WHERE candidate_id=? ORDER BY is_primary DESC,confidence DESC,created_at,id",(candidate_id,)).fetchall()
        return {"items":[_contact_out(r) for r in rows]}
    finally: conn.close()


@router.post("/prospects/{candidate_id}/contacts")
def add_prospect_contact(candidate_id: str, payload: ProspectContactIn):
    conn=get_conn()
    try:
        c=_candidate_or_404(conn,candidate_id); data=payload.model_dump()
        if not any(data.get(x) for x in ("name","email","phone","whatsapp","linkedin")): raise HTTPException(400,"联系人至少需要姓名或一个联系方式")
        assessed=PCS.evaluate_contact(data,c.get("domain")); data.update(assessed)
        data["verification_signals_json"]=json.dumps(data.pop("verification_signals"),ensure_ascii=False); data["role_signals_json"]=json.dumps(data.pop("role_signals"),ensure_ascii=False)
        saved=PCS.upsert_contact(conn,candidate_id,data); score=PSS.recalculate(conn,candidate_id); conn.commit(); return {"ok":True,"contact":_contact_out(saved),"v2_score":score}
    finally: conn.close()


@router.patch("/prospects/{candidate_id}/contacts/{contact_id}")
def patch_prospect_contact(candidate_id: str, contact_id: str, payload: ProspectContactPatch):
    conn=get_conn()
    try:
        candidate=_candidate_or_404(conn,candidate_id); old=_contact_or_404(conn,candidate_id,contact_id)
        data={**old,**payload.model_dump(exclude_unset=True)}
        requested=data.get("verification_status")
        if requested not in {None,"discovered","likely","verified","accepted","rejected","stale"}: raise HTTPException(400,"invalid verification_status")
        # Generic PATCH cannot manufacture verified/accepted; dedicated human accept action owns accepted.
        if requested in {"verified","accepted"} and requested != old.get("verification_status"): raise HTTPException(400,"verified/accepted cannot be set by generic patch")
        role=PCS.classify_role(data.get("job_title"),data.get("department"),data.get("email")); assessment=PCS.evaluate_contact(data,candidate.get("domain"),current_status=old.get("verification_status"))
        norm=PCS.normalized_contact(data); now=now_str()
        phone_changed = PCS.normalize_phone(old.get("phone")) != norm.get("phone")
        vals=(norm.get("name"),norm.get("job_title"),norm.get("department"),role["role_type"],norm.get("email"),norm.get("phone"),norm.get("whatsapp"),norm.get("linkedin"),norm.get("source_type") or "manual",norm.get("source_url"),norm.get("source_text"),assessment["confidence"],assessment["confidence_reason"],assessment["verification_reason"],json.dumps(assessment["verification_signals"],ensure_ascii=False),role["reason"],json.dumps(role["signals"],ensure_ascii=False),assessment["verification_status"],now,contact_id,candidate_id)
        conn.execute("""UPDATE prospect_contacts SET name=?,job_title=?,department=?,role_type=?,email=?,phone=?,whatsapp=?,linkedin=?,source_type=?,source_url=?,source_text=?,confidence=?,confidence_reason=?,verification_reason=?,verification_signals_json=?,role_reason=?,role_signals_json=?,verification_status=?,updated_at=? WHERE id=? AND candidate_id=?""",vals); PSS.recalculate(conn,candidate_id); conn.commit()
        if phone_changed:
            conn.execute("""UPDATE prospect_contacts
                            SET wa_lookup_status='not_checked',wa_checked_at=NULL,
                                wa_lookup_source=NULL,wa_lookup_job_id=NULL,updated_at=?
                            WHERE id=? AND candidate_id=?""",(now,contact_id,candidate_id))
        PSS.recalculate(conn,candidate_id); conn.commit()
        return {"ok":True,"contact":_contact_out(_contact_or_404(conn,candidate_id,contact_id))}
    finally: conn.close()


def _set_contact_status(candidate_id,contact_id,status):
    conn=get_conn()
    try:
        candidate=_candidate_or_404(conn,candidate_id)
        contact=_contact_or_404(conn,candidate_id,contact_id)
        now=now_str()
        conn.execute("UPDATE prospect_contacts SET verification_status=?,verification_reason=?,updated_at=? WHERE id=? AND candidate_id=?",(status,"human review: "+status,now,contact_id,candidate_id))
        if status=="accepted" and contact.get("role_type") in _RELEVANT_CONTACT_ROLES and candidate.get("discovery_status")=="on_hold":
            conn.execute("""UPDATE prospect_candidates
                            SET discovery_status='qualified',next_contact_review_at=NULL,hold_reason=NULL,updated_at=?
                            WHERE id=?""",(now,candidate_id))
        PSS.recalculate(conn,candidate_id); conn.commit()
        return {"ok":True,"contact":_contact_out(_contact_or_404(conn,candidate_id,contact_id))}
    finally: conn.close()

@router.post("/prospects/{candidate_id}/contacts/{contact_id}/check-whatsapp")
def check_prospect_contact_whatsapp(candidate_id:str,contact_id:str):
    conn=get_conn()
    try:
        _candidate_or_404(conn,candidate_id); _contact_or_404(conn,candidate_id,contact_id)
        try:
            result=PWL.queue_contact(conn,candidate_id,contact_id,force=True)
        except KeyError as exc:
            raise HTTPException(404,"prospect contact not found") from exc
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from exc
        except WSC.WhatsAppSchedulerError as exc:
            conn.commit()
            raise HTTPException(503,str(exc)) from exc
        conn.commit()
        result["contact"]=_contact_out(_contact_or_404(conn,candidate_id,contact_id))
        return result
    finally:
        conn.close()


@router.post("/prospects/{candidate_id}/contacts/{contact_id}/accept")
def accept_prospect_contact(candidate_id:str,contact_id:str): return _set_contact_status(candidate_id,contact_id,"accepted")
@router.post("/prospects/{candidate_id}/contacts/{contact_id}/reject")
def reject_prospect_contact(candidate_id:str,contact_id:str): return _set_contact_status(candidate_id,contact_id,"rejected")

@router.post("/prospects/{candidate_id}/contacts/{contact_id}/primary")
def primary_prospect_contact(candidate_id:str,contact_id:str):
    conn=get_conn()
    try:
        _candidate_or_404(conn,candidate_id); _contact_or_404(conn,candidate_id,contact_id)
        conn.execute("UPDATE prospect_contacts SET is_primary=0,updated_at=? WHERE candidate_id=?",(now_str(),candidate_id)); conn.execute("UPDATE prospect_contacts SET is_primary=1,updated_at=? WHERE id=? AND candidate_id=?",(now_str(),contact_id,candidate_id)); PSS.recalculate(conn,candidate_id); conn.commit()
        return {"ok":True,"contact":_contact_out(_contact_or_404(conn,candidate_id,contact_id))}
    finally: conn.close()

@router.post("/prospects/{candidate_id}/research-contacts")
def research_prospect_contacts(candidate_id:str):
    conn=get_conn()
    try:
        c=_candidate_or_404(conn,candidate_id)
        if not c.get("website"): raise HTTPException(400,"prospect has no website")
        started=now_str()
        conn.execute("""UPDATE prospect_candidates
                        SET contact_research_status='researching',
                            contact_research_attempts=COALESCE(contact_research_attempts,0)+1,
                            last_contact_research_at=?,
                            contact_research_outcome='researching',
                            discovery_status=CASE WHEN discovery_status='on_hold' THEN 'qualified' ELSE discovery_status END,
                            next_contact_review_at=NULL,
                            hold_reason=NULL,
                            updated_at=?
                        WHERE id=?""",(started,started,candidate_id)); conn.commit()
        try:
            products=[dict(r) for r in conn.execute("SELECT * FROM discovery_products WHERE is_active=1")]
            import os
            if os.environ.get("CRM_OUTREACH_CONVERSION_V1")=="1":
                import prospect_product_readiness_v3 as PRODUCT
                prior=PRODUCT.original_pages(conn,c)
                known=bool(prior and PRODUCT.grade_profile(conn,c,pages=prior)["explicit_grade_verified"])
                focus="named_contact" if known else "business_evidence"
                research=PWR.research_website(c["website"],products,rescue_403=True,
                    research_focus=focus,prior_page_urls=tuple(x["source_url"] for x in prior))
                research["research_focus"]=focus
            else:research=PWR.research_website(c["website"],products)
            # Deep-research refresh: contact research already has fresh official
            # website text. Reuse it to resolve stale/ambiguous buyer-fit and
            # country evidence instead of leaving mixed/unknown candidates stuck.
            buyer_refresh=PDS.classify_buyer_fit(
                research.get("combined_text") or "",
                research.get("company_type"),
                research.get("matches") or [],
            )
            buyer_fit_current=str(c.get("buyer_fit") or "unknown")
            buyer_fit_new=buyer_fit_current
            if buyer_fit_current in {"mixed_peer_buyer","unknown"} and buyer_refresh.get("fit") in {
                "target_buyer","distributor_buyer","supplier_peer"
            }:
                buyer_fit_new=buyer_refresh["fit"]

            target_country=c.get("target_country") or c.get("country")
            country_refresh=PDS.validate_candidate_country(
                target_country,
                c.get("domain") or c.get("website"),
                research,
            ) if target_country else {"status":"unknown","country":None,"reason":"无目标国家","signals":[]}
            country_status_new=c.get("country_validation_status") or "unknown"
            country_reason_new=c.get("country_validation_reason")
            country_signals_new=c.get("country_validation_signals_json") or "[]"
            if country_status_new in {"unknown","likely"} and country_refresh.get("status") in {
                "confirmed","likely","mismatch"
            }:
                country_status_new=country_refresh["status"]
                country_reason_new=country_refresh.get("reason")
                country_signals_new=json.dumps(country_refresh.get("signals") or [],ensure_ascii=False)

            conn.execute(
                """UPDATE prospect_candidates
                   SET company_type=COALESCE(?,company_type),
                       buyer_fit=?,buyer_fit_reason=?,buyer_fit_signals_json=?,
                       country_validation_status=?,country_validation_reason=?,
                       country_validation_signals_json=?,updated_at=?
                   WHERE id=?""",
                (
                    research.get("company_type"),
                    buyer_fit_new,
                    buyer_refresh.get("reason") if buyer_fit_new != buyer_fit_current else c.get("buyer_fit_reason"),
                    json.dumps(buyer_refresh.get("signals") or [],ensure_ascii=False)
                        if buyer_fit_new != buyer_fit_current else c.get("buyer_fit_signals_json") or "[]",
                    country_status_new,country_reason_new,country_signals_new,now_str(),candidate_id,
                ),
            )
            match_refresh=MATCH_REFRESH.refresh(
                conn,candidate_id,research,
                allowed_product_codes={p["product_code"] for p in products},
            )
            saved=PWR.persist_researched_contacts(conn,candidate_id,research)
            # Contact research must not bulk-drive WhatsApp Web. Keep discovered
            # phone numbers as research data and only check WhatsApp when a
            # specific contact is intentionally selected via /check-whatsapp.
            wa_lookup={
                "mode":"targeted_only",
                "queued":0,
                "skipped":len(saved),
                "errors":[],
            }
            active=[dict(r) for r in conn.execute(
                """SELECT * FROM prospect_contacts
                   WHERE candidate_id=? AND verification_status<>'rejected'
                   ORDER BY confidence DESC,created_at,id""",(candidate_id,)
            )]
            relevant=[x for x in active if x.get("role_type") in _RELEVANT_CONTACT_ROLES]
            gateways=[x for x in active if x.get("is_gateway")]
            outcome=(
                "target_candidates_found" if relevant
                else "gateway_found" if gateways
                else "general_contact_only" if active
                else "no_contact_found"
            )
            conn.execute("""UPDATE prospect_candidates
                            SET contact_research_outcome=?,last_contact_research_at=?,updated_at=?
                            WHERE id=?""",(outcome,now_str(),now_str(),candidate_id))
            PSS.recalculate(conn,candidate_id)
            HPE.persist_v3(conn, HPE.calculate_v3(conn, candidate_id))
            conn.commit()
            row=conn.execute("SELECT contact_research_attempts FROM prospect_candidates WHERE id=?",(candidate_id,)).fetchone()
            return {"ok":True,"status":research["contact_research_status"],"outcome":outcome,
                    "official_match_refresh":match_refresh,
                    "attempts":int(row["contact_research_attempts"] or 0) if row else 0,
                    "research_focus":research.get("research_focus"),
                    "contacts":[_contact_out(x) for x in saved],"errors":research.get("errors",[]),
                    "wa_lookup":wa_lookup,
                    "buyer_fit_refresh":{"from":buyer_fit_current,"to":buyer_fit_new,
                                         "reason":buyer_refresh.get("reason"),
                                         "signals":buyer_refresh.get("signals") or []},
                    "country_refresh":{"status":country_status_new,
                                       "reason":country_reason_new}}
        except Exception as exc:
            conn.execute("""UPDATE prospect_candidates
                            SET contact_research_status='needs_manual_review',
                                contact_research_outcome='needs_manual_review',updated_at=?
                            WHERE id=?""",(now_str(),candidate_id)); conn.commit()
            raise HTTPException(502,f"contact research failed: {exc}")
    finally: conn.close()


@router.get("/discovery/aq04-buyer-product-audit")
def get_aq04_buyer_product_audit():
    conn=get_conn()
    try:
        return AQ04.cohort(conn)
    finally:
        conn.close()


@router.get("/prospects/{candidate_id}/aq04-buyer-product-fit")
def get_aq04_buyer_product_fit(candidate_id: str):
    conn=get_conn()
    try:
        _candidate_or_404(conn,candidate_id)
        return AQ04.evaluate(conn,candidate_id)
    finally:
        conn.close()


@router.get("/discovery/aq04c-commercial-pilot")
def get_aq04c_commercial_pilot():
    conn=get_conn()
    try:
        return AQ04C.get_all(conn)
    finally:
        conn.close()


@router.get("/prospects/{candidate_id}/aq04c-proposal")
def get_aq04c_proposal(candidate_id: str):
    conn=get_conn()
    try:
        try:
            return AQ04C.get_one(conn,candidate_id)
        except ValueError as exc:
            raise HTTPException(409,str(exc))
    finally:
        conn.close()


@router.post("/prospects/{candidate_id}/aq04c-proposal")
def revise_aq04c_proposal(candidate_id: str, payload: AQ04CProposalIn):
    conn=get_conn()
    try:
        try:
            result=AQ04C.revise(
                conn,candidate_id,subject=payload.subject,body=payload.body_text,
                revision=payload.revision,review_hash=payload.review_hash,
                policy_hash=payload.policy_hash,
            )
            conn.commit()
            return result
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(409,str(exc))
    finally:
        conn.close()


@router.get("/prospects/{candidate_id}/aq04d-handoff-preflight")
def get_aq04d_handoff_preflight(candidate_id: str):
    conn=get_conn()
    try:
        return AQ04D.preflight(conn,candidate_id)
    finally:
        conn.close()


@router.post("/prospects/{candidate_id}/aq04d-handoff")
def do_aq04d_handoff(candidate_id: str,payload: AQ04DHandoffIn):
    conn=get_conn()
    try:
        try:
            if payload.confirmation!=AQ04D.CONFIRMATION:
                raise ValueError("必须确认仅生成待审核邮件")
            # Author via routed AI *outside* the write lock. The handoff
            # rechecks every evidence/version/send gate under BEGIN IMMEDIATE.
            ai_copy=(AQ04D.author_ai_copy(conn,candidate_id)
                     if AQ04D.LBC.PUBLIC_BRAND=="lanjing" else None)
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            result=AQ04D.handoff(conn,candidate_id,revision=payload.revision,
                review_hash=payload.review_hash,policy_hash=payload.policy_hash,
                confirmation=payload.confirmation,ai_copy=ai_copy)
            conn.commit()
            return result
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(409,str(exc))
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()


@router.get("/discovery/aq04b-feedback-cohort")
def get_aq04b_feedback_cohort():
    conn=get_conn()
    try:
        return AQ04B.read_cohort(conn)
    finally:
        conn.close()


@router.get("/prospects/{candidate_id}/aq04b-feedback")
def get_aq04b_feedback(candidate_id: str):
    conn=get_conn()
    try:
        try:
            return AQ04B.read_one(conn,candidate_id)
        except ValueError as exc:
            raise HTTPException(404,str(exc))
    finally:
        conn.close()


@router.post("/prospects/{candidate_id}/aq04b-feedback")
def save_aq04b_feedback(candidate_id: str, payload: AQ04BFeedbackIn):
    """Only human-triggered structured evidence notes, no dispatch or promotion."""
    conn=get_conn()
    try:
        try:
            result=AQ04B.add_human_feedback(
                conn,candidate_id,category=payload.category,signal=payload.signal,
                source_kind=payload.source_kind,source_ref=payload.source_ref,
                note=payload.note,review_hash=payload.review_hash,
                policy_hash=payload.policy_hash,
            )
            conn.commit()
            return result
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(409,str(exc))
    finally:
        conn.close()


@router.get("/prospects/{candidate_id}/evidence-profile")
def get_prospect_evidence_profile(candidate_id: str):
    conn = get_conn()
    try:
        _candidate_or_404(conn, candidate_id)
        return {
            "profile": HPE.read_profile(conn, candidate_id),
            "v3_score": HPE.get_v3(conn, candidate_id, recalculate_if_missing=False),
            "category_fit_shadow": PCFS.read_shadow(conn, candidate_id),
            "aq03_evidence_trust": AQ03.candidate_audit(conn, candidate_id),
            "aq04_buyer_product_shadow": AQ04.evaluate(conn,candidate_id),
            "shadow_only": True,
        }
    finally:
        conn.close()


@router.post("/prospects/{candidate_id}/research-evidence")
def research_prospect_evidence(candidate_id: str):
    conn = get_conn()
    try:
        _candidate_or_404(conn, candidate_id)
        try:
            return HPE.research_candidate(conn, candidate_id)
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            conn.rollback()
            raise HTTPException(502, f"evidence research failed: {exc}") from exc
    finally:
        conn.close()


@router.get("/prospects/{candidate_id}/score")
def get_prospect_score(candidate_id: str):
    conn = get_conn()
    try:
        _candidate_or_404(conn, candidate_id)
        return {"score": PSS.get_score(conn, candidate_id)}
    finally:
        conn.close()


@router.post("/prospects/{candidate_id}/score/recalculate")
def recalculate_prospect_score(candidate_id: str):
    conn = get_conn()
    try:
        _candidate_or_404(conn, candidate_id)
        score = PSS.recalculate(conn, candidate_id)
        conn.commit()
        return {"ok": True, "score": score}
    finally:
        conn.close()


@router.get("/prospects/{candidate_id}")
def get_prospect(candidate_id: str):
    conn = get_conn()
    try:
        return _prospect(conn, candidate_id)
    finally:
        conn.close()


def _review_status(candidate_id: str, status: str):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT discovery_status FROM prospect_candidates WHERE id=?", (candidate_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "prospect not found")
        if row["discovery_status"] == "promoted_to_crm":
            raise HTTPException(409, "已加入 CRM 的候选不能再变更审核状态")
        conn.execute(
            """UPDATE prospect_candidates
               SET discovery_status=?,
                   next_contact_review_at=CASE WHEN ?='on_hold' THEN next_contact_review_at ELSE NULL END,
                   hold_reason=CASE WHEN ?='on_hold' THEN hold_reason ELSE NULL END,
                   updated_at=?
               WHERE id=?""",
            (status, status, status, now_str(), candidate_id),
        )
        conn.commit()
        return {"ok": True, "id": candidate_id, "status": status}
    finally:
        conn.close()


def _defer_prospect(candidate_id: str, days: int = 30, reason: str | None = None):
    conn=get_conn()
    try:
        row=conn.execute("SELECT discovery_status FROM prospect_candidates WHERE id=?",(candidate_id,)).fetchone()
        if not row: raise HTTPException(404,"prospect not found")
        if row["discovery_status"]=="promoted_to_crm":
            raise HTTPException(409,"已加入 CRM 的候选不能再暂缓")
        days=max(1,min(int(days or 30),365))
        now_dt=datetime.datetime.fromisoformat(now_str()[:19])
        review_at=(now_dt+datetime.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        hold_reason=(reason or "manual_hold").strip()[:300]
        conn.execute("""UPDATE prospect_candidates
                        SET discovery_status='on_hold',next_contact_review_at=?,hold_reason=?,updated_at=?
                        WHERE id=?""",(review_at,hold_reason,now_str(),candidate_id))
        conn.commit()
        return {"ok":True,"id":candidate_id,"status":"on_hold","next_contact_review_at":review_at,
                "hold_reason":hold_reason}
    finally: conn.close()


@router.post("/prospects/{candidate_id}/defer")
def defer_prospect(candidate_id: str, payload: ProspectDeferIn):
    return _defer_prospect(candidate_id,payload.days,payload.reason)


@router.post("/prospects/{candidate_id}/hold")
def hold(candidate_id: str):
    return _defer_prospect(candidate_id,30,"manual_hold")


@router.post("/prospects/{candidate_id}/reject")
def reject(candidate_id: str):
    return _review_status(candidate_id, "rejected")


@router.post("/prospects/{candidate_id}/evidence")
def add_manual_evidence(candidate_id: str, payload: ManualEvidenceIn):
    conn = get_conn()
    try:
        candidate=conn.execute("SELECT * FROM prospect_candidates WHERE id=?", (candidate_id,)).fetchone()
        if not candidate:
            raise HTTPException(404, "prospect not found")
        source_url = (payload.source_url or "").strip()
        if not source_url.startswith(("http://", "https://")):
            raise HTTPException(400, "source_url 必须是公开 http/https URL")
        evidence_type = (payload.evidence_type or "manual_public_source").strip()
        metadata={}; warnings=[]
        if evidence_type in PTE.TRADE_TYPES:
            import prospect_multisource_v3 as MS
            evidence_type,metadata,warnings=PTE.normalize_trade_payload(payload.model_dump())
            check=MS.validated_trade(conn,dict(candidate),{"metadata":metadata,"source_url":source_url,"raw_text":payload.raw_text})
            metadata["v3_record"]=check
            warnings.extend(check["reasons"])
            if not check["relevant_product"]:warnings.append("unrelated_or_unconfirmed_product_description")
            # Serialize duplicate original-row detection and insertion. No schema migration.
            conn.execute("BEGIN IMMEDIATE")
            if metadata.get("record_ref"):
                existing=MS.duplicate_trade(conn,candidate_id,check,source_url,metadata["record_ref"])
                if existing:
                    conn.rollback()
                    if existing["conflict"]:raise HTTPException(409,"同一原始记录引用的内容冲突，需人工复核")
                    return {"ok":True,"evidence_id":existing["id"],"evidence_type":evidence_type,"reused":True,
                            "warnings":warnings,"trade_record":check}

        if payload.product_code and not conn.execute(
            "SELECT 1 FROM discovery_products WHERE product_code=?", (payload.product_code,)
        ).fetchone():
            raise HTTPException(400, "product_code 不存在")
        from db import IdGen
        eid = IdGen(conn, "prospect_evidence", "PEV").next()
        conn.execute(
            """INSERT INTO prospect_evidence
               (id,candidate_id,product_code,evidence_type,source_url,source_title,
                raw_text,confidence,metadata_json,provenance,observed_at,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                eid, candidate_id, payload.product_code, evidence_type, source_url,
                payload.source_title, payload.raw_text,
                max(0.0, min(float(payload.confidence), 1.0)),
                json.dumps(metadata,ensure_ascii=False), "manual:web", payload.observed_at or payload.shipment_date, now_str(),
            ),
        )
        if "linkedin.com/" in source_url.lower():
            conn.execute(
                "UPDATE prospect_candidates SET linkedin_url=?,updated_at=? WHERE id=?",
                (source_url, now_str(), candidate_id),
            )
        score=PSS.recalculate(conn,candidate_id)
        v3_score=HPE.persist_v3(conn,HPE.calculate_v3(conn,candidate_id))
        conn.commit()
        return {"ok": True, "evidence_id": eid, "evidence_type": evidence_type, "warnings": warnings, "v2_score": score, "v3_score": v3_score,"trade_record":metadata.get("v3_record")}
    finally:
        conn.close()


@router.post("/prospects/{candidate_id}/promote")
def promote(candidate_id: str, payload: PromoteIn | None = None, request: Request = None):
    conn = get_conn()
    try:
        try:
            body = payload or PromoteIn()
            result = PPS.promote_candidate(
                conn, candidate_id, actor="web",
                actor_user_id=MULTI_SALES.trusted_new_customer_actor(request)[0],
                confirm_mixed=body.confirm_mixed,
                override=body.override,
                override_reason=body.override_reason,
            )
            conn.commit()
            return result
        except PPS.PromotionError as exc:
            conn.rollback()
            raise HTTPException(409, str(exc))
    finally:
        conn.close()


@router.get("/prospects/{candidate_id}/category-promotion-preflight")
def category_promotion_preflight(candidate_id: str):
    conn = get_conn()
    try:
        try:
            return PPS.category_promotion_preflight(conn, candidate_id)
        except PPS.PromotionError as exc:
            raise HTTPException(404, str(exc))
    finally:
        conn.close()


@router.post("/prospects/{candidate_id}/add-to-customer-pool")
def add_to_customer_pool(candidate_id: str, request: Request = None):
    """One real UI click explicitly authorizes a vetted Lanjing CRM record.

    Applies production human-category preflight under the write transaction.
    The audit note records the clicked action and independently validated facts,
    not a fabricated free-text judgement. Never authorizes outbound.
    """
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if CPS.CRS.active_company() != "LANJING":
            raise HTTPException(409,"仅澜晶工作区可一键加入客户池")
        row = conn.execute(
            "SELECT discovery_status,crm_customer_id FROM prospect_candidates WHERE id=?",
            (candidate_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "潜客不存在")
        if row["discovery_status"] == "promoted_to_crm":
            customer_id = row["crm_customer_id"]
            linked = conn.execute(
                """SELECT id FROM customers WHERE id=? AND source_primary='Prospect Discovery'
                   AND source_ref=?""", (customer_id, candidate_id),
            ).fetchone() if customer_id else None
            audit = conn.execute(
                """SELECT 1 FROM change_log WHERE entity='prospect_candidates'
                   AND entity_id=? AND field='crm_customer_id' AND new_value=?
                   AND actor='human_category_review' LIMIT 1""",
                (candidate_id,customer_id),
            ).fetchone() if linked else None
            if linked and audit:
                conn.rollback()
                return {"ok": True,"created": False,"already_in_pool": True,
                        "customer_id": customer_id,"outbound_authorized": False}
            raise HTTPException(409, "潜客已有不同的入库记录，请检查原客户档案")
        try:
            gate = PPS.category_promotion_preflight(conn,candidate_id)
            if not gate["eligible"]:
                raise PPS.PromotionError(
                    "暂不能加入客户池：" + "；".join(gate["reasons"]))
            # Click itself is the human decision. The system-generated audit
            # note is factual, not a fabricated opinion or purchase claim.
            result = PPS.promote_candidate(
                conn,candidate_id,actor="human_category_review",
                actor_user_id=MULTI_SALES.trusted_new_customer_actor(request)[0],
                category_review_hash=gate["review_hash"],
                category_confirmation=CPS.REQUIRED_CONFIRMATION,
                category_note="用户点击「加入客户池」；系统自动核查企业身份、类别证据、官网联系人及重复档案。"
                              "仅用于建客户档案，不代表确认具体牌号采购，也不授权自动外联。",
            )
            conn.commit()
            return {**result,"already_in_pool": False,
                    "outbound_authorized": False}
        except PPS.PromotionError as exc:
            conn.rollback()
            raise HTTPException(409,str(exc))
    finally:
        conn.close()


@router.post("/prospects/{candidate_id}/promote-category")
def promote_category(candidate_id: str, payload: CategoryPromoteIn, request: Request = None):
    """Human-only and never creates or dispatches an outbox item."""
    conn = get_conn()
    try:
        try:
            result = PPS.promote_candidate(
                conn, candidate_id, actor="human_category_review",
                actor_user_id=MULTI_SALES.trusted_new_customer_actor(request)[0],
                category_review_hash=payload.review_hash,
                category_confirmation=payload.confirmation,
                category_note=payload.review_note,
            )
            conn.commit()
            # A signed human approval is committed before preparing the
            # first-touch approval draft. A transient draft failure cannot
            # undo a real CRM promotion or accidentally double-promote.
            try:
                import category_first_touch_service as CATEGORY_FIRST_TOUCH
                draft=CATEGORY_FIRST_TOUCH.prepare_once(candidate_id)
            except Exception as exc:
                draft={"ok":False,"blocked":"draft_preparation_retryable",
                       "detail":str(exc)[:200]}
            return {**result,"first_touch_draft":draft,"outbound_authorized":False}
        except PPS.PromotionError as exc:
            conn.rollback()
            raise HTTPException(409, str(exc))
    finally:
        conn.close()


@router.get("/prospects/{candidate_id}/promotion-guard")
def get_promotion_guard(candidate_id: str):
    conn = get_conn()
    try:
        try:
            return PPS.promotion_guard(conn, candidate_id)
        except PPS.PromotionError as exc:
            raise HTTPException(404, str(exc))
    finally:
        conn.close()


class HunterDiscoverIn(BaseModel):
    query: str = ""
    country: str | None = None
    countries: list[str] | None = None
    industry: str | None = None
    limit: int = 25
    product_codes: list[str] | None = None


class HunterDomainSearchIn(BaseModel):
    domain: str
    customer_id: str | None = None
    candidate_id: str | None = None
    limit: int = 10


@router.get("/discovery/hunter/quota")
def get_hunter_quota(refresh: bool = False):
    import hunter_discover_ai_service as HDAI
    conn = get_conn()
    try:
        return HDAI.quota_snapshot(conn, force_refresh=bool(refresh))
    finally:
        conn.close()


@router.post("/discovery/hunter/discover")
def run_hunter_discover(payload: HunterDiscoverIn):
    import hunter_discover_ai_service as HDAI
    conn = get_conn()
    try:
        try:
            return HDAI.run_discover_ai(
                conn,
                query=payload.query,
                country=payload.country,
                countries=payload.countries,
                industry=payload.industry,
                limit=payload.limit,
                product_codes=payload.product_codes,
            )
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            conn.rollback()
            raise HTTPException(502, str(exc))
    finally:
        conn.close()


@router.post("/discovery/hunter/domain-search")
def run_hunter_domain_search(payload: HunterDomainSearchIn):
    import hunter_discover_ai_service as HDAI
    conn = get_conn()
    try:
        try:
            return HDAI.enrich_domain_contacts(
                conn,
                domain=payload.domain,
                customer_id=payload.customer_id,
                candidate_id=payload.candidate_id,
                limit=payload.limit,
            )
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            conn.rollback()
            raise HTTPException(502, str(exc))
    finally:
        conn.close()


class GoogleMapsRunIn(BaseModel):
    country: str | None = None
    max_new: int | None = None
    verify_websites: bool = True


class GoogleMapsToggleIn(BaseModel):
    paused: bool


@router.get("/discovery/google-maps/status")
def get_google_maps_independent_status():
    import lanjing_maps_acquisition_worker as LM_WORKER
    conn = get_conn()
    try:
        return LM_WORKER.status(conn)
    finally:
        conn.close()


@router.post("/discovery/google-maps/run-once")
def run_google_maps_independent_once(payload: GoogleMapsRunIn | None = None):
    import lanjing_maps_acquisition_worker as LM_WORKER
    body = payload or GoogleMapsRunIn()
    conn = get_conn()
    try:
        try:
            return LM_WORKER.run_once(
                conn,
                country=body.country,
                max_new=body.max_new,
                verify_websites=body.verify_websites,
                respect_pause=False,
            )
        except ValueError as exc:
            conn.rollback()
            raise HTTPException(400, str(exc))
        except RuntimeError as exc:
            conn.rollback()
            raise HTTPException(502, str(exc))
    finally:
        conn.close()


@router.post("/discovery/google-maps/toggle")
def toggle_google_maps_independent_worker(payload: GoogleMapsToggleIn):
    import lanjing_maps_acquisition_worker as LM_WORKER
    conn = get_conn()
    try:
        return LM_WORKER.set_paused(conn, payload.paused)
    finally:
        conn.close()


@router.get("/discovery/promotions/ledger")
def get_discovery_promotion_ledger(
    order: str = "desc",
    origin_channel: str | None = None,
    country: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
    limit: int = 100,
    offset: int = 0,
):
    import prospect_promotion_ledger_service as PROMO_LEDGER
    conn = get_conn()
    try:
        return PROMO_LEDGER.query_promotion_ledger(
            conn,
            order=order,
            origin_channel=origin_channel,
            country=country,
            date_from=date_from,
            date_to=date_to,
            q=q,
            limit=limit,
            offset=offset,
        )
    finally:
        conn.close()


@router.get("/discovery/promotions/stats")
def get_discovery_promotion_stats(
    country: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    import prospect_promotion_ledger_service as PROMO_LEDGER
    conn = get_conn()
    try:
        res = PROMO_LEDGER.query_promotion_ledger(
            conn,
            order="desc",
            country=country,
            date_from=date_from,
            date_to=date_to,
            limit=1,
            offset=0,
        )
        return {
            "version": res["version"],
            "total": res["total"],
            "summary": res["summary"],
        }
    finally:
        conn.close()


@router.get("/discovery/research-quality/scorecard")
def get_research_quality_scorecard(days: int = 7):
    import research_quality_monitor_service as RQ_MON
    conn = get_conn()
    try:
        return RQ_MON.compute_scorecard(conn, days=days)
    finally:
        conn.close()


@router.get("/discovery/research-quality/audit-sample")
def get_research_quality_audit_sample(days: int = 7, per_bucket: int = 5):
    import research_quality_monitor_service as RQ_MON
    conn = get_conn()
    try:
        return RQ_MON.build_weekly_audit_sample(conn, days=days, per_bucket=per_bucket)
    finally:
        conn.close()
