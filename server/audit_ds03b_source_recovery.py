"""DS-03B explicit read-only compatibility recovery audit."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from db import get_conn, now_str
import prospect_source_identity_resolver as R

OUT_PATH = Path(__file__).parent / "data" / "ds03b_source_recovery_20261005.json"
TARGET_IDS = (
    "SRC-IN-ASSOC-GSPMA",
    "SRC-IN-EXPO-CWF",
    "SRC-IN-DIR-IPD-MASTERBATCH",
    "SRC-VN-EXPO-VIETNAMPLAS",
    "SRC-VN-ASSOC-VRA",
    "SRC-TH-ASSOC-THAIPACK",
    "SRC-TH-EXPO-PLASTICS-RUBBER",
)

BASELINE_READY_EXHIBITIONS = ("SRC-VN-EXPO-WIRECABLE",)
BASELINE_READY_ASSOCIATIONS = ("SRC-TH-ASSOC-TBIA",)


def _compact_resolution(result: dict) -> dict:
    return {
        "company_name": (result.get("identity") or {}).get("company_name"),
        "status": result.get("status"),
        "resolution": result.get("resolution"),
        "diagnostics": result.get("diagnostics"),
    }


def _update_notes(conn, report: dict, audited_at: str) -> None:
    row = conn.execute(
        "SELECT notes FROM discovery_source_registry WHERE id=?", (report["source_id"],)
    ).fetchone()
    try:
        notes = json.loads((row["notes"] if row else "") or "{}")
    except (TypeError, json.JSONDecodeError):
        notes = {"legacy_notes": (row["notes"] if row else "")}
    notes["ds03b_recovery"] = {
        "audited_at": audited_at,
        "status": report.get("status"),
        "pilot_ready": bool(report.get("pilot_ready")),
        "identity_count": len(report.get("identities") or []),
        "verified_count": int(report.get("verified_count") or 0),
        "verified_domains": [
            ((x.get("resolution") or {}).get("domain"))
            for x in (report.get("resolutions") or [])
            if x.get("status") == "verified"
        ],
    }
    conn.execute(
        """UPDATE discovery_source_registry
           SET last_checked_at=?,notes=?,updated_at=?
           WHERE id=?""",
        (
            audited_at,
            json.dumps(notes, ensure_ascii=False, sort_keys=True),
            audited_at, report["source_id"],
        ),
    )


def run(*, update_notes: bool = False) -> dict:
    conn = get_conn()
    audited_at = now_str()
    try:
        items = []
        for source_id in TARGET_IDS:
            row = conn.execute(
                "SELECT * FROM discovery_source_registry WHERE id=?", (source_id,)
            ).fetchone()
            if row:
                items.append(dict(row))
        reports = [R.recover_source(item, identity_limit=4) for item in items]
        if update_notes:
            for report in reports:
                _update_notes(conn, report, audited_at)
            conn.commit()
        ready_exhibitions = [
            r["source_id"] for r in reports
            if r.get("pilot_ready") and r.get("source_type") == "exhibition"
        ]
        ready_associations = [
            r["source_id"] for r in reports
            if r.get("pilot_ready") and r.get("source_type") == "association"
        ]
        combined_ready_exhibitions = list(dict.fromkeys([
            *BASELINE_READY_EXHIBITIONS, *ready_exhibitions,
        ]))
        combined_ready_associations = list(dict.fromkeys([
            *BASELINE_READY_ASSOCIATIONS, *ready_associations,
        ]))
        summary = {
            "total": len(reports),
            "recovery_compatible": sum(r.get("pilot_ready") for r in reports),
            "verified_domains": sum(int(r.get("verified_count") or 0) for r in reports),
            "recovered_ready_exhibitions": ready_exhibitions,
            "recovered_ready_associations": ready_associations,
            "combined_ready_exhibitions": combined_ready_exhibitions,
            "combined_ready_associations": combined_ready_associations,
            "ds04_gate_met": (
                len(combined_ready_exhibitions) >= 2
                and len(combined_ready_associations) >= 2
            ),
            "enabled_after_audit": int(conn.execute(
                "SELECT COUNT(*) FROM discovery_source_registry WHERE is_enabled=1"
            ).fetchone()[0]),
        }
        return {
            "version": "ds03b-recovery-v1",
            "audited_at": audited_at,
            "updated_notes": bool(update_notes),
            "summary": summary,
            "sources": [
                {
                    **{k:v for k,v in report.items() if k != "resolutions"},
                    "resolutions": [_compact_resolution(x) for x in report.get("resolutions") or []],
                }
                for report in reports
            ],
            "safety": {
                "creates_prospects": False,
                "creates_customers": False,
                "creates_outbox": False,
                "enables_sources": False,
                "changes_live_discovery": False,
            },
        }
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--update-notes", action="store_true")
    parser.add_argument("--output", default=str(OUT_PATH))
    args = parser.parse_args()
    report = run(update_notes=args.update_notes)
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, sort_keys=True))
    for source in report["sources"]:
        print(
            source["source_id"], source["status"],
            "identities", len(source.get("identities") or []),
            "verified", source.get("verified_count", 0),
            "pilot_ready", source.get("pilot_ready", False),
        )
        for resolution in source.get("resolutions") or []:
            if resolution.get("status") == "verified":
                r = resolution.get("resolution") or {}
                print("  VERIFIED", resolution.get("company_name"), r.get("domain"), r.get("score"))
    print("report", path)


if __name__ == "__main__":
    main()
