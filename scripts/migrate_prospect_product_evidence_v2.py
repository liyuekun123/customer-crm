#!/usr/bin/env python3
"""Separate legacy candidate/category clues from concrete prospect product matches.

Legacy Discovery stored buyer-type/application clues (scores < 25) in
prospect_product_matches. V2 now treats only exact or same-category evidence
(strong/40 or medium/>=25) as a concrete product match.

This migration preserves old clues as prospect_evidence and removes them from
prospect_product_matches. It is dry-run by default; pass --apply to commit.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

import db  # noqa: E402
import prospect_discovery_service as PDS  # noqa: E402
import prospect_score_service as PSS  # noqa: E402


PROVENANCE = "migration:v2-product-evidence-separation"


def _insert_evidence(conn, evidence_gen, *, candidate_id: str, evidence_type: str,
                     source_title: str, source_url: str, raw_text: str,
                     metadata: dict) -> bool:
    existing = conn.execute(
        """SELECT id FROM prospect_evidence
           WHERE candidate_id=? AND evidence_type=? AND source_title=?
           LIMIT 1""",
        (candidate_id, evidence_type, source_title),
    ).fetchone()
    if existing:
        return False
    now = db.now_str()
    conn.execute(
        """INSERT INTO prospect_evidence
           (id,candidate_id,product_code,evidence_type,source_url,source_title,raw_text,
            confidence,metadata_json,provenance,observed_at,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            evidence_gen.next(), candidate_id, None, evidence_type, source_url,
            source_title, raw_text, 0.50, json.dumps(metadata, ensure_ascii=False),
            PROVENANCE, now, now,
        ),
    )
    return True


def migrate(conn, *, apply: bool = False) -> dict:
    rows = [
        dict(r) for r in conn.execute(
            """SELECT ppm.*,dp.category,pc.website,pc.email,pc.phone,pc.buyer_fit,
                      pc.country_validation_status,pc.total_score,pc.discovery_status
               FROM prospect_product_matches ppm
               JOIN prospect_candidates pc ON pc.id=ppm.candidate_id
               LEFT JOIN discovery_products dp ON dp.product_code=ppm.product_code
               WHERE ppm.match_score < 25
               ORDER BY ppm.candidate_id,ppm.match_score,ppm.product_code"""
        )
    ]
    affected = sorted({r["candidate_id"] for r in rows})
    evidence_gen = db.IdGen(conn, "prospect_evidence", "PEV")
    category_evidence = 0
    candidate_signal_evidence = 0

    by_candidate: dict[str, list[dict]] = {}
    for row in rows:
        by_candidate.setdefault(row["candidate_id"], []).append(row)

    conn.execute("BEGIN IMMEDIATE")
    try:
        for candidate_id, candidate_rows in by_candidate.items():
            website = str(candidate_rows[0].get("website") or "").strip()
            source_url = website or f"candidate://{candidate_id}"

            broad = [r for r in candidate_rows if int(r.get("match_score") or 0) <= 5]
            if broad:
                if _insert_evidence(
                    conn, evidence_gen,
                    candidate_id=candidate_id,
                    evidence_type="candidate_signal",
                    source_title="Legacy broad industry signal",
                    source_url=source_url,
                    raw_text="；".join(sorted({str(r.get("reason") or "") for r in broad if r.get("reason")})),
                    metadata={
                        "migration": PROVENANCE,
                        "prior_product_codes": sorted({r["product_code"] for r in broad}),
                        "prior_match_scores": sorted({int(r.get("match_score") or 0) for r in broad}),
                    },
                ):
                    candidate_signal_evidence += 1

            by_category: dict[str, list[dict]] = {}
            for row in candidate_rows:
                score = int(row.get("match_score") or 0)
                category = str(row.get("category") or "").strip()
                if 10 <= score < 25 and category:
                    by_category.setdefault(category, []).append(row)

            for category, category_rows in by_category.items():
                if _insert_evidence(
                    conn, evidence_gen,
                    candidate_id=candidate_id,
                    evidence_type="category_opportunity",
                    source_title=category,
                    source_url=source_url,
                    raw_text=(
                        f"历史 Discovery 证据仅支持 {category} 类别机会，"
                        "不足以证明所选具体牌号；已从具体产品匹配中迁出。"
                    ),
                    metadata={
                        "category": category,
                        "opportunity_type": "category_only",
                        "opportunity_score": 10,
                        "migration": PROVENANCE,
                        "prior_product_codes": sorted({r["product_code"] for r in category_rows}),
                        "prior_match_scores": sorted({int(r.get("match_score") or 0) for r in category_rows}),
                        "prior_reasons": sorted({str(r.get("reason") or "") for r in category_rows if r.get("reason")}),
                    },
                ):
                    category_evidence += 1

        if rows:
            conn.executemany(
                "DELETE FROM prospect_product_matches WHERE id=?",
                [(r["id"],) for r in rows],
            )

        priority_recalculated = 0
        for candidate_id in affected:
            PSS.recalculate(conn, candidate_id)
            candidate = conn.execute(
                """SELECT buyer_fit,country_validation_status,email,phone,total_score,discovery_status
                   FROM prospect_candidates WHERE id=?""",
                (candidate_id,),
            ).fetchone()
            if not candidate or candidate["discovery_status"] in {"rejected", "promoted_to_crm"}:
                continue
            matches = [
                dict(r) for r in conn.execute(
                    """SELECT match_type,match_score FROM prospect_product_matches
                       WHERE candidate_id=?""",
                    (candidate_id,),
                )
            ]
            priority = PDS.compute_review_priority(
                buyer_fit=candidate["buyer_fit"],
                matches=matches,
                country_validation_status=candidate["country_validation_status"],
                has_contact=bool(candidate["email"] or candidate["phone"]),
                total_score=int(candidate["total_score"] or 0),
            )
            conn.execute(
                """UPDATE prospect_candidates
                   SET review_priority=?,review_tier=?,review_priority_reason=?,updated_at=?
                   WHERE id=?""",
                (
                    priority["score"], priority["tier"], priority["reason"],
                    db.now_str(), candidate_id,
                ),
            )
            priority_recalculated += 1

        summary = {
            "legacy_product_matches": len(rows),
            "affected_candidates": len(affected),
            "category_opportunity_evidence_created": category_evidence,
            "candidate_signal_evidence_created": candidate_signal_evidence,
            "review_priority_recalculated": priority_recalculated,
            "remaining_specific_matches": conn.execute(
                "SELECT COUNT(*) FROM prospect_product_matches"
            ).fetchone()[0],
            "remaining_low_quality_matches": conn.execute(
                "SELECT COUNT(*) FROM prospect_product_matches WHERE match_score < 25"
            ).fetchone()[0],
            "applied": bool(apply),
        }
        if apply:
            conn.commit()
        else:
            conn.rollback()
        return summary
    except Exception:
        conn.rollback()
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--db",
        default=str(ROOT / "server" / "data" / "luoke_crm.db"),
        help="SQLite database path",
    )
    parser.add_argument("--apply", action="store_true", help="Commit the migration")
    args = parser.parse_args()
    conn = db.get_conn(args.db)
    try:
        print(json.dumps(migrate(conn, apply=args.apply), ensure_ascii=False, indent=2))
    finally:
        conn.close()


if __name__ == "__main__":
    main()
