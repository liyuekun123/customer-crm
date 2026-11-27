"""Acquisition Supply SLO-01..06 read model, recovery, alerts and history."""
from __future__ import annotations

from fastapi import APIRouter, Query

from db import get_conn
import acquisition_supply_slo as SUPPLY_SLO
import acquisition_supply_controller as SUPPLY_CONTROLLER
import daily_acquisition_service as DAILY_ACQ_STATE
import daily_acquisition_controller as DAILY_ACQ_CONTROLLER
import acquisition_supply_alert_service as SUPPLY_ALERTS
import acquisition_supply_history as SUPPLY_HISTORY
import acquisition_supply_trend as SUPPLY_TREND
import acquisition_supply_policy_gate as SUPPLY_POLICY_GATE
import acquisition_quality_transition as QUALITY_TRANSITION
import prospect_source_roi_observation as SOURCE_ROI_OBSERVATION
import worker_orchestrator_service as ORC

router = APIRouter(prefix="/api/acquisition", tags=["acquisition-supply"])


@router.get("/health-v3")
def acquisition_health_v3():
    import acquisition_health_v3 as HEALTH
    conn=get_conn()
    try:
        conn.execute("PRAGMA query_only=ON")
        runtime=ORC.status()
        daily=DAILY_ACQ_STATE.preview(conn,runtime=runtime)
        result=HEALTH.inspect(conn,daily=daily,runtime=runtime)
        result["push"]=HEALTH.push_evidence(conn)
        return result
    finally:conn.close()


@router.get("/supply-slo")
def acquisition_supply_slo():
    conn = get_conn()
    try:
        runtime = ORC.status()
        daily_snapshot = DAILY_ACQ_STATE.preview(conn, runtime=runtime)
        out = SUPPLY_SLO.snapshot(
            conn,
            runtime=runtime,
            daily_snapshot=daily_snapshot,
        )
        out["controller_phase"] = "SLO-09"
        out["recovery_plan"] = SUPPLY_CONTROLLER.plan(
            conn,
            runtime=runtime,
            supply_snapshot=out,
        )
        effective_overlay = DAILY_ACQ_CONTROLLER._effective_supply_lane(
            daily_snapshot,
            out["recovery_plan"],
        )
        out["recovery_execution"] = {
            "phase": "SLO-04",
            "enabled": bool(DAILY_ACQ_STATE.CONTROLLER_ENABLED and (out.get("policy") or {}).get("enabled", True)),
            "executor": "existing_daily_acquisition_controller",
            "new_worker_created": False,
            "one_lane_per_cycle": True,
            "existing_caps_preserved": True,
            "research_discovery_only_overlay": True,
            "auto_approve": False,
            "auto_schedule": False,
            "auto_send": False,
            "overlay": effective_overlay,
        }
        diagnostics = out.setdefault("diagnostics", {})
        diagnostics["recovery_planner_enabled"] = True
        diagnostics["recovery_planner_phase"] = "SLO-03"
        diagnostics["recovery_execution_enabled"] = bool(
            out["recovery_execution"]["enabled"]
        )
        diagnostics["recovery_execution_phase"] = "SLO-04"
        diagnostics["recovery_executor"] = "existing_daily_acquisition_controller"
        out["alerts"] = SUPPLY_ALERTS.preview(
            conn,
            runtime=runtime,
            supply_snapshot=out,
            recovery_plan=out["recovery_plan"],
            execution_overlay=effective_overlay,
        )
        diagnostics["alerts_enabled"] = True
        diagnostics["alerts_phase"] = "SLO-05"
        diagnostics["human_push_kinds"] = sorted(SUPPLY_ALERTS.PUSH_KINDS)
        out["history"] = SUPPLY_HISTORY.seven_day_summary(
            conn, through_date=out.get("business_date")
        )
        diagnostics["state_history_available"] = True
        diagnostics["state_history_phase"] = "SLO-06"
        diagnostics["history_writer"] = "existing_daily_acquisition_and_web_push_cycles"
        out["trend_review"] = SUPPLY_TREND.analyze(conn, through_date=out.get("business_date"))
        diagnostics["trend_review_available"] = True
        diagnostics["trend_review_phase"] = "SLO-07"
        diagnostics["trend_review_mode"] = "read_only"
        out["policy_gate"] = SUPPLY_POLICY_GATE.evaluate(conn, through_date=out.get("business_date"), trend_review=out["trend_review"])
        diagnostics["policy_gate_available"] = True
        diagnostics["policy_gate_phase"] = "SLO-08"
        diagnostics["policy_gate_mode"] = "human_decision_only"
        transition_total = conn.execute("SELECT COUNT(*) FROM prospect_quality_transitions").fetchone()[0]
        transition_entered = conn.execute("SELECT COUNT(*) FROM prospect_quality_transitions WHERE event_kind='entered'").fetchone()[0]
        out["quality_transition"] = {"phase":"SLO-09","total":int(transition_total or 0),"entered":int(transition_entered or 0),"mode":"transition" if transition_entered else "baseline_or_legacy"}
        diagnostics["quality_transition_phase"] = "SLO-09"
        out["source_roi_maturation"] = SOURCE_ROI_OBSERVATION.maturation_read_model(
            conn, days=30, through_date=out.get("business_date")
        )
        diagnostics["source_roi_observation_phase"] = "PRO-01/02"
        diagnostics["source_roi_observation_mode"] = "persistent_daily_observation"
        return out
    finally:
        conn.close()


@router.get("/supply-slo/history")
def acquisition_supply_history(
    days: int = Query(7, ge=1, le=31),
    through_date: str | None = None,
):
    conn = get_conn()
    try:
        return SUPPLY_HISTORY.history_trend(
            conn, days=days, through_date=through_date
        )
    finally:
        conn.close()


@router.get("/supply-slo/trend")
def acquisition_supply_trend(through_date: str | None = None):
    conn = get_conn()
    try:
        return SUPPLY_TREND.analyze(conn, through_date=through_date)
    finally:
        conn.close()


@router.get("/supply-slo/policy-gate")
def acquisition_supply_policy_gate(through_date: str | None = None):
    conn = get_conn()
    try:
        trend = SUPPLY_TREND.analyze(conn, through_date=through_date)
        return SUPPLY_POLICY_GATE.evaluate(conn, through_date=through_date, trend_review=trend)
    finally:
        conn.close()


@router.get("/supply-slo/events")
def acquisition_supply_events(
    date: str | None = None,
    days: int = Query(7, ge=1, le=31),
    limit: int = Query(100, ge=1, le=500),
):
    conn = get_conn()
    try:
        return SUPPLY_HISTORY.event_log(
            conn, business_date=date, days=days, limit=limit
        )
    finally:
        conn.close()


@router.get("/source-roi-maturation")
def source_roi_maturation(
    days: int = Query(30, ge=1, le=180),
    through_date: str | None = None,
):
    conn = get_conn()
    try:
        return SOURCE_ROI_OBSERVATION.maturation_read_model(
            conn, days=days, through_date=through_date
        )
    finally:
        conn.close()
