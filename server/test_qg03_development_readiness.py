"""No unsafe automatic promotion on generic grade-mapped application evidence."""
import sqlite3
import unittest

import db
import qg03_development_readiness as Q
import agent_work_service as AWS


class QG03ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        stamp=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,country,country_validation_status,buyer_fit,
                 website,domain,discovery_status,contact_research_attempts,
                 created_at,updated_at)
               VALUES('PRO-G03','North Polymer GmbH','Germany','confirmed',
                      'target_buyer','https://polymer.example','polymer.example',
                      'discovered',1,?,?)""",(stamp,stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_product_matches(
                 id,candidate_id,product_code,match_type,match_score,reason,
                 evidence_count,created_at,updated_at)
               VALUES('PMT-G03','PRO-G03','UV-328','medium',25,
                      'generic UV stabilizer application',2,?,?)""",
            (stamp,stamp),
        )
        self.conn.execute(
            """INSERT INTO prospect_evidence(
                 id,candidate_id,product_code,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-G03','PRO-G03','UV-328','website_product_match',
                      'https://polymer.example/products',
                      '{"matched_terms":["UV stabilizer","masterbatch"]}',?)""",
            (stamp,),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,email,role_type,source_type,source_url,
                 verification_status,is_gateway,created_at,updated_at)
               VALUES('PC-G03','PRO-G03','info@polymer.example','general',
                      'company_contact_page','https://polymer.example/contact',
                      'accepted',1,?,?)""",(stamp,stamp),
        )
        self.conn.commit()

    def test_generic_category_cannot_authorize_autonomous_sku_promotion(self):
        p=Q.candidate(self.conn,self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-G03'"
        ).fetchone())
        self.assertEqual(p["next_action"],"confirm_category_development_human_only")
        self.assertFalse(p["auto_promotion_preflight"])
        self.assertTrue(p["category_approval_required"])
        self.assertEqual(p["generic_match_count"],1)
        state=AWS._review_lane({
            "company_name":"North Polymer GmbH","domain":"polymer.example",
            "discovery_status":"discovered","buyer_fit":"target_buyer",
            "country_validation_status":"confirmed",
            "v2_score":{"total_score":70,"industry_score":20,"product_score":25},
            "contact_summary":{"accepted_gateway":1},
            "qg03_exact_grade_preflight":p["auto_promotion_preflight"],
        })
        self.assertEqual(state,"category_review")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_explicit_grade_acceptance_still_requires_normal_guard(self):
        stamp=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_evidence(id,candidate_id,product_code,evidence_type,
               source_url,raw_text,created_at) VALUES(
               'PEV-G03-EXACT','PRO-G03','UV-328','website_page',
               'https://polymer.example/products','Our products include UV-328 ultraviolet absorber for polymer masterbatch.',?)""",
            (stamp,),
        )
        p=Q.candidate(self.conn,self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-G03'"
        ).fetchone())
        self.assertEqual(p["explicit_grade_codes"],["UV-328"])
        self.assertTrue(p["auto_promotion_preflight"])
        self.assertEqual(p["next_action"],"normal_promotion_guard_review")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)

    def test_on_hold_with_attempts_exhausted_is_never_requeued(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET discovery_status='on_hold',contact_research_attempts=2"
            " WHERE id='PRO-G03'"
        )
        p=Q.candidate(self.conn,self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-G03'"
        ).fetchone())
        self.assertFalse(p["research_eligible"])
        self.assertFalse(p["auto_promotion_preflight"])
        self.assertEqual(p["next_action"],"held_evidence_change_required")

    def test_read_only_report_reports_disjoint_qualification_boundaries(self):
        before=self.conn.total_changes
        r=Q.report(self.conn)
        self.assertEqual(r["active_count"],1)
        self.assertEqual(r["stage_counts"]["human_category_review_needed"],1)
        self.assertEqual(r["stage_counts"].get("eligible_for_standard_guard_check",0),0)
        self.assertTrue(r["safety"]["no_auto_promotion_override"])
        self.assertEqual(self.conn.total_changes,before)

    def test_country_verification_action_respects_remaining_research_budget(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET country_validation_status='likely',contact_research_attempts=1 WHERE id='PRO-G03'"
        )
        p=Q.candidate(self.conn,self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-G03'"
        ).fetchone())
        self.assertEqual(p["next_action"],"verify_country")
        self.assertTrue(p["research_eligible"])
        self.conn.execute(
            "UPDATE prospect_candidates SET contact_research_attempts=2 WHERE id='PRO-G03'"
        )
        p=Q.candidate(self.conn,self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-G03'"
        ).fetchone())
        self.assertEqual(p["next_action"],"country_verification_exhausted")
        self.assertFalse(p["research_eligible"])

    def test_country_mismatch_is_not_misreported_as_researchable_verification(self):
        self.conn.execute(
            "UPDATE prospect_candidates SET country_validation_status='mismatch' WHERE id='PRO-G03'"
        )
        p=Q.candidate(self.conn,self.conn.execute(
            "SELECT * FROM prospect_candidates WHERE id='PRO-G03'"
        ).fetchone())
        self.assertEqual(p["next_action"],"country_mismatch_review")
        self.assertFalse(p["research_eligible"])
        self.assertFalse(p["auto_promotion_preflight"])

    def test_agent_state_never_recommends_unknown_country_even_with_high_scores(self):
        prospect={
            "discovery_status":"discovered","buyer_fit":"target_buyer",
            "country_validation_status":"likely",
            "v2_score":{"total_score":90,"product_score":40,"industry_score":30},
            "contact_summary":{"accepted_relevant":1,"accepted_gateway":0},
        }
        self.assertEqual(AWS._state(prospect),"review")
        prospect["country_validation_status"]="confirmed"
        self.assertEqual(AWS._state(prospect),"recommended")


if __name__=="__main__":
    unittest.main()
