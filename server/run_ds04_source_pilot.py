"""Run one bounded DS-04 live pilot run per market and write a report."""
from __future__ import annotations
import argparse
import json
from pathlib import Path

from db import get_conn
import prospect_discovery_run_service as RUN
import prospect_source_pilot as PILOT

REPORT = Path(__file__).parent / "data" / "ds04_source_pilot_20261005.json"
PRODUCT_SCOPE = ["AO-1010", "UV-531", "HALS-770", "BDP"]
COUNTRY_LIMITS = {"India": 5, "Vietnam": 5, "Thailand": 10}


def _counts(conn) -> dict:
    return {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in (
            "prospect_candidates", "customers", "email_outbox",
            "whatsapp_outbox", "discovery_runs", "tasks",
        )
    }


def run_country(country: str) -> dict:
    conn = get_conn()
    try:
        created = RUN.create_run(
            conn,
            product_codes=PRODUCT_SCOPE,
            country=country,
            candidate_limit=COUNTRY_LIMITS[country],
            created_by="ds04_pilot",
            strategy_context={
                "source_pilot": {
                    "enabled": True,
                    "source_first": True,
                    "max_queries_total": 1,
                    "source_result_cap": PILOT.PILOT_SOURCE_RESULT_CAP,
                    "auto_first_touch": False,
                    "prefilter_version": PILOT.PREFILTER_VERSION,
                }
            },
        )
        result = RUN.execute_run(conn, created["id"])
        return {"created": created, "result": result}
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--country", choices=sorted(COUNTRY_LIMITS))
    parser.add_argument("--output", default=str(REPORT))
    args = parser.parse_args()

    conn = get_conn()
    try:
        before = _counts(conn)
    finally:
        conn.close()

    countries = [args.country] if args.country else list(COUNTRY_LIMITS)
    results = [run_country(country) for country in countries]

    conn = get_conn()
    try:
        after = _counts(conn)
        model = PILOT.read_model(conn)
    finally:
        conn.close()

    safety = {
        "customers_unchanged": after["customers"] == before["customers"],
        "email_outbox_unchanged": after["email_outbox"] == before["email_outbox"],
        "whatsapp_outbox_unchanged": after["whatsapp_outbox"] == before["whatsapp_outbox"],
        "tasks_unchanged": after["tasks"] == before["tasks"],
    }
    if not all(safety.values()):
        raise RuntimeError("DS-04 outbound/customer safety invariant failed: " + json.dumps(safety))
    payload = {
        "version": "ds04-live-pilot-v2",
        "prefilter_version": PILOT.PREFILTER_VERSION,
        "product_scope": PRODUCT_SCOPE,
        "before": before,
        "after": after,
        "safety": safety,
        "runs": results,
        "read_model": model,
    }
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "countries": countries,
        "safety": safety,
        "enabled_sources": model.get("enabled_source_ids"),
        "aggregate": model.get("aggregate"),
        "report": str(path),
    }, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
