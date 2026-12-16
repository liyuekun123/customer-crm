"""Unit tests for research_quality_monitor_service (4-layer scorecard, alerts & weekly audit sample)."""
from __future__ import annotations

import json
import sqlite3
import unittest

import db as DB
import research_quality_monitor_service as RQ


def _make_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    DB.init_db(conn)
    return conn


class ResearchQualityMonitorTests(unittest.TestCase):
    def test_scorecard_four_layers_alerts_and_weekly_audit_sample(self):
        conn = _make_conn()
        try:
            as_of = "2026-12-16 12:00:00"
            cur_ts = "2026-12-15 10:00:00"
            prev_ts = "2026-12-05 10:00:00"

            # Seed 6 current-window candidates (4 google_maps with 2 pages each, 2 web_search with 0 pages)
            for i in range(4):
                cid = f"PRO-GM-{i}"
                conn.execute(
                    """INSERT INTO prospect_candidates
                       (id, company_name, country, website, domain, discovery_status, created_at, updated_at)
                       VALUES(?, ?, 'Germany', ?, ?, 'discovered', ?, ?)""",
                    (cid, f"Masterbatch GmbH {i}", f"https://mb{i}.example/", f"mb{i}.example", cur_ts, cur_ts),
                )
                conn.execute(
                    """INSERT INTO prospect_evidence(id, candidate_id, evidence_type, source_url, raw_text, observed_at, created_at)
                       VALUES(?, ?, 'google_maps_places', ?, 'maps', ?, ?)""",
                    (f"PEV-GM-{i}", cid, f"https://mb{i}.example/", cur_ts, cur_ts),
                )
                for pg in range(2):
                    conn.execute(
                        """INSERT INTO prospect_evidence(id, candidate_id, evidence_type, source_url, raw_text, observed_at, created_at)
                           VALUES(?, ?, 'website_page', ?, 'polyolefin masterbatch products', ?, ?)""",
                        (f"PEV-WP-{i}-{pg}", cid, f"https://mb{i}.example/p{pg}", cur_ts, cur_ts),
                    )
                conn.execute(
                    """INSERT INTO prospect_evidence(id, candidate_id, evidence_type, source_url, raw_text, observed_at, created_at)
                       VALUES(?, ?, 'provider_triage', ?, ?, ?, ?)""",
                    (f"PEV-PT-{i}", cid, f"https://mb{i}.example/", json.dumps({"decision": "relevant_buyer", "confidence": 0.88}), cur_ts, cur_ts),
                )
            for i in range(2):
                cid = f"PRO-WS-{i}"
                conn.execute(
                    """INSERT INTO prospect_candidates
                       (id, company_name, country, website, domain, discovery_status, created_at, updated_at)
                       VALUES(?, ?, 'Italy', ?, ?, 'discovered', ?, ?)""",
                    (cid, f"Machine Co {i}", f"http://ws{i}.example/", f"ws{i}.example", cur_ts, cur_ts),
                )
                conn.execute(
                    """INSERT INTO prospect_evidence(id, candidate_id, evidence_type, source_url, raw_text, observed_at, created_at)
                       VALUES(?, ?, 'web_search_result', ?, 'search', ?, ?)""",
                    (f"PEV-WS-{i}", cid, f"http://ws{i}.example/", cur_ts, cur_ts),
                )
                conn.execute(
                    """INSERT INTO prospect_evidence(id, candidate_id, evidence_type, source_url, raw_text, observed_at, created_at)
                       VALUES(?, ?, 'provider_triage', ?, ?, ?, ?)""",
                    (f"PEV-PTW-{i}", cid, f"http://ws{i}.example/", json.dumps({"decision": "nonbuyer" if i == 0 else "uncertain", "confidence": 0.62}), cur_ts, cur_ts),
                )

            # Seed previous-window candidate (100% website coverage so delta_pp is negative)
            conn.execute(
                """INSERT INTO prospect_candidates
                   (id, company_name, country, website, domain, discovery_status, created_at, updated_at)
                   VALUES('PRO-PREV-1', 'Prev Co', 'Germany', 'https://prev.example/', 'prev.example', 'discovered', ?, ?)""",
                (prev_ts, prev_ts),
            )
            conn.execute(
                """INSERT INTO prospect_evidence(id, candidate_id, evidence_type, source_url, raw_text, observed_at, created_at)
                   VALUES('PEV-PREV-WP', 'PRO-PREV-1', 'website_page', 'https://prev.example/', 'ok', ?, ?)""",
                (prev_ts, prev_ts),
            )

            # Seed 12 promoted customers + procurement research (1 done, 11 done_no_buyer -> 8.3% RED alert!)
            for i in range(12):
                cuid = f"CUS-RQ-{i}"
                conn.execute(
                    """INSERT INTO customers(id, name, domain, country, source_primary, source_ref, sources, status, created_at, updated_at)
                       VALUES(?, ?, ?, 'Germany', 'Prospect Discovery', ?, ?, '待开发', ?, ?)""",
                    (cuid, f"Promoted Co {i}", f"p{i}.example", f"PRO-PROM-{i}", json.dumps({"origin_channel": "google_maps"}), cur_ts, cur_ts),
                )
                pr_status = "done" if i == 0 else "done_no_buyer"
                conn.execute(
                    """INSERT INTO crm_procurement_research(customer_id, version, status, attempt_count, findings_json, covered_sources_json, created_at, updated_at)
                       VALUES(?, 'v3', ?, ?, ?, '["official_website"]', ?, ?)""",
                    (cuid, pr_status, 2 if i == 0 else 1, json.dumps({"best_contact": {"name": "Hans Buyer", "role": "Purchasing Manager"}}) if i == 0 else "{}", cur_ts, cur_ts),
                )
                # Contacts & outbox for 3-cohort reply tracking
                if i == 0:
                    conn.execute(
                        "INSERT INTO contacts(id, customer_id, name, role, email, is_primary) VALUES(?, ?, 'Hans Buyer', 'Purchasing', 'hans@p0.example', 1)",
                        (f"CT-{i}", cuid),
                    )
                    to_addr = "hans@p0.example"
                elif i == 1:
                    conn.execute(
                        "INSERT INTO contacts(id, customer_id, name, role, email, is_primary) VALUES(?, ?, 'Anna CEO', 'CEO', 'info@p1.example', 1)",
                        (f"CT-{i}", cuid),
                    )
                    to_addr = "info@p1.example"
                else:
                    conn.execute(
                        "INSERT INTO contacts(id, customer_id, name, role, email, is_primary) VALUES(?, ?, '', 'general', ?, 1)",
                        (f"CT-{i}", cuid, f"info@p{i}.example"),
                    )
                    to_addr = f"info@p{i}.example"
                conn.execute(
                    """INSERT INTO email_outbox(id, customer_id, to_addr, subject, body_text, status, created_at, updated_at, sent_at)
                       VALUES(?, ?, ?, 'Intro', 'Hello', 'sent', ?, ?, ?)""",
                    (f"EML-{i}", cuid, to_addr, cur_ts, cur_ts, cur_ts),
                )
            # Customer 0 (named_direct) replied!
            conn.execute(
                """INSERT INTO events(id, customer_id, channel, direction, event_type, occurred_at_bj, created_at)
                   VALUES('EVT-REP-0', 'CUS-RQ-0', 'email', 'in', '客户回复', ?, ?)""",
                (cur_ts, cur_ts),
            )
            conn.commit()

            sc = RQ.compute_scorecard(conn, days=7, as_of=as_of)
            self.assertTrue(sc["ok"])
            self.assertEqual(sc["website_coverage"]["total_candidates"], 6)
            self.assertAlmostEqual(sc["website_coverage"]["page_1plus_rate"], 66.7, places=1)
            self.assertAlmostEqual(sc["kpis"]["website_page_1plus_rate"]["delta_pp"], -33.3, places=1)
            self.assertEqual(sc["triage_quality"]["total_triaged"], 6)
            self.assertEqual(sc["triage_quality"]["low_confidence_count"], 2)
            self.assertEqual(sc["contact_and_procurement"]["procurement_done"], 1)
            self.assertEqual(sc["contact_and_procurement"]["procurement_done_no_buyer"], 11)
            self.assertAlmostEqual(sc["contact_and_procurement"]["procurement_hit_rate"], 8.3, places=1)
            self.assertEqual(sc["overall_health"], "red")
            alert_codes = {a["code"] for a in sc["alerts"]}
            self.assertIn("website_page_coverage_low", alert_codes)
            self.assertIn("procurement_hit_rate_low", alert_codes)

            cohorts = {c["cohort"]: c for c in sc["commercial_outcomes"]["contact_cohorts"]}
            self.assertEqual(cohorts["named_direct"]["sent"], 1)
            self.assertEqual(cohorts["named_direct"]["replied"], 1)
            self.assertEqual(cohorts["gateway_with_named_person"]["sent"], 1)
            self.assertEqual(cohorts["generic_gateway_only"]["sent"], 10)

            sample = RQ.build_weekly_audit_sample(conn, days=7, per_bucket=5, as_of=as_of)
            self.assertTrue(sample["ok"])
            self.assertEqual(sample["bucket_counts"]["procurement_done"], 1)
            self.assertEqual(sample["bucket_counts"]["procurement_no_buyer"], 5)
            self.assertEqual(sample["bucket_counts"]["newly_promoted"], 5)
            self.assertEqual(sample["bucket_counts"]["triage_edge"], 2)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
