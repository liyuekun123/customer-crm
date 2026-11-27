"""Production Observation / Source ROI Maturation ledger.

The ledger persists cumulative, source-attributed observations. The first row
for a source is a baseline; it is never reported as new production for that day.
Subsequent day-over-day changes make Source maturation auditable without
backfilling synthetic history.
"""
from __future__ import annotations

import datetime
import json
from typing import Any

from db import now_str
import prospect_source_quality as QUALITY
import prospect_source_roi as ROI
import prospect_source_portfolio_acceptance as PORTFOLIO

VERSION = "source-roi-observation-v1"
PHASE = "PRO-01/02"
DEFAULT_DAYS = 30

METRICS = (
    "run_count",
    "discovered",
    "buyer_icp",
    "application_ready",
    "contactable",
    "qualified",
    "promoted",
    "contacted",
    "replied",
    "quoted",
    "won",
)


def _table_exists(conn) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_roi_daily'"
    ).fetchone())


def _date(value: str | None) -> str:
    raw = str(value or "").strip()
    if len(raw) >= 10:
        return raw[:10]
    return now_str()[:10]


def _blank_roi(source_id: str, source_name: str) -> dict:
    row = {
        "source_key": source_id,
        "source_label": source_name,
        "discovered": 0,
        "qualified": 0,
        "promoted": 0,
        "contacted": 0,
        "replied": 0,
        "quoted": 0,
        "won": 0,
    }
    row["maturity"] = ROI._source_maturity(row)
    return row


def _row_payload(source: dict, roi_row: dict) -> dict:
    sample = source.get("sample") or {}
    maturity = roi_row.get("maturity") or ROI._source_maturity(roi_row)
    return {
        "source_id": str(source.get("source_id") or ""),
        "source_name": str(source.get("source_name") or source.get("source_id") or ""),
        "portfolio_tier": str((source.get("portfolio_tier") or {}).get("tier") or ""),
        "acceptance_state": str((source.get("acceptance") or {}).get("state") or ""),
        "maturity_stage": str(maturity.get("stage") or "insufficient_data"),
        "run_count": int(sample.get("runs") or 0),
        "discovered": int(roi_row.get("discovered") or 0),
        "buyer_icp": int(sample.get("buyer_icp") or 0),
        "application_ready": int(sample.get("application_ready") or 0),
        "contactable": int(sample.get("contactable") or 0),
        "qualified": int(roi_row.get("qualified") or 0),
        "promoted": int(roi_row.get("promoted") or 0),
        "contacted": int(roi_row.get("contacted") or 0),
        "replied": int(roi_row.get("replied") or 0),
        "quoted": int(roi_row.get("quoted") or 0),
        "won": int(roi_row.get("won") or 0),
        "snapshot": {
            "maturity": maturity,
            "confidence": source.get("confidence") or {},
            "efficiency": source.get("efficiency") or {},
            "diagnostic": source.get("diagnostic") or {},
            "acceptance": source.get("acceptance") or {},
            "operational_health": source.get("operational_health") or {},
            "roi_rates": roi_row.get("rates") or {},
        },
    }


def capture(
    conn,
    *,
    business_date: str | None = None,
    observed_at: str | None = None,
    quality_model: dict | None = None,
    roi_model: dict | None = None,
    portfolio_model: dict | None = None,
) -> dict:
    if not _table_exists(conn):
        return {"version": VERSION, "phase": PHASE, "available": False, "sources": 0}

    stamp = str(observed_at or now_str())
    day = _date(business_date or stamp)
    quality = quality_model or QUALITY.build_dashboard(conn)
    roi = roi_model or ROI.calculate(conn)
    portfolio = portfolio_model or PORTFOLIO.calculate(
        conn, quality_model=quality, roi_model=roi
    )
    roi_map = {
        str(row.get("source_key") or ""): row
        for row in roi.get("primary_attribution") or []
    }

    inserted = 0
    updated = 0
    baselines = 0
    stages = {"insufficient_data": 0, "early_comparison": 0, "mature_roi": 0}
    items = []
    for source in portfolio.get("sources") or []:
        source_id = str(source.get("source_id") or "")
        if not source_id:
            continue
        source_name = str(source.get("source_name") or source_id)
        roi_row = roi_map.get(source_id) or _blank_roi(source_id, source_name)
        payload = _row_payload(source, roi_row)
        existing = conn.execute(
            "SELECT is_baseline,created_at FROM source_roi_daily WHERE business_date=? AND source_id=?",
            (day, source_id),
        ).fetchone()
        if existing:
            is_baseline = int(existing["is_baseline"] or 0)
            created_at = existing["created_at"] or stamp
            updated += 1
        else:
            prior = conn.execute(
                "SELECT 1 FROM source_roi_daily WHERE source_id=? AND business_date<? LIMIT 1",
                (source_id, day),
            ).fetchone()
            is_baseline = 0 if prior else 1
            created_at = stamp
            inserted += 1
            baselines += is_baseline

        conn.execute(
            """INSERT INTO source_roi_daily(
               business_date,source_id,source_name,portfolio_tier,acceptance_state,
               maturity_stage,run_count,discovered,buyer_icp,application_ready,
               contactable,qualified,promoted,contacted,replied,quoted,won,
               is_baseline,snapshot_json,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(business_date,source_id) DO UPDATE SET
                 source_name=excluded.source_name,
                 portfolio_tier=excluded.portfolio_tier,
                 acceptance_state=excluded.acceptance_state,
                 maturity_stage=excluded.maturity_stage,
                 run_count=excluded.run_count,
                 discovered=excluded.discovered,
                 buyer_icp=excluded.buyer_icp,
                 application_ready=excluded.application_ready,
                 contactable=excluded.contactable,
                 qualified=excluded.qualified,
                 promoted=excluded.promoted,
                 contacted=excluded.contacted,
                 replied=excluded.replied,
                 quoted=excluded.quoted,
                 won=excluded.won,
                 snapshot_json=excluded.snapshot_json,
                 updated_at=excluded.updated_at""",
            (
                day, source_id, payload["source_name"], payload["portfolio_tier"],
                payload["acceptance_state"], payload["maturity_stage"],
                payload["run_count"], payload["discovered"], payload["buyer_icp"],
                payload["application_ready"], payload["contactable"], payload["qualified"],
                payload["promoted"], payload["contacted"], payload["replied"],
                payload["quoted"], payload["won"], is_baseline,
                json.dumps(payload["snapshot"], ensure_ascii=False, sort_keys=True),
                created_at, stamp,
            ),
        )
        stages[payload["maturity_stage"]] = stages.get(payload["maturity_stage"], 0) + 1
        items.append({
            "source_id": source_id,
            "source_name": payload["source_name"],
            "portfolio_tier": payload["portfolio_tier"],
            "maturity_stage": payload["maturity_stage"],
            "is_baseline": bool(is_baseline),
            **{key: payload[key] for key in METRICS},
        })

    return {
        "version": VERSION,
        "phase": PHASE,
        "available": True,
        "business_date": day,
        "observed_at": stamp,
        "sources": len(items),
        "inserted": inserted,
        "updated": updated,
        "baselines": baselines,
        "maturity": stages,
        "items": items,
        "safety": {
            "observation_only": True,
            "changes_source_allocation": False,
            "mutates_registry": False,
            "auto_enable_disable": False,
            "creates_customer": False,
            "creates_outbox": False,
            "auto_first_touch": False,
        },
    }


def _load_snapshot(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def maturation_read_model(
    conn,
    *,
    days: int = DEFAULT_DAYS,
    through_date: str | None = None,
) -> dict:
    if not _table_exists(conn):
        return {"version": VERSION, "phase": "PRO-02", "available": False, "sources": []}
    days = max(1, min(int(days or DEFAULT_DAYS), 180))
    through = _date(through_date)
    start = (
        datetime.date.fromisoformat(through) - datetime.timedelta(days=days - 1)
    ).isoformat()
    rows = [
        dict(row) for row in conn.execute(
            """SELECT * FROM source_roi_daily
               WHERE business_date BETWEEN ? AND ?
               ORDER BY source_id,business_date""",
            (start, through),
        )
    ]
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        row["snapshot"] = _load_snapshot(row.pop("snapshot_json", "{}"))
        grouped.setdefault(str(row["source_id"]), []).append(row)

    sources = []
    for source_id, observations in grouped.items():
        latest = observations[-1]
        previous = observations[-2] if len(observations) > 1 else None
        changes = {}
        for metric in METRICS:
            if previous is None:
                changes[metric] = None
            else:
                changes[metric] = int(latest.get(metric) or 0) - int(previous.get(metric) or 0)
        maturity = (latest.get("snapshot") or {}).get("maturity") or {}
        missing = list(maturity.get("missing_for_mature") or [])
        threshold_progress = {}
        for key, value in (maturity.get("mature_threshold") or {}).items():
            required = int((value or {}).get("required") or 0)
            actual = int((value or {}).get("actual") or 0)
            threshold_progress[key] = {
                "actual": actual,
                "required": required,
                "met": bool((value or {}).get("met")),
                "progress": round(min(1.0, actual / required), 4) if required else 1.0,
            }
        sources.append({
            "source_id": source_id,
            "source_name": latest.get("source_name"),
            "portfolio_tier": latest.get("portfolio_tier"),
            "acceptance_state": latest.get("acceptance_state"),
            "maturity_stage": latest.get("maturity_stage"),
            "observed_days": len(observations),
            "first_observed_date": observations[0].get("business_date"),
            "latest_observed_date": latest.get("business_date"),
            "latest": {key: latest.get(key) for key in METRICS},
            "change_from_previous_observed_day": changes,
            "baseline_only": len(observations) == 1 and bool(latest.get("is_baseline")),
            "missing_for_mature": missing,
            "maturity_threshold_progress": threshold_progress,
            "mature": str(latest.get("maturity_stage") or "") == "mature_roi",
            "ds07_next_gate": (
                "outcome_stability"
                if str(latest.get("maturity_stage") or "") == "mature_roi"
                else "source_roi_maturity"
            ),
            "observations": [
                {
                    "business_date": row.get("business_date"),
                    "maturity_stage": row.get("maturity_stage"),
                    "portfolio_tier": row.get("portfolio_tier"),
                    "is_baseline": bool(row.get("is_baseline")),
                    **{key: row.get(key) for key in METRICS},
                }
                for row in observations
            ],
        })

    stage_order = {"mature_roi": 0, "early_comparison": 1, "insufficient_data": 2}
    sources.sort(key=lambda row: (
        stage_order.get(str(row.get("maturity_stage") or ""), 9),
        -int((row.get("latest") or {}).get("replied") or 0),
        -int((row.get("latest") or {}).get("promoted") or 0),
        -int((row.get("latest") or {}).get("buyer_icp") or 0),
        str(row.get("source_id") or ""),
    ))
    return {
        "version": VERSION,
        "phase": "PRO-02",
        "available": True,
        "window_days": days,
        "window_start": start,
        "window_end": through,
        "summary": {
            "observed_sources": len(sources),
            "mature_sources": sum(1 for x in sources if x["mature"]),
            "early_comparison_sources": sum(
                1 for x in sources if x["maturity_stage"] == "early_comparison"
            ),
            "insufficient_sources": sum(
                1 for x in sources if x["maturity_stage"] == "insufficient_data"
            ),
            "ds07_scaled_allocation_unlocked_by_observation": False,
        },
        "sources": sources,
        "definitions": {
            "first_observation": "baseline only; existing historical stock is not counted as new on the first observed day",
            "daily_change": "difference between cumulative observations on two distinct observed business days",
            "aggregation": "Snapshots are cumulative or rolling observations, never additive events; use latest per source. Differences may include attribution revisions; run_count is not an event ledger.",
            "mature_roi": "100 discovered / 30 qualified / 15 promoted / 1 real reply for the same primary Source",
            "ds07": "mature ROI only advances the Source to the existing outcome-stability gate; this ledger does not enable runtime allocation",
        },
        "safety": {
            "read_only": True,
            "changes_source_allocation": False,
            "auto_source_enable_disable": False,
        },
    }


def capture_background(*,business_date,observed_at=None):
    """Read expensive source models outside the short ledger write transaction.
    No snapshot upgrade while another CRM writer holds a WAL transaction.
    Rolling daily snapshots need not be recomputed every five minutes.
    """
    from db import get_conn
    stamp=str(observed_at or now_str())
    cutoff=(datetime.datetime.fromisoformat(stamp[:19])-datetime.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    def recent(c):
        row=c.execute("SELECT MAX(updated_at) FROM source_roi_daily WHERE business_date=?",(business_date,)).fetchone()
        return row[0] if row and row[0] and str(row[0])>cutoff else None
    def skipped(prior):
        return {"version":VERSION,"phase":PHASE,"available":True,"deferred":"rolling_snapshot_cooldown","last_observed_at":prior}
    reader=get_conn()
    try:
        reader.execute("PRAGMA query_only=ON")
        if not _table_exists(reader):return {"version":VERSION,"available":False,"reason":"ledger_unavailable"}
        reader.execute("BEGIN")
        prior=recent(reader)
        if prior:return skipped(prior)
        quality=QUALITY.build_dashboard(reader)
        roi=ROI.calculate(reader)
        portfolio=PORTFOLIO.calculate(reader,quality_model=quality,roi_model=roi)
    finally:reader.close()
    writer=get_conn()
    try:
        writer.execute("BEGIN IMMEDIATE")
        prior=recent(writer)
        if prior:
            writer.rollback();return skipped(prior)
        result=capture(writer,business_date=business_date,observed_at=stamp,
                       quality_model=quality,roi_model=roi,portfolio_model=portfolio)
        writer.commit()
        return result
    except Exception:
        writer.rollback();raise
    finally:writer.close()
