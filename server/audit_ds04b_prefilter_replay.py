"""DS-04B low-cost Buyer ICP prefilter replay.

Replays only the enabled Source acquisition rows and evaluates the new
prefilter. It does not run full website research, create prospects, promote,
or touch outbound queues.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlparse

from db import get_conn
import prospect_source_pilot as PILOT
import prospect_source_prefilter as PREF

OUT_PATH = Path(__file__).parent / "data" / "ds04b_prefilter_replay_20261006.json"
PRODUCT_SCOPE = ["AO-1010", "UV-531", "HALS-770", "BDP"]
COUNTRIES = ("India", "Vietnam", "Thailand")


def _host(url: str | None) -> str:
    host = (urlparse(str(url or "")).hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _known_candidate_domains(conn, model: dict) -> dict[str, set[str]]:
    by_source: dict[str, set[str]] = defaultdict(set)
    for run in model.get("runs") or []:
        for source in run.get("sources") or []:
            source_id = str(source.get("source_id") or "")
            for candidate_id in source.get("candidate_ids") or []:
                row = conn.execute(
                    "SELECT domain FROM prospect_candidates WHERE id=?", (candidate_id,)
                ).fetchone()
                if row and row["domain"]:
                    by_source[source_id].add(str(row["domain"]).lower())
    return by_source


def run() -> dict:
    conn = get_conn()
    try:
        old_model = PILOT.read_model(conn)
        old_by_source = {
            str(item.get("source_id") or ""): item
            for item in (old_model.get("aggregate") or [])
        }
        known_candidates = _known_candidate_domains(conn, old_model)

        rows_by_source: dict[str, list[dict]] = defaultdict(list)
        collection_stats: dict = {}
        for country in COUNTRIES:
            rows = []
            rows += PILOT.collect_enabled_source_results(
                conn,
                source_type="exhibition",
                country=country,
                product_codes=PRODUCT_SCOPE,
                stats=collection_stats,
            )
            rows += PILOT.collect_enabled_source_results(
                conn,
                source_type="association",
                country=country,
                product_codes=PRODUCT_SCOPE,
                stats=collection_stats,
            )
            for row in rows:
                rows_by_source[str(row.get("source_id") or "")].append(row)

        source_reports = []
        totals = Counter()
        false_negative_domains: list[str] = []

        for source_id in PILOT.DS04_SOURCE_IDS:
            old = old_by_source.get(source_id, {})
            rows = rows_by_source.get(source_id, [])
            decisions = []
            counts = Counter()
            pass_domains: set[str] = set()
            for row in rows:
                outcome = PREF.evaluate(
                    row,
                    target_country=str(row.get("country") or old.get("country") or ""),
                    product_codes=PRODUCT_SCOPE,
                )
                reason = str(outcome.get("reason_code") or "uncertain_pass")
                counts[reason] += 1
                if outcome.get("decision") == "pass":
                    counts["prefilter_pass"] += 1
                    pass_domains.add(_host(row.get("url")))
                else:
                    counts["prefilter_reject"] += 1
                decisions.append({
                    "company": row.get("source_company_name") or row.get("title"),
                    "domain": _host(row.get("url")),
                    "decision": outcome.get("decision"),
                    "reason_code": reason,
                    "confidence": outcome.get("confidence"),
                    "signals": outcome.get("signals") or [],
                    "text_sample": outcome.get("text_sample"),
                })

            known = sorted(known_candidates.get(source_id, set()))
            missed = [domain for domain in known if domain not in pass_domains]
            false_negative_domains.extend(missed)

            old_researched = int(old.get("researched") or 0)
            pass_count = int(counts.get("prefilter_pass") or 0)
            guaranteed_avoided = max(0, old_researched - pass_count)
            possible_avoided = min(old_researched, int(counts.get("prefilter_reject") or 0))

            report = {
                "source_id": source_id,
                "source_name": old.get("source_name"),
                "country": old.get("country"),
                "old_fetched": int(old.get("fetched") or 0),
                "old_resolved_domains": int(old.get("resolved_company_domains") or 0),
                "old_researched": old_researched,
                "old_candidate_created": int(old.get("candidate_created") or 0),
                "replay_resolved_domains": len(rows),
                "prefilter_pass": pass_count,
                "country_reject": int(counts.get("country_reject") or 0),
                "supplier_peer_reject": int(counts.get("supplier_peer_reject") or 0),
                "nonbuyer_reject": int(counts.get("nonbuyer_reject") or 0),
                "product_signal_reject": int(counts.get("product_signal_reject") or 0),
                "uncertain_pass": int(counts.get("uncertain_pass") or 0),
                "prefilter_reject": int(counts.get("prefilter_reject") or 0),
                "known_source_candidate_domains": known,
                "known_candidate_false_negatives": missed,
                "guaranteed_old_research_calls_avoidable": guaranteed_avoided,
                "possible_old_research_calls_avoidable": possible_avoided,
                "decisions": decisions,
            }
            source_reports.append(report)
            for key in (
                "old_fetched", "old_resolved_domains", "old_researched",
                "old_candidate_created", "replay_resolved_domains",
                "prefilter_pass", "country_reject", "supplier_peer_reject",
                "nonbuyer_reject", "product_signal_reject", "uncertain_pass",
                "prefilter_reject", "guaranteed_old_research_calls_avoidable",
                "possible_old_research_calls_avoidable",
            ):
                totals[key] += int(report[key])

        return {
            "version": "ds04b-prefilter-replay-v1",
            "product_scope": PRODUCT_SCOPE,
            "sources": source_reports,
            "summary": dict(totals),
            "known_candidate_false_negatives": sorted(set(false_negative_domains)),
            "safety": {
                "full_website_research": False,
                "creates_prospects": False,
                "creates_customers": False,
                "creates_outbox": False,
                "promotes": False,
                "uncertain_passes": True,
            },
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default=str(OUT_PATH))
    args = parser.parse_args()
    report = run()
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "summary": report["summary"],
        "known_candidate_false_negatives": report["known_candidate_false_negatives"],
        "sources": [
            {
                key: source[key] for key in (
                    "source_id", "replay_resolved_domains", "prefilter_pass",
                    "country_reject", "supplier_peer_reject", "nonbuyer_reject",
                    "product_signal_reject", "uncertain_pass",
                    "guaranteed_old_research_calls_avoidable",
                )
            }
            for source in report["sources"]
        ],
        "report": str(path),
    }, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
