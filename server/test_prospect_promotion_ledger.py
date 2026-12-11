"""End-to-end tests for promotion origin-channel provenance and chronological ledger."""
from __future__ import annotations

import json
import sqlite3
import sys
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import db as DB
import prospect_discovery_settings as PSET
import prospect_promotion_service as PPS
import prospect_promotion_ledger_service as LEDGER


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    DB.init_db(conn)
    PSET.seed_defaults(conn)
    conn.commit()
    return conn


def _seed_promotable_candidate(
    conn,
    *,
    cand_id: str,
    run_id: str,
    created_by: str,
    company_name: str,
    domain: str,
    country: str,
    ev_type: str,
    ev_meta: dict,
    created_at: str,
):
    conn.execute(
        """INSERT INTO discovery_runs
           (id, product_scope, country_scope, created_by, status, started_at, completed_at)
           VALUES(?, '["AO-1010"]', ?, ?, 'completed', ?, ?)""",
        (run_id, json.dumps([country]), created_by, created_at, created_at),
    )
    conn.execute(
        """INSERT INTO prospect_candidates
           (id, discovery_run_id, company_name, normalized_name, country, target_country,
            country_validation_status, website, domain, company_type, buyer_fit,
            discovery_status, total_score, email, created_at, updated_at)
           VALUES(?, ?, ?, ?, ?, ?, 'confirmed', ?, ?, 'masterbatch', 'target_buyer',
                  'qualified', 82, ?, ?, ?)""",
        (
            cand_id,
            run_id,
            company_name,
            company_name.lower(),
            country,
            country,
            f"https://{domain}/",
            domain,
            f"purchasing@{domain}",
            created_at,
            created_at,
        ),
    )
    conn.execute(
        """INSERT INTO prospect_evidence
           (id, candidate_id, product_code, evidence_type, source_url, source_title,
            raw_text, confidence, metadata_json, provenance, observed_at, created_at)
           VALUES(?, ?, 'AO-1010', ?, ?, ?, ?, 0.85, ?, ?, ?, ?)""",
        (
            f"PEV-{cand_id}-1",
            cand_id,
            ev_type,
            f"https://{domain}/",
            company_name,
            f"{company_name} masterbatch and compounding manufacturer",
            json.dumps(ev_meta, ensure_ascii=False),
            created_by,
            created_at,
            created_at,
        ),
    )
    conn.execute(
        """INSERT INTO prospect_evidence
           (id, candidate_id, product_code, evidence_type, source_url, source_title,
            raw_text, confidence, metadata_json, provenance, observed_at, created_at)
           VALUES(?, ?, 'AO-1010', 'website_page', ?, ?, ?, 0.9, '{}', 'official_website', ?, ?)""",
        (
            f"PEV-{cand_id}-2",
            cand_id,
            f"https://{domain}/products",
            f"{company_name} Products",
            f"{company_name} produces PP/PE masterbatch and uses Antioxidant AO-1010 for polyolefin stabilization.",
            created_at,
            created_at,
        ),
    )
    conn.execute(
        """INSERT INTO prospect_product_matches
           (id, candidate_id, product_code, match_type, match_score, reason, evidence_count, created_at, updated_at)
           VALUES(?, ?, 'AO-1010', 'strong', 35, 'Official page mentions AO-1010', 1, ?, ?)""",
        (f"PM-{cand_id}", cand_id, created_at, created_at),
    )
    conn.execute(
        """INSERT INTO prospect_contacts
           (id, candidate_id, name, job_title, role_type, email, source_type,
            source_url, confidence, verification_status, is_primary, created_at, updated_at)
           VALUES(?, ?, 'Hans Buyer', 'Purchasing Manager', 'procurement', ?, 'official_website',
                  ?, 0.9, 'verified', 1, ?, ?)""",
        (
            f"PCON-{cand_id}",
            cand_id,
            f"purchasing@{domain}",
            f"https://{domain}/contact",
            created_at,
            created_at,
        ),
    )
    conn.commit()


class TestProspectPromotionLedger(unittest.TestCase):
    def test_promote_preserves_origin_channel_and_chronological_ledger_query(self):
        conn = _make_conn()
        try:
            _seed_promotable_candidate(
                conn,
                cand_id="PRO-GM1",
                run_id="DRN-GM1",
                created_by="google_maps_independent",
                company_name="Alpine Masterbatch GmbH",
                domain="alpine-mb.example",
                country="Germany",
                ev_type="google_maps_places",
                ev_meta={"source_id": "SRC-LANJING-MAPS-DE", "provider": "google_places_official", "query": "Masterbatch Hersteller Deutschland"},
                created_at="2026-12-10 09:00:00",
            )
            _seed_promotable_candidate(
                conn,
                cand_id="PRO-EX1",
                run_id="DRN-EX1",
                created_by="daily_acquisition",
                company_name="Milano Compounding Srl",
                domain="milano-cmp.example",
                country="Italy",
                ev_type="exhibition_directory",
                ev_meta={"source_id": "SRC-IT-EXPO-PLAST", "source_name": "PLAST Milan"},
                created_at="2026-12-11 10:00:00",
            )

            r1 = PPS.promote_candidate(conn, "PRO-GM1", override=True, override_reason="test gm promote", actor="tester")
            r2 = PPS.promote_candidate(conn, "PRO-EX1", override=True, override_reason="test expo promote", actor="tester")
            conn.commit()

            self.assertEqual(r1["origin"]["origin_channel"], "google_maps")
            self.assertEqual(r2["origin"]["origin_channel"], "exhibition")

            # Verify customers.source_primary remains 'Prospect Discovery' while sources carries structured origin
            c1 = dict(conn.execute("SELECT * FROM customers WHERE id=?", (r1["customer_id"],)).fetchone())
            self.assertEqual(c1["source_primary"], "Prospect Discovery")
            self.assertIn("Google Maps 独立采集 (google_maps)", c1["notes"])
            src_json = json.loads(c1["sources"])
            self.assertEqual(src_json[0]["origin_channel"], "google_maps")
            self.assertEqual(src_json[0]["source_id"], "SRC-LANJING-MAPS-DE")

            # Verify promotion event source preserves channel
            ev1 = dict(conn.execute("SELECT * FROM events WHERE id=?", (r1["event_id"],)).fetchone())
            self.assertEqual(ev1["source"], "Prospect Discovery / google_maps")

            # Verify immutable change_log ledger rows
            lrows = conn.execute(
                "SELECT * FROM change_log WHERE entity=? AND field=? ORDER BY id ASC",
                (LEDGER.LEDGER_ENTITY, LEDGER.LEDGER_FIELD),
            ).fetchall()
            self.assertEqual(len(lrows), 2)

            # Adjust promoted_at timestamps to test strict chronological ASC/DESC ordering
            conn.execute(
                "UPDATE change_log SET changed_at='2026-12-10 11:00:00', new_value=replace(new_value, ?, '2026-12-10 11:00:00') WHERE entity=? AND entity_id=?",
                (r1["promoted_at"], LEDGER.LEDGER_ENTITY, r1["customer_id"]),
            )
            conn.execute(
                "UPDATE change_log SET changed_at='2026-12-11 15:30:00', new_value=replace(new_value, ?, '2026-12-11 15:30:00') WHERE entity=? AND entity_id=?",
                (r2["promoted_at"], LEDGER.LEDGER_ENTITY, r2["customer_id"]),
            )
            conn.commit()

            desc = LEDGER.query_promotion_ledger(conn, order="desc")
            self.assertEqual(desc["total"], 2)
            self.assertEqual([x["origin_channel"] for x in desc["items"]], ["exhibition", "google_maps"])

            asc = LEDGER.query_promotion_ledger(conn, order="asc")
            self.assertEqual([x["origin_channel"] for x in asc["items"]], ["google_maps", "exhibition"])

            only_gm = LEDGER.query_promotion_ledger(conn, origin_channel="google_maps")
            self.assertEqual(only_gm["total"], 1)
            self.assertEqual(only_gm["items"][0]["customer_id"], r1["customer_id"])
            self.assertEqual(only_gm["summary"]["by_channel"][0]["origin_channel"], "google_maps")
            self.assertEqual(only_gm["summary"]["by_channel"][0]["promoted_count"], 1)

            # Shared employee view (Iris) sees all promoted provenance but redacts Alex's private CUS ID & send stats
            iris_view = LEDGER.query_promotion_ledger(conn, order="desc", redact_other_owner_id="usr_iris_other")
            self.assertTrue(iris_view["shared_redacted_view"])
            self.assertEqual(iris_view["total"], 2)
            self.assertEqual([x["origin_channel"] for x in iris_view["items"]], ["exhibition", "google_maps"])
            for it in iris_view["items"]:
                self.assertIsNone(it["customer_id"])
                self.assertIsNone(it["sent_emails"])
                self.assertIsNone(it["inbound_events"])
                self.assertFalse(it["owned_by_me"])
        finally:
            conn.close()

    def test_historical_backfill_is_idempotent_and_derives_association_and_web_search(self):
        conn = _make_conn()
        try:
            ts1 = "2026-11-20 08:00:00"
            ts2 = "2026-12-01 09:30:00"
            _seed_promotable_candidate(
                conn,
                cand_id="PRO-OLD-ASSOC",
                run_id="DRN-OLD-1",
                created_by="daily_acquisition",
                company_name="Old Assoc Plastics",
                domain="old-assoc.example",
                country="France",
                ev_type="association_directory",
                ev_meta={"source_id": "SRC-FR-ASSOC-POLYVIA"},
                created_at=ts1,
            )
            _seed_promotable_candidate(
                conn,
                cand_id="PRO-OLD-WEB",
                run_id="DRN-OLD-2",
                created_by="daily_acquisition",
                company_name="Old Web Polymer",
                domain="old-web.example",
                country="Germany",
                ev_type="web_search_result",
                ev_meta={"query": "masterbatch Germany"},
                created_at=ts2,
            )
            # Simulate legacy promoted customers created before the ledger existed
            conn.execute(
                """INSERT INTO customers
                   (id, name, domain, country, source_primary, source_ref, sources, score, created_at, updated_at)
                   VALUES('CUS-OLD-1', 'Old Assoc Plastics', 'old-assoc.example', 'France',
                          'Prospect Discovery', 'PRO-OLD-ASSOC', '[{"file":"Prospect Discovery","ref":"PRO-OLD-ASSOC"}]',
                          75, ?, ?)""",
                (ts1, ts1),
            )
            conn.execute(
                """INSERT INTO customers
                   (id, name, domain, country, source_primary, source_ref, sources, score, created_at, updated_at)
                   VALUES('CUS-OLD-2', 'Old Web Polymer', 'old-web.example', 'Germany',
                          'Prospect Discovery', 'PRO-OLD-WEB', '[{"file":"Prospect Discovery","ref":"PRO-OLD-WEB"}]',
                          80, ?, ?)""",
                (ts2, ts2),
            )
            conn.commit()

            b1 = LEDGER.backfill_historical_promotions(conn)
            self.assertEqual(b1["backfilled"], 2)
            self.assertEqual(b1["backfilled_by_channel"], {"association": 1, "web_search": 1})

            # Idempotent second pass inserts 0
            b2 = LEDGER.backfill_historical_promotions(conn)
            self.assertEqual(b2["backfilled"], 0)
            self.assertEqual(b2["already_present"], 2)

            q = LEDGER.query_promotion_ledger(conn, order="asc")
            self.assertEqual(q["total"], 2)
            self.assertEqual([x["customer_id"] for x in q["items"]], ["CUS-OLD-1", "CUS-OLD-2"])
            self.assertEqual([x["origin_channel"] for x in q["items"]], ["association", "web_search"])
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
