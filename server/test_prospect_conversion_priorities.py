"""Conversion prioritization is business evidence, never a sales authorization."""
import sqlite3
import unittest

import db
import prospect_conversion_priorities as P
import qg03_development_readiness as READY
import acquisition_business_workbench as WB


class ConversionPriorityTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        now=db.now_str()
        for cid,name,status in (
            ("PRO-C1","Polymer Solutions Ltd","discovered"),
            ("PRO-C2","Masterbatch Company Ltd","on_hold"),
        ):
            self.c.execute(
                """INSERT INTO prospect_candidates(
                  id,company_name,country,domain,website,buyer_fit,
                  country_validation_status,discovery_status,
                  contact_research_attempts,contact_research_outcome,
                  next_contact_review_at,review_priority,created_at,updated_at)
                  VALUES(?,?,'Italy','polymer.example','https://polymer.example',
                    'target_buyer','confirmed',?,2,'relevant_gateway_guard_blocked',
                    '2026-10-20 00:00:00',61,?,?)""",
                (cid,name,status,now,now),
            )
            self.c.execute(
                """INSERT INTO prospect_evidence(
                  id,candidate_id,evidence_type,source_url,raw_text,created_at)
                  VALUES(?,?,'website_page','https://polymer.example/products',
                  'Manufacturing antioxidant masterbatch and UV stabilizer additives for plastics processing.',?)""",
                ("E"+cid,cid,now),
            )
            self.c.execute(
                """INSERT INTO prospect_contacts(
                  id,candidate_id,email,role_type,source_type,source_url,
                  verification_status,is_gateway,created_at,updated_at)
                  VALUES(?,?,'sales@polymer.example','unknown','company_contact_page',
                  'https://polymer.example/contact','accepted',1,?,?)""",
                ("C"+cid,cid,now,now),
            )
        self.c.commit()

    def test_official_category_is_not_specific_purchase_proof(self):
        rows=[dict(x) for x in self.c.execute(
            "SELECT * FROM prospect_candidates")]
        gates={x["id"]:READY.candidate(self.c,x) for x in rows}
        result=P.summarize(self.c,rows,gates,limit=8)
        # The historical three-company AQ-02C pilot is not a blanket limit
        # on the production human-only category-review path.
        self.assertFalse(result["category_route_limited_to_frozen_pilot"])
        self.assertTrue(result["category_review_requires_human_approval"])
        # Generic company/product keywords are only advisory.  With the same
        # strict gate as production human approval, this page has no asserted
        # offering, and must not inflate first-party proof counts.
        self.assertEqual(result["first_party_category_evidence_candidates"],0)
        self.assertEqual(result["qualified_for_category_promotion"],0)
        self.assertTrue(result["safety"]["no_outbound"])
        self.assertEqual(result["priorities"][0]["id"],"PRO-C1")
        # Older category-keyword rules were advisory; strict production
        # eligibility additionally requires a substantive company offering.
        self.assertEqual(result["priorities"][0]["action_kind"],"verify_application")
        self.assertFalse(result["priorities"][0]["category_route_pilot_only"])
        self.assertEqual(result["priorities"][1]["action_kind"],"verify_application")
        self.assertTrue(all(not e["sku_purchase_proven"] for x in result["priorities"]
                            for e in x["first_party_category_evidence"]))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_external_directory_does_not_grant_official_category(self):
        self.c.execute(
            """UPDATE prospect_evidence SET source_url='https://trade-directory.example/abc'
               WHERE candidate_id='PRO-C1'""",
        )
        p=dict(self.c.execute("SELECT * FROM prospect_candidates WHERE id='PRO-C1'").fetchone())
        data=P.summarize(self.c,[p],{p["id"]:READY.candidate(self.c,p)})
        self.assertEqual(data["first_party_category_evidence_candidates"],0)
        self.assertEqual(data["priorities"][0]["action_kind"],"verify_application")

    def test_navigation_and_derived_json_do_not_prove_category(self):
        self.c.execute(
            """UPDATE prospect_evidence
               SET source_url='https://polymer.example/careers'
               WHERE candidate_id='PRO-C1'""",
        )
        p=dict(self.c.execute("SELECT * FROM prospect_candidates WHERE id='PRO-C1'").fetchone())
        g=READY.candidate(self.c,p)
        r=P.summarize(self.c,[p],{p["id"]:g})
        self.assertEqual(r["first_party_category_evidence_candidates"],0)
        self.c.execute(
            """UPDATE prospect_evidence
               SET source_url='https://polymer.example/products',
                   raw_text='{"matched_terms":["UV stabilizer"],"origin":"official_refresh"}'
               WHERE candidate_id='PRO-C1'""",
        )
        r=P.summarize(self.c,[p],{p["id"]:g})
        self.assertEqual(r["first_party_category_evidence_candidates"],0)

    def test_business_queue_marks_old_due_hold_not_authorized(self):
        result=WB.report(self.c)
        self.assertEqual(result["held_backlog"]["total"],1)
        self.assertEqual(result["held_backlog"]["due_for_evidence_review"],1)
        self.assertEqual(result["held_backlog"]["verified_gateway_but_grade_blocked"],1)
        self.assertEqual(result["conversion_priorities"]["qualified_for_category_promotion"],0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)

    def test_ui_blocks_repeating_exhausted_official_research(self):
        from pathlib import Path
        js=(Path(__file__).resolve().parents[1]/"web"/"app.js").read_text()
        self.assertIn('if (status === "on_hold") return "deferred"',js)
        self.assertIn('data-business',js)
        self.assertIn('prospect-qualification-check',js)
        self.assertIn('补独立联系渠道证据',js)
        self.assertIn('查看并补独立证据',js)
        self.assertNotIn('联系人不足，仍尝试加入 CRM',js)
        self.assertNotIn('提前复查联系人</button>',js)


if __name__=="__main__":
    unittest.main()
