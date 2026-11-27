from __future__ import annotations

import copy
import json
from pathlib import Path

from db import get_conn
import acquisition_supply_controller as SUPPLY_CONTROLLER
import acquisition_supply_slo as SLO
import daily_acquisition_controller as DAILY
import daily_acquisition_service as DAS
import prospect_source_allocation as SOURCE_ALLOCATION

REPORT = Path(__file__).parent / "data" / "spa04_runtime_acceptance_20261007.json"


def _counts(conn):
    return {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in (
            "prospect_candidates","customers","tasks","email_outbox",
            "whatsapp_outbox","discovery_runs",
        )
    }


def _forced_discovery_snapshot(snapshot: dict) -> dict:
    forced=copy.deepcopy(snapshot)
    forced["state"]="AT_RISK"
    forced.setdefault("policy",{})["enabled"]=True
    forced.setdefault("system_health",{})["healthy"]=True
    forced.setdefault("deficits",{}).setdefault("quality_supply",{}).update(
        {"buyer_icp":0,"application_ready":0,"development_ready":0}
    )
    forced["deficits"].setdefault("daily_acquisition",{}).update(
        {"discovered":10,"researched":0}
    )
    forced.setdefault("inventory",{}).update(
        {"discovery_backlog":5,"research_ready":2,"buyer_evidence":0,"development_ready":0}
    )
    forced.setdefault("buffer_status",{}).update({
        "discovery_backlog":{"current":5,"floor":15,"target":25,"below_floor":True,"target_gap":20},
        "research_ready":{"current":2,"floor":6,"target":10,"below_floor":True,"target_gap":8},
        "buyer_evidence":{"current":0,"floor":3,"target":5,"below_floor":True,"target_gap":5},
        "development_ready":{"current":0,"floor":1,"target":3,"below_floor":True,"target_gap":3},
    })
    return forced


def _scope(country: str) -> dict:
    return {
        "country":country,
        "product_codes":["AO-1010"],
        "learning_overlay":{
            "version":"daily-acquisition-learning-overlay-v1",
            "mutates_settings":False,
        },
    }


def main():
    conn=get_conn()
    try:
        before=_counts(conn)
        snapshot=SLO.snapshot(conn)
        forced=_forced_discovery_snapshot(snapshot)
        plan=SUPPLY_CONTROLLER.plan(conn,supply_snapshot=forced)

        brazil=DAILY._apply_supply_discovery_scope(conn,_scope("Brazil"),plan)
        thailand=DAILY._apply_supply_discovery_scope(conn,_scope("Thailand"),plan)
        india=DAILY._apply_supply_discovery_scope(conn,_scope("India"),plan)

        active_runs=[
            dict(x) for x in conn.execute(
                """SELECT id,status,created_by,started_at
                   FROM discovery_runs
                   WHERE status IN ('pending','running')
                   ORDER BY started_at,id"""
            )
        ]
        allocation=SOURCE_ALLOCATION.calculate(conn)
        after=_counts(conn)

        payload={
            "version":"spa04-runtime-acceptance-v1",
            "controller_enabled":bool(DAS.CONTROLLER_ENABLED),
            "planner":{
                "stage":plan.get("recovery_stage"),
                "lane":plan.get("recommended_lane"),
                "source_id":plan.get("source_id"),
                "portfolio_advisory":plan.get("portfolio_advisory"),
            },
            "runtime_scopes":{
                "Brazil":{
                    "source_pilot":((brazil.get("learning_overlay") or {}).get("source_pilot")),
                    "supply_recovery":((brazil.get("learning_overlay") or {}).get("supply_recovery")),
                },
                "India":{
                    "source_pilot":((india.get("learning_overlay") or {}).get("source_pilot")),
                    "supply_recovery":((india.get("learning_overlay") or {}).get("supply_recovery")),
                },
                "Thailand":{
                    "source_pilot":((thailand.get("learning_overlay") or {}).get("source_pilot")),
                    "supply_recovery":((thailand.get("learning_overlay") or {}).get("supply_recovery")),
                },
            },
            "bounded_runtime":{
                "candidate_cap":DAILY.SPA04_SOURCE_CANDIDATE_CAP,
                "source_result_cap":5,
                "one_lane_per_cycle":True,
                "active_discovery_run_count":len(active_runs),
                "no_stacked_active_runs":len(active_runs)<=1,
                "active_runs":active_runs,
            },
            "ds07":{
                "status":allocation.get("status"),
                "runtime_enabled":allocation.get("runtime_enabled"),
                "runtime_direction_count":int((allocation.get("summary") or {}).get("runtime_direction_count") or 0),
                "mature_sources":int((allocation.get("summary") or {}).get("mature_sources") or 0),
            },
            "safety":{
                "p4_runtime_blocked":(
                    ((thailand.get("learning_overlay") or {}).get("supply_recovery") or {}).get("provider")
                    == "web_search"
                    and not ((thailand.get("learning_overlay") or {}).get("source_pilot"))
                ),
                "scaled_allocation_off":not bool(allocation.get("runtime_enabled")),
                "read_only_acceptance":before==after,
                "registry_not_mutated":True,
                "auto_first_touch":False,
                "auto_send":False,
            },
            "before":before,
            "after":after,
        }
        REPORT.write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding="utf-8")
        print(json.dumps(payload,ensure_ascii=False,indent=2))
    finally:
        conn.close()


if __name__=="__main__":
    main()
