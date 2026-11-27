"""Read-only cohort funnel tests with fictional CRM evidence."""
import sqlite3
import unittest

import db
import prospect_buyer_yield_projection as Y


class BuyerYieldProjectionTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        now=db.now_str()
        for cid,status in (("PRO-FAKE-01","discovered"),("PRO-FAKE-02","on_hold")):
            self.c.execute(
                """INSERT INTO prospect_candidates
                   (id,company_name,domain,website,discovery_status,created_at,updated_at)
                   VALUES(?,'Mock Industrial Co','mock-industrial.example',
                   'https://mock-industrial.example',?,?,?)""",
                (cid,status,now,now),
            )
        for eid,cid,url in (
            ("E-1","PRO-FAKE-01","https://mock-industrial.example/team"),
            ("E-2","PRO-FAKE-01","https://mock-industrial.example/contact"),
            ("E-3","PRO-FAKE-02","https://mock-industrial.example/staff"),
        ):
            self.c.execute(
                """INSERT INTO prospect_evidence
                   (id,candidate_id,evidence_type,source_url,raw_text,created_at)
                   VALUES(?,?,'website_page',?,'This is fictional first party content',?)""",
                (eid,cid,url,now),
            )
        self.c.execute(
            """INSERT INTO prospect_contacts
               (id,candidate_id,name,job_title,email,role_type,verification_status,
                source_type,source_url,created_at,updated_at)
               VALUES('P-NAMED','PRO-FAKE-01','Alice Nguyen','Procurement Manager',
               'alice@mock-industrial.example','procurement','accepted',
               'company_team_page','https://mock-industrial.example/team',?,?)""",
            (now,now),
        )
        self.c.commit()

    def test_active_cohort_and_same_candidate_de_dup(self):
        rows=[
            {"id":"PRO-FAKE-01","status":"discovered","identity_verified":True,
             "country_confirmed":True,"buyer_fit_evidence":True,
             "buyer_contact_handoff":{"cached_verified_named_contacts":0,
                                      "accepted_named_contacts":1}},
            {"id":"PRO-FAKE-02","status":"on_hold","identity_verified":True,
             "country_confirmed":True,"buyer_fit_evidence":True,
             "buyer_contact_handoff":{"cached_verified_named_contacts":0,
                                      "accepted_named_contacts":1}},
        ]
        before=self.c.total_changes
        result=Y.report(self.c,rows)
        self.assertEqual(before,self.c.total_changes)
        self.assertEqual(result["eligible_companies"],1)
        self.assertEqual(result["eligible_companies_with_saved_website_page"],1)
        self.assertEqual(result["eligible_companies_with_staff_like_page_url"],1)
        self.assertEqual(result["eligible_website_pages"],2)
        self.assertEqual(result["eligible_staff_like_page_urls"],1)
        self.assertEqual(result["historical_staff_like_page_urls_all_statuses"],2)
        self.assertEqual(result["eligible_companies_with_official_named_role"],1)
        self.assertEqual(result["eligible_companies_with_official_named_role_and_email"],1)
        self.assertEqual(result["eligible_companies_with_exact_page_named_proof_accepted"],1)
        self.assertTrue(result["read_only"])
        self.assertTrue(result["no_outbound_authority"])

    def test_identity_and_country_block_eligibility_without_erasing_history(self):
        rows=[{"id":"PRO-FAKE-01","status":"discovered",
               "identity_verified":True,"country_confirmed":False,
               "buyer_fit_evidence":True,"buyer_contact_handoff":{}}]
        result=Y.report(self.c,rows)
        self.assertEqual(result["eligible_companies"],0)
        self.assertEqual(result["eligible_companies_with_official_named_role"],0)
        self.assertEqual(result["historical_saved_website_pages_all_statuses"],3)


if __name__=="__main__":
    unittest.main()
