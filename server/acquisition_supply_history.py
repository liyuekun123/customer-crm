"""SLO-06 persistent Supply history and rolling seven-day read model.

The writer records only state already produced by SLO-01..05. It does not start
Discovery/Research, alter quality gates, create customers/outbox rows, or send.
The 7-day view never backfills synthetic history: only actually observed days are
included, and attainment remains provisional until seven daily rows exist.
"""
from __future__ import annotations

import datetime
import hashlib
import json
from typing import Any

from db import now_str
import acquisition_supply_slo as SLO
import acquisition_supply_controller as SUPPLY_CONTROLLER
import daily_acquisition_service as DAILY_ACQ


VERSION = "acquisition-supply-history-v1"
PHASE = "SLO-06"
WINDOW_DAYS = 7
DISCOVERY_REQUIRED_DAYS = 6
RESEARCH_REQUIRED_DAYS = 6
BUYER_ICP_TARGET = 15
DEVELOPMENT_READY_TARGET = 5
AUTO_RECOVERY_TARGET = 0.90
INCIDENT_EVENT_TYPES = {"entered_deficit", "alert_p1", "alert_p2"}


def _json(raw: Any, default):
    try:
        value = json.loads(raw or "")
        return value if isinstance(value, type(default)) else default
    except (TypeError, json.JSONDecodeError):
        return default


def _event_id(business_date: str, event_type: str, key: str) -> str:
    raw = f"{business_date}|{event_type}|{key}"
    return "ASE-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _insert_event_once(
    conn,
    *,
    business_date: str,
    event_type: str,
    key: str,
    state_before: str | None = None,
    state_after: str | None = None,
    lane: str | None = None,
    source_id: str | None = None,
    reason: str | None = None,
    payload: dict | None = None,
    created_at: str | None = None,
) -> bool:
    event_id = _event_id(business_date, event_type, key)
    cur = conn.execute(
        """INSERT INTO acquisition_supply_events(
           id,business_date,event_type,state_before,state_after,lane,source_id,
           reason,payload_json,created_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO NOTHING""",
        (
            event_id,
            business_date,
            event_type,
            state_before,
            state_after,
            lane,
            source_id,
            reason,
            json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
            created_at or now_str(),
        ),
    )
    return bool(cur.rowcount)


def _policy_payload(supply: dict) -> dict:
    return {
        "supply": supply.get("policy") or {},
        "daily_acquisition_targets": (supply.get("targets") or {}).get("daily_acquisition") or {},
        "quality_supply_targets": (supply.get("targets") or {}).get("quality_supply") or {},
    }


def _alert_level(alerts: dict | None) -> str | None:
    counts = (alerts or {}).get("counts") or {}
    if int(counts.get("P1") or 0) > 0:
        return "P1"
    if int(counts.get("P2") or 0) > 0:
        return "P2"
    return None


def _current_episode_human_requirement(conn, business_date: str) -> bool:
    """Whether the active deficit episode ever raised a requires-human alert."""
    start = conn.execute(
        """SELECT business_date,created_at FROM acquisition_supply_events
           WHERE event_type='entered_deficit' AND business_date<=?
           ORDER BY business_date DESC,created_at DESC,id DESC LIMIT 1""",
        (business_date,),
    ).fetchone()
    if not start:
        return False
    rows = conn.execute(
        """SELECT payload_json FROM acquisition_supply_events
           WHERE event_type IN ('alert_p1','alert_p2')
             AND business_date<=?
             AND (
               business_date>?
               OR (business_date=? AND COALESCE(created_at,'')>=COALESCE(?,''))
             )
           ORDER BY business_date,created_at,id""",
        (
            business_date,
            start["business_date"],
            start["business_date"],
            start["created_at"],
        ),
    ).fetchall()
    return any(bool(_json(row["payload_json"], {}).get("requires_human")) for row in rows)


def capture(
    conn,
    *,
    runtime: dict[str, Any] | None = None,
    supply_snapshot: dict[str, Any] | None = None,
    recovery_plan: dict[str, Any] | None = None,
    alerts: dict[str, Any] | None = None,
    daily_result: dict[str, Any] | None = None,
    as_of: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Persist one idempotent observation of the existing Supply controller."""
    if supply_snapshot is None:
        daily = DAILY_ACQ.preview(conn, runtime=runtime, as_of=as_of)
        supply_snapshot = SLO.snapshot(
            conn, runtime=runtime, as_of=as_of, daily_snapshot=daily
        )
    if recovery_plan is None:
        recovery_plan = SUPPLY_CONTROLLER.plan(
            conn, runtime=runtime, as_of=as_of, supply_snapshot=supply_snapshot
        )

    business_date = str(supply_snapshot.get("business_date") or "")
    if not business_date:
        raise ValueError("supply snapshot missing business_date")
    stamp = now_str()
    existing_today = conn.execute(
        "SELECT * FROM acquisition_supply_daily WHERE business_date=?",
        (business_date,),
    ).fetchone()
    existing_today = dict(existing_today) if existing_today else None
    transition_previous = existing_today
    if transition_previous is None:
        prior = conn.execute(
            """SELECT * FROM acquisition_supply_daily
               WHERE business_date<?
               ORDER BY business_date DESC LIMIT 1""",
            (business_date,),
        ).fetchone()
        transition_previous = dict(prior) if prior else None
    before_state = str((transition_previous or {}).get("state") or "") or None
    state = str(supply_snapshot.get("state") or "") or "UNKNOWN"
    inserted_events = 0

    # State incidents are observed transitions only. The first observation of a
    # deficit/degraded state is a real incident; no synthetic prior state is made up.
    if state in {"DEFICIT", "DEGRADED"} and before_state != state:
        inserted_events += int(_insert_event_once(
            conn,
            business_date=business_date,
            event_type="entered_deficit",
            key=f"{before_state or 'first'}>{state}:{stamp}",
            state_before=before_state,
            state_after=state,
            lane=str(recovery_plan.get("recommended_lane") or "") or None,
            reason=str(supply_snapshot.get("state_reason") or "") or None,
            payload={"primary_deficit": supply_snapshot.get("primary_deficit")},
            created_at=stamp,
        ))
    elif before_state in {"DEFICIT", "DEGRADED"} and state not in {"DEFICIT", "DEGRADED"}:
        human_required = _current_episode_human_requirement(conn, business_date)
        inserted_events += int(_insert_event_once(
            conn,
            business_date=business_date,
            event_type="recovered",
            key=f"{before_state}>{state}:{stamp}",
            state_before=before_state,
            state_after=state,
            lane=str(recovery_plan.get("recommended_lane") or "") or None,
            reason="supply_state_recovered",
            payload={
                "without_human_required": not human_required,
                "measurement": "human-required signal, not proof of user action",
            },
            created_at=stamp,
        ))

    if (supply_snapshot.get("checkpoint") or {}).get("final_checkpoint_reached"):
        lagging = list((supply_snapshot.get("forecast") or {}).get("lagging") or [])
        projected = list((supply_snapshot.get("forecast") or {}).get("projected_miss") or [])
        if lagging or projected or state in {"DEFICIT", "DEGRADED"}:
            inserted_events += int(_insert_event_once(
                conn,
                business_date=business_date,
                event_type="checkpoint_miss",
                key="final",
                state_before=before_state,
                state_after=state,
                reason="final_checkpoint_target_miss",
                payload={"lagging": lagging, "projected_miss": projected},
                created_at=stamp,
            ))

    for issue in (alerts or {}).get("issues") or []:
        level = str(issue.get("level") or "").upper()
        if level not in {"P1", "P2"}:
            continue
        event_type = "alert_p1" if level == "P1" else "alert_p2"
        issue_key = str(issue.get("dedupe_key") or issue.get("code") or issue.get("kind") or level)
        inserted_events += int(_insert_event_once(
            conn,
            business_date=business_date,
            event_type=event_type,
            key=issue_key,
            state_before=before_state,
            state_after=state,
            lane=str(recovery_plan.get("recommended_lane") or "") or None,
            source_id=str((issue.get("details") or {}).get("source_id") or "") or None,
            reason=str(issue.get("code") or issue.get("kind") or "") or None,
            payload={
                "kind": issue.get("kind"),
                "requires_human": bool(issue.get("requires_human")),
                "iphone_push": bool(issue.get("iphone_push")),
                "auto_recovery": issue.get("auto_recovery"),
            },
            created_at=stamp,
        ))

    recovery = (alerts or {}).get("auto_recovery") or {}
    for action in recovery.get("actions") or []:
        action_name = str(action.get("action") or "unknown")
        source_id = str(action.get("source_id") or "") or None
        inserted_events += int(_insert_event_once(
            conn,
            business_date=business_date,
            event_type="recovery_action",
            key=f"{action_name}:{source_id or ''}",
            state_before=before_state,
            state_after=state,
            lane=str(recovery_plan.get("recommended_lane") or "") or None,
            source_id=source_id,
            reason=action_name,
            payload=action,
            created_at=stamp,
        ))

    action = str((daily_result or {}).get("action") or "") or None
    last_action = action or (existing_today or {}).get("last_action")
    last_action_at = stamp if action else (existing_today or {}).get("last_action_at")
    recovery_count = int(conn.execute(
        """SELECT COUNT(*) n FROM acquisition_supply_events
           WHERE business_date=? AND event_type='recovery_action'""",
        (business_date,),
    ).fetchone()["n"] or 0)

    conn.execute(
        """INSERT INTO acquisition_supply_daily(
           business_date,timezone,policy_json,metrics_json,inventory_json,deficits_json,
           forecast_json,state,primary_deficit,recovery_stage,last_action,
           last_action_at,recovery_count,alert_level,created_at,updated_at
           ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(business_date) DO UPDATE SET
             timezone=excluded.timezone,
             policy_json=excluded.policy_json,
             metrics_json=excluded.metrics_json,
             inventory_json=excluded.inventory_json,
             deficits_json=excluded.deficits_json,
             forecast_json=excluded.forecast_json,
             state=excluded.state,
             primary_deficit=excluded.primary_deficit,
             recovery_stage=excluded.recovery_stage,
             last_action=COALESCE(excluded.last_action,acquisition_supply_daily.last_action),
             last_action_at=COALESCE(excluded.last_action_at,acquisition_supply_daily.last_action_at),
             recovery_count=excluded.recovery_count,
             alert_level=excluded.alert_level,
             updated_at=excluded.updated_at""",
        (
            business_date,
            str(
                supply_snapshot.get("timezone")
                or (supply_snapshot.get("policy") or {}).get("timezone")
                or "Asia/Shanghai"
            ),
            json.dumps(_policy_payload(supply_snapshot), ensure_ascii=False, sort_keys=True),
            json.dumps(supply_snapshot.get("metrics") or {}, ensure_ascii=False, sort_keys=True),
            json.dumps(supply_snapshot.get("inventory") or {}, ensure_ascii=False, sort_keys=True),
            json.dumps(supply_snapshot.get("deficits") or {}, ensure_ascii=False, sort_keys=True),
            json.dumps(supply_snapshot.get("forecast") or {}, ensure_ascii=False, sort_keys=True),
            state,
            supply_snapshot.get("primary_deficit"),
            recovery_plan.get("recovery_stage"),
            last_action,
            last_action_at,
            recovery_count,
            _alert_level(alerts),
            (existing_today or {}).get("created_at") or stamp,
            stamp,
        ),
    )
    return {
        "version": VERSION,
        "phase": PHASE,
        "business_date": business_date,
        "state_before": before_state,
        "state_after": state,
        "events_inserted": inserted_events,
        "recovery_count": recovery_count,
        "writes_business_entities": False,
        "creates_outbox": False,
    }


def _empty_summary() -> dict[str, Any]:
    return {
        "version": VERSION,
        "phase": PHASE,
        "window_days": WINDOW_DAYS,
        "observed_days": 0,
        "coverage_complete": False,
        "history_start_date": None,
        "history_end_date": None,
        "discovery_slo": {"met_days": 0, "required_days": DISCOVERY_REQUIRED_DAYS, "observed_days": 0, "achieved": False},
        "research_slo": {"met_days": 0, "required_days": RESEARCH_REQUIRED_DAYS, "observed_days": 0, "achieved": False},
        "buyer_icp_supply": {"actual": 0, "target": BUYER_ICP_TARGET, "achieved": False},
        "development_ready": {"actual": 0, "target": DEVELOPMENT_READY_TARGET, "achieved": False},
        "auto_recovery": {"automatic": 0, "completed": 0, "rate": None, "target": AUTO_RECOVERY_TARGET, "available": False, "achieved": False},
        "supply_incident_count": 0,
        "human_required_incident_count": 0,
        "manual_intervention_count": 0,
        "manual_intervention_semantics": "counts incidents marked requires_human; does not infer that a user actually intervened",
        "days": [],
    }


def seven_day_summary(conn, *, through_date: str | None = None) -> dict[str, Any]:
    """Return only persisted history; never reconstruct or invent prior days."""
    out = _empty_summary()
    try:
        end_date = through_date
        if not end_date:
            latest = conn.execute(
                "SELECT MAX(business_date) d FROM acquisition_supply_daily"
            ).fetchone()
            end_date = str((latest or {})["d"] or "") if latest else ""
        if not end_date:
            out["available"] = True
            return out
        end_day = datetime.date.fromisoformat(str(end_date))
        start_date = (end_day - datetime.timedelta(days=WINDOW_DAYS - 1)).isoformat()
        rows = conn.execute(
            """SELECT * FROM acquisition_supply_daily
               WHERE business_date>=? AND business_date<=?
               ORDER BY business_date""",
            (start_date, end_day.isoformat()),
        ).fetchall()
    except Exception:
        out["available"] = False
        return out
    rows = [dict(row) for row in rows]
    if not rows:
        out["available"] = True
        return out

    discovery_met = research_met = buyer_total = development_total = 0
    day_rows = []
    for row in rows:
        policy = _json(row.get("policy_json"), {})
        metrics = _json(row.get("metrics_json"), {})
        forecast = _json(row.get("forecast_json"), {})
        daily_metrics = metrics.get("daily_acquisition") or {}
        quality = metrics.get("quality_supply") or {}
        targets = policy.get("daily_acquisition_targets") or {}
        discovered = int(daily_metrics.get("discovered") or 0)
        researched = int(daily_metrics.get("researched") or 0)
        discovered_target = int(targets.get("discovered") or 0)
        researched_target = int(targets.get("researched") or 0)
        inventory_satisfied = bool((((forecast.get("metrics") or {}).get("discovered") or {}).get("satisfied_by_inventory")))
        day_discovery_met = discovered >= discovered_target or inventory_satisfied
        day_research_met = researched >= researched_target
        discovery_met += int(day_discovery_met)
        research_met += int(day_research_met)
        buyer = int(quality.get("buyer_icp") or 0)
        development = int(quality.get("development_ready") or 0)
        buyer_total += buyer
        development_total += development
        day_rows.append({
            "business_date": row["business_date"],
            "state": row.get("state"),
            "discovered": discovered,
            "discovered_target": discovered_target,
            "discovery_met": day_discovery_met,
            "discovery_satisfied_by_inventory": inventory_satisfied,
            "researched": researched,
            "researched_target": researched_target,
            "research_met": day_research_met,
            "buyer_icp": buyer,
            "development_ready": development,
            "alert_level": row.get("alert_level"),
        })

    observed = len(rows)
    coverage_complete = observed >= WINDOW_DAYS
    start = rows[0]["business_date"]
    end = rows[-1]["business_date"]
    event_rows = conn.execute(
        """SELECT business_date,event_type,payload_json FROM acquisition_supply_events
           WHERE business_date>=? AND business_date<=?""",
        (start, end),
    ).fetchall()
    human_required = 0
    recovered = 0
    automatic = 0
    alert_incidents = 0
    alert_days = set()
    deficit_days = set()
    for event in event_rows:
        event_type = str(event["event_type"] or "")
        payload = _json(event["payload_json"], {})
        event_day = str(event["business_date"] or "")
        if event_type in {"alert_p1", "alert_p2"}:
            alert_incidents += 1
            alert_days.add(event_day)
        elif event_type == "entered_deficit":
            deficit_days.add(event_day)
        if event_type in {"alert_p1", "alert_p2"} and payload.get("requires_human"):
            human_required += 1
        if event_type == "recovered":
            recovered += 1
            automatic += int(bool(payload.get("without_human_required")))
    rate = round(automatic / recovered, 4) if recovered else None
    # One state transition and one alert may describe the same incident. Prefer
    # the durable alert as the incident identity; count a bare deficit transition
    # only on dates that had no Supply alert.
    incident_count = alert_incidents + len(deficit_days - alert_days)

    out.update({
        "available": True,
        "observed_days": observed,
        "coverage_complete": coverage_complete,
        "history_start_date": start,
        "history_end_date": end,
        "discovery_slo": {
            "met_days": discovery_met,
            "required_days": DISCOVERY_REQUIRED_DAYS,
            "observed_days": observed,
            "achieved": bool(coverage_complete and discovery_met >= DISCOVERY_REQUIRED_DAYS),
        },
        "research_slo": {
            "met_days": research_met,
            "required_days": RESEARCH_REQUIRED_DAYS,
            "observed_days": observed,
            "achieved": bool(coverage_complete and research_met >= RESEARCH_REQUIRED_DAYS),
        },
        "buyer_icp_supply": {
            "actual": buyer_total,
            "target": BUYER_ICP_TARGET,
            "achieved": bool(coverage_complete and buyer_total >= BUYER_ICP_TARGET),
        },
        "development_ready": {
            "actual": development_total,
            "target": DEVELOPMENT_READY_TARGET,
            "achieved": bool(coverage_complete and development_total >= DEVELOPMENT_READY_TARGET),
        },
        "auto_recovery": {
            "automatic": automatic,
            "completed": recovered,
            "rate": rate,
            "target": AUTO_RECOVERY_TARGET,
            "available": bool(recovered),
            "achieved": bool(coverage_complete and recovered and rate is not None and rate >= AUTO_RECOVERY_TARGET),
            "measurement": "recovered Supply incidents that never carried a requires_human signal",
        },
        "supply_incident_count": incident_count,
        "human_required_incident_count": human_required,
        "manual_intervention_count": human_required,
        "days": day_rows,
    })
    return out


def history_trend(
    conn,
    *,
    days: int = WINDOW_DAYS,
    through_date: str | None = None,
) -> dict[str, Any]:
    """Return persisted daily observations for trend/audit views only."""
    days = max(1, min(int(days or WINDOW_DAYS), 31))
    if through_date:
        end_day = datetime.date.fromisoformat(str(through_date))
    else:
        latest = conn.execute(
            "SELECT MAX(business_date) d FROM acquisition_supply_daily"
        ).fetchone()
        raw = str(latest["d"] or "") if latest else ""
        if not raw:
            return {
                "version": VERSION,
                "phase": PHASE,
                "days_requested": days,
                "observed_days": 0,
                "coverage_complete": False,
                "history_start_date": None,
                "history_end_date": None,
                "days": [],
            }
        end_day = datetime.date.fromisoformat(raw)
    start_day = end_day - datetime.timedelta(days=days - 1)
    rows = [
        dict(row)
        for row in conn.execute(
            """SELECT * FROM acquisition_supply_daily
               WHERE business_date>=? AND business_date<=?
               ORDER BY business_date""",
            (start_day.isoformat(), end_day.isoformat()),
        )
    ]
    payload = []
    for row in rows:
        policy = _json(row.get("policy_json"), {})
        metrics = _json(row.get("metrics_json"), {})
        forecast = _json(row.get("forecast_json"), {})
        daily = metrics.get("daily_acquisition") or {}
        quality = metrics.get("quality_supply") or {}
        targets = policy.get("daily_acquisition_targets") or {}
        discovered = int(daily.get("discovered") or 0)
        researched = int(daily.get("researched") or 0)
        discovered_target = int(targets.get("discovered") or 0)
        researched_target = int(targets.get("researched") or 0)
        inventory_satisfied = bool(
            (((forecast.get("metrics") or {}).get("discovered") or {}).get(
                "satisfied_by_inventory"
            ))
        )
        payload.append({
            "business_date": row["business_date"],
            "timezone": row.get("timezone") or "Asia/Shanghai",
            "state": row.get("state"),
            "primary_deficit": row.get("primary_deficit"),
            "recovery_stage": row.get("recovery_stage"),
            "last_action": row.get("last_action"),
            "last_action_at": row.get("last_action_at"),
            "recovery_count": int(row.get("recovery_count") or 0),
            "alert_level": row.get("alert_level"),
            "discovered": discovered,
            "discovered_target": discovered_target,
            "discovery_met": bool(
                discovered >= discovered_target or inventory_satisfied
            ),
            "discovery_satisfied_by_inventory": inventory_satisfied,
            "researched": researched,
            "researched_target": researched_target,
            "research_met": bool(researched >= researched_target),
            "buyer_icp": int(quality.get("buyer_icp") or 0),
            "application_ready": int(quality.get("application_ready") or 0),
            "development_ready": int(quality.get("development_ready") or 0),
            "purchase_verified": int(quality.get("purchase_verified") or 0),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        })
    return {
        "version": VERSION,
        "phase": PHASE,
        "days_requested": days,
        "observed_days": len(payload),
        "coverage_complete": len(payload) >= days,
        "history_start_date": payload[0]["business_date"] if payload else None,
        "history_end_date": payload[-1]["business_date"] if payload else None,
        "days": payload,
    }


def event_log(
    conn,
    *,
    business_date: str | None = None,
    days: int = WINDOW_DAYS,
    limit: int = 100,
) -> dict[str, Any]:
    """Return the durable Supply incident/recovery ledger without mutation."""
    days = max(1, min(int(days or WINDOW_DAYS), 31))
    limit = max(1, min(int(limit or 100), 500))
    if business_date:
        datetime.date.fromisoformat(str(business_date))
        where = "business_date=?"
        params: tuple[Any, ...] = (str(business_date),)
    else:
        latest = conn.execute(
            "SELECT MAX(business_date) d FROM acquisition_supply_events"
        ).fetchone()
        raw = str(latest["d"] or "") if latest else ""
        if not raw:
            return {
                "version": VERSION,
                "phase": PHASE,
                "business_date": None,
                "days": days,
                "count": 0,
                "events": [],
            }
        end_day = datetime.date.fromisoformat(raw)
        start_day = end_day - datetime.timedelta(days=days - 1)
        where = "business_date>=? AND business_date<=?"
        params = (start_day.isoformat(), end_day.isoformat())
    rows = conn.execute(
        f"""SELECT id,business_date,event_type,state_before,state_after,lane,
                   source_id,reason,payload_json,created_at
            FROM acquisition_supply_events
            WHERE {where}
            ORDER BY created_at DESC,id DESC LIMIT ?""",
        (*params, limit),
    ).fetchall()
    events = []
    for row in rows:
        item = dict(row)
        item["payload"] = _json(item.pop("payload_json", None), {})
        events.append(item)
    return {
        "version": VERSION,
        "phase": PHASE,
        "business_date": str(business_date) if business_date else None,
        "days": days,
        "count": len(events),
        "events": events,
    }
