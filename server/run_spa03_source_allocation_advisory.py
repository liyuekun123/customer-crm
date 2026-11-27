from __future__ import annotations

import copy
import json
from pathlib import Path

from db import get_conn
import acquisition_supply_controller as CONTROLLER
import acquisition_supply_slo as SLO
import prospect_source_allocation as ALLOCATION
import prospect_source_portfolio_acceptance as PORTFOLIO
import prospect_source_portfolio_advisory as ADVISORY

REPORT = Path(__file__).parent / "data" / "spa03_source_allocation_advisory_20261007.json"


def _counts(conn):
    return {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in (
            "prospect_candidates","customers","tasks","email_outbox",
            "whatsapp_outbox","discovery_runs",
        )
    }


def main():
    conn=get_conn()
    try:
        before=_counts(conn)
        snapshot=SLO.snapshot(conn)
        health=CONTROLLER.source_health(conn,snapshot)
        portfolio=PORTFOLIO.calculate(
            conn,supply_snapshot=snapshot,source_health_model=health,
        )
        advisory=ADVISORY.apply(health,portfolio)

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
        planner=CONTROLLER.plan(conn,supply_snapshot=forced)
        allocation=ALLOCATION.calculate(conn,portfolio=portfolio)
        after=_counts(conn)

        payload={
            "version":"spa03-source-allocation-advisory-v1",
            "portfolio_summary":portfolio.get("summary"),
            "selected_source_id":advisory.get("selected_source_id"),
            "ordered_source_ids":advisory.get("ordered_source_ids"),
            "skipped_source_ids":advisory.get("portfolio_skipped_source_ids"),
            "forced_recovery_plan":{
                "stage":planner.get("recovery_stage"),
                "lane":planner.get("recommended_lane"),
                "source_id":planner.get("source_id"),
                "portfolio_advisory":planner.get("portfolio_advisory"),
            },
            "ds07":{
                "status":allocation.get("status"),
                "runtime_enabled":allocation.get("runtime_enabled"),
                "summary":allocation.get("summary"),
                "portfolio_advisory":allocation.get("portfolio_advisory"),
            },
            "read_only":before==after,
            "before":before,
            "after":after,
        }
        REPORT.write_text(json.dumps(payload,ensure_ascii=False,indent=2),encoding="utf-8")
        print(json.dumps(payload,ensure_ascii=False,indent=2))
    finally:
        conn.close()


if __name__=="__main__":
    main()
