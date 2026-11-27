"""DS-03A real-source compatibility audit.

Reads disabled/source-only registry rows and exercises the same bounded crawler
used by providers. It never creates prospects or enables sources. With
--update-health it updates only Source Registry health/audit metadata.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from db import get_conn, now_str
import prospect_public_source_crawler as C

OUT_PATH = Path(__file__).parent / "data" / "ds03a_source_compatibility_20261005.json"

_META = {
    "exhibition": ("exhibition_directory", "exhibition_directory"),
    "association": ("association_directory", "association_directory"),
    "public_directory": ("public_directory", "public_directory"),
}


def _status(item: dict, diagnostics: dict, rows: list[dict]) -> tuple[str, str]:
    if rows:
        return "compatible", "healthy"
    if diagnostics.get("directory_pages_succeeded", 0) == 0:
        return "fetch_failed", "blocked"
    if item.get("access_mode") == "js_heavy":
        return "unsupported_js_heavy", "partial"
    if diagnostics.get("internal_profiles_fetched", 0):
        return "profiles_without_external_company_site", "partial"
    return "no_extractable_company_site", "partial"


def audit_one(item: dict) -> dict:
    provider_id, source_type = _META[item["source_type"]]
    result = C.crawl(
        directory_urls=[item["entry_url"]],
        country=item.get("country") or "",
        product_codes=[],
        provider_id=provider_id,
        source_type=source_type,
        limit=5,
    )
    rows = result["rows"]
    diagnostics = result["diagnostics"]
    status, health = _status(item, diagnostics, rows)
    return {
        "id": item["id"],
        "source_name": item["source_name"],
        "source_type": item["source_type"],
        "country": item.get("country"),
        "access_mode": item.get("access_mode"),
        "entry_url": item["entry_url"],
        "compatibility_status": status,
        "recommended_health": health,
        "extracted_count": len(rows),
        "domains": diagnostics.get("candidate_domains") or [],
        "paths": [
            {
                "domain": C._host(row["url"]),
                "path": row.get("discovery_path"),
                "profile_url": row.get("profile_url"),
            }
            for row in rows
        ],
        "diagnostics": diagnostics,
    }


def _update_health(conn, report: dict, audited_at: str) -> None:
    row = conn.execute(
        "SELECT notes FROM discovery_source_registry WHERE id=?", (report["id"],)
    ).fetchone()
    try:
        notes = json.loads((row["notes"] if row else "") or "{}")
    except (TypeError, json.JSONDecodeError):
        notes = {"legacy_notes": (row["notes"] if row else "")}
    notes["ds03a_compatibility"] = {
        "audited_at": audited_at,
        "status": report["compatibility_status"],
        "extracted_count": report["extracted_count"],
        "domains": report["domains"],
        "diagnostics": {
            key: value for key, value in report["diagnostics"].items()
            if key != "errors"
        },
    }
    errors = report["diagnostics"].get("errors") or []
    last_error = None if report["recommended_health"] == "healthy" else (
        (errors[0].get("error") if errors else report["compatibility_status"])
    )
    conn.execute(
        """UPDATE discovery_source_registry
           SET crawl_health=?,last_checked_at=?,
               last_success_at=CASE WHEN ?='healthy' THEN ? ELSE NULL END,
               last_error=?,notes=?,updated_at=?
           WHERE id=?""",
        (
            report["recommended_health"], audited_at,
            report["recommended_health"], audited_at,
            last_error,
            json.dumps(notes, ensure_ascii=False, sort_keys=True),
            audited_at, report["id"],
        ),
    )


def run(*, update_health: bool = False) -> dict:
    conn = get_conn()
    audited_at = now_str()
    try:
        rows = [
            dict(row) for row in conn.execute(
                """SELECT * FROM discovery_source_registry
                   WHERE source_type IN ('exhibition','association','public_directory')
                   ORDER BY country,source_type,id"""
            )
        ]
        reports = [audit_one(item) for item in rows]
        if update_health:
            for report in reports:
                _update_health(conn, report, audited_at)
            conn.commit()
        summary = {
            "total": len(reports),
            "compatible": sum(r["compatibility_status"] == "compatible" for r in reports),
            "partial_or_unsupported": sum(r["recommended_health"] == "partial" for r in reports),
            "blocked": sum(r["recommended_health"] == "blocked" for r in reports),
            "extracted_domains": sum(r["extracted_count"] for r in reports),
            "enabled_after_audit": int(conn.execute(
                "SELECT COUNT(*) FROM discovery_source_registry WHERE is_enabled=1"
            ).fetchone()[0]),
        }
        return {
            "version": "ds03a-compatibility-v1",
            "audited_at": audited_at,
            "updated_health": bool(update_health),
            "summary": summary,
            "sources": reports,
            "safety": {
                "creates_prospects": False,
                "enables_sources": False,
                "changes_discovery_provider_config": False,
                "creates_outbox": False,
                "max_internal_profile_hops": 1,
            },
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--update-health", action="store_true")
    parser.add_argument("--output", default=str(OUT_PATH))
    args = parser.parse_args()
    report = run(update_health=args.update_health)
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, sort_keys=True))
    for item in report["sources"]:
        print(
            item["id"], item["compatibility_status"],
            item["extracted_count"], ",".join(item["domains"])
        )
    print("report", path)


if __name__ == "__main__":
    main()
