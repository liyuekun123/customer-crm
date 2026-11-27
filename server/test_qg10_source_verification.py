"""Source original-page checks are deterministic, bounded and never sales proof."""
import os
import tempfile
import unittest
from unittest import mock

import db
import qg10_source_verification as Q


class SourceVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=os.path.join(self.temp.name,"crm.db")
        self.patch=mock.patch.object(Q,"get_conn",side_effect=lambda:db.get_conn(self.path))
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.c=db.get_conn(self.path)
        db.init_db(self.c)
        self.addCleanup(self.c.close)
        now=db.now_str()
        self.c.execute(
            """INSERT INTO prospect_candidates(
                id,company_name,country,domain,website,discovery_status,
                contact_research_attempts,buyer_fit,country_validation_status,
                created_at,updated_at)
               VALUES('PRO-VERIFY','Optimal Tech','Thailand','optimal.example',
                      'https://optimal.example','discovered',2,'target_buyer',
                      'confirmed',?,?)""",(now,now)
        )
        for index,url in enumerate((
            "https://www.tendata.com/en/buyer/optimal-tech-company.html",
            "https://rocketreach.co/optimal-tech",
            "https://en.nbd.ltd/trader/info/abc",
        )):
            self.c.execute(
                """INSERT INTO prospect_evidence(
                   id,candidate_id,evidence_type,source_url,source_title,raw_text,
                   created_at)
                   VALUES(?,'PRO-VERIFY','third_party_research_hint',?,?,
                          'Search preview claiming shipment, not a declaration',?)""",
                (f"PEV-VERIFY-{index}",url,f"Third party {index}",now),
            )
        self.c.commit()
        self.calls=0

    def fetch(self,url):
        self.calls+=1
        return {
            "status":200,"content_type":"text/html",
            "final_url":url,
            "text":("Optimal Tech Co., Ltd is a specialty chemicals distributor. "
                    "Profile pages present generic business background for Thailand. ")*3,
        }

    def test_two_checks_per_cycle_durable_without_sales_claim(self):
        first=Q.run_once(limit=2,fetcher=self.fetch)
        self.assertEqual(first["completed"],2)
        self.assertEqual(self.calls,2)
        m=Q.report(self.c)
        self.assertEqual(m["company_pages_matched"],2)
        self.assertEqual(m["confirmed_customs_shipments"],0)
        self.assertEqual(m["eligible_now"],1)
        self.assertEqual(self.c.execute("SELECT contact_research_attempts FROM prospect_candidates").fetchone()[0],2)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        second=Q.run_once(limit=2,fetcher=self.fetch)
        self.assertEqual(second["completed"],1)
        self.assertEqual(self.calls,3)
        self.assertEqual(Q.run_once(limit=2,fetcher=self.fetch)["completed"],0)

    def test_mismatch_never_qualifies_trade_portal(self):
        result=Q.classify(
            {"company_name":"Optimal Tech","source_url":"https://www.tendata.com/en/buyer/xyz"},
            {"status":200,"final_url":"https://www.tendata.com/en/buyer/xyz",
             "content_type":"text/html","text":"Different Corporation Ltd imports pigments. "*7},
        )
        self.assertEqual(result[0],"company_mismatch")
        self.assertEqual(result[1],"unverified_search_result")

    def test_short_or_blocked_page_is_not_verified(self):
        url="https://www.tendata.com/en/buyer/xyz"
        row={"company_name":"Optimal Tech","source_url":url}
        for page in (
            {"status":403,"content_type":"text/html","final_url":url,"text":""},
            {"status":200,"content_type":"text/html","final_url":url,
             "text":"Optimal Tech, import data"},
            {"status":200,"content_type":"text/html","final_url":url,
             "text":"Verify you are human. Optimal Tech import data."*5},
            {"status":200,"content_type":"text/html",
             "final_url":"https://evil.example","text":"Optimal Tech dealer."*100},
        ):
            output=Q.classify(row,page)
            self.assertNotEqual(output[0],"company_page_matched")

    def test_unapproved_host_never_attempted(self):
        for url in (
            "http://tendata.com/fake",
            "https://127.0.0.1/",
            "https://tendata.com.evil.example/",
            "https://localhost/",
            "https://user:pass@tendata.com/",
            "https://tendata.com:1234/",
        ):
            self.assertFalse(Q._allowed(url),url)

    def test_failed_network_is_recorded_not_retried_immediately(self):
        def fail(url):
            self.calls+=1
            raise RuntimeError("network unavailable")
        Q.run_once(limit=2,fetcher=fail)
        m=Q.report(self.c)
        self.assertEqual(m["unverified_or_inaccessible"],2)
        self.assertEqual(m["status_counts"]["fetch_failed"],2)
        self.assertEqual(self.calls,2)
        self.assertEqual(Q.run_once(limit=1,fetcher=fail)["completed"],1)
        self.assertEqual(self.calls,3)

    def test_portal_identity_is_not_sent_to_third_party_verifier(self):
        now=db.now_str()
        self.c.execute(
            """INSERT INTO prospect_candidates(
                id,company_name,country,domain,website,discovery_status,
                contact_research_attempts,buyer_fit,country_validation_status,
                created_at,updated_at)
               VALUES('PRO-PORTAL','Dataforthai','Thailand','dataforthai.com',
                      'https://dataforthai.com/','discovered',0,'target_buyer',
                      'confirmed',?,?)""",(now,now),
        )
        self.c.execute(
            """INSERT INTO prospect_evidence(
                id,candidate_id,evidence_type,source_url,source_title,raw_text,created_at)
               VALUES('PEV-PORTAL','PRO-PORTAL','third_party_research_hint',
                      'https://www.tendata.com/en/buyer/dataforthai.html',
                      'Dataforthai buyer profile','Unverified test snippet',?)""",(now,),
        )
        self.c.commit()
        self.assertNotIn(
            "PRO-PORTAL",[x["candidate_id"] for x in Q.queue(self.c)]
        )


if __name__=="__main__":
    unittest.main()
