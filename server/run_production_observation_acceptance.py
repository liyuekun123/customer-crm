from __future__ import annotations

import json
from pathlib import Path

from db import get_conn
import prospect_source_allocation as ALLOCATION
import prospect_source_roi_observation as OBS

REPORT = Path(__file__).parent / "data" / "production_observation_acceptance_20261007.json"


def _counts(conn):
    return {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in (
            "prospect_candidates","customers","tasks","email_outbox",
            "whatsapp_outbox","discovery_runs",
        )
    }


def main():
    conn=get_conn()
    try:
        before=_counts(conn)
        maturation=OBS.maturation_read_model(conn,days=30,through_date="2026-10-07")
        allocation=ALLOCATION.calculate(conn)
        after=_counts(conn)
        focus={}
        for row in maturation.get("sources") or []:
            if row.get("source_id") in {
                "SRC-BR-ASSOC-ABIPLAST",
                "SRC-IN-TRADE-PLEXCONCIL",
                "SRC-IT-ASSOC-UNIONPLAST",
            }:
                focus[row["source_id"]]={
                    "maturity_stage":row.get("maturity_stage"),
                    "portfolio_tier":row.get("portfolio_tier"),
                    "latest":row.get("latest"),
                    "missing_for_mature":row.get("missing_for_mature"),
                    "threshold_progress":row.get("maturity_threshold_progress"),
                    "ds07_next_gate":row.get("ds07_next_gate"),
                }
        payload={
            "version":"production-observation-acceptance-v1",
            "maturation_summary":maturation.get("summary"),
            "focus_sources":focus,
            "ds07":{
                "status":allocation.get("status"),
                "runtime_enabled":allocation.get("runtime_enabled"),
                "summary":allocation.get("summary"),
                "runtime_directions":allocation.get("runtime_directions"),
            },
            "safety":{
                "business_entities_unchanged":before==after,
                "observation_does_not_unlock_ds07":not bool(
                    (maturation.get("summary") or {}).get("ds07_scaled_allocation_unlocked_by_observation")
                ),
                "runtime_allocation_off":not bool(allocation.get("runtime_enabled")),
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
