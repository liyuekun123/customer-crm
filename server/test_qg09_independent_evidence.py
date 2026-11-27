"""QG09 third-party lead discovery is bounded, deduped and never trade proof."""
import os
import tempfile
import unittest
from unittest import mock
import db
import qg09_independent_evidence as Q


class QG09Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=os.path.join(self.tmp.name,"crm.db")
        self.patcher=mock.patch.object(Q,"get_conn",side_effect=lambda:db.get_conn(self.path))
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        c=db.get_conn(self.path)
        db.init_db(c)
        stamp=db.now_str()
        c.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,country,domain,website,discovery_status,
               contact_research_attempts,buyer_fit,country_validation_status,
               review_priority,created_at,updated_at)
               VALUES('PRO-Q9','Aurelia Masterbatch Co.','Italy',
               'aurelia.example','https://aurelia.example','discovered',
               2,'target_buyer','confirmed',82,?,?)""",
            (stamp,stamp),
        )
        c.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-Q9-OFFICIAL','PRO-Q9','website_page',
               'https://aurelia.example/about',
               'Aurelia Masterbatch Co. makes masterbatches and polymer compounds.',?)""",
            (stamp,),
        )
        c.commit();c.close()
        self.calls=0

    def fake_search(self,query,limit=5):
        self.calls+=1
        return [
            {"url":"https://italy-plastics-association.example/member/aurelia",
             "title":"Aurelia Masterbatch Co. - Plastics Association Directory",
             "description":"Aurelia Masterbatch Co. makes polymer masterbatch additives.",
             "provider":"test_web"},
            {"url":"https://aurelia.example/contact",
             "title":"Aurelia Masterbatch Co. official",
             "description":"Aurelia Masterbatch Co. official company site."},
            {"url":"https://irrelevant.example/random",
             "title":"Masterbatch industry",
             "description":"Generic unrelated manufacturer."},
        ]

    def test_import_hints_are_not_trade_or_contacts(self):
        out=Q.run_once(searcher=self.fake_search)
        self.assertEqual(out["selected"],1)
        self.assertEqual(self.calls,Q.QUERIES_PER_ATTEMPT)
        self.assertEqual(out["results"][0]["new_hints"],1)
        c=db.get_conn(self.path)
        ev=c.execute(
            "SELECT evidence_type,metadata_json FROM prospect_evidence WHERE evidence_type=?",
            (Q.EVIDENCE_TYPE,),
        ).fetchone()
        self.assertEqual(ev["evidence_type"],Q.EVIDENCE_TYPE)
        self.assertIn('"verification_state": "unverified_search_result"',ev["metadata_json"])
        self.assertEqual(c.execute("SELECT COUNT(*) FROM customers").fetchone()[0],0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM prospect_contacts").fetchone()[0],0)
        self.assertEqual(c.execute("SELECT contact_research_attempts FROM prospect_candidates").fetchone()[0],2)
        c.close()

    def test_no_repeat_queries_after_success(self):
        first=Q.run_once(searcher=self.fake_search)
        second=Q.run_once(searcher=self.fake_search)
        self.assertEqual(first["selected"],1)
        self.assertEqual(second["selected"],0)
        self.assertEqual(self.calls,Q.QUERIES_PER_ATTEMPT)
        c=db.get_conn(self.path)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM qg09_external_research_runs").fetchone()[0],1)
        c.close()

    def test_provider_errors_are_persisted_without_fabricated_evidence(self):
        def unavailable(*args,**kwargs):
            self.calls+=1
            raise RuntimeError("search unavailable")
        first=Q.run_once(searcher=unavailable)
        repeat=Q.run_once(searcher=unavailable)
        self.assertEqual(first["results"][0]["status"],"source_unavailable")
        self.assertEqual(repeat["selected"],0)
        c=db.get_conn(self.path)
        self.assertEqual(c.execute(
            "SELECT COUNT(*) FROM prospect_evidence WHERE evidence_type=?",
            (Q.EVIDENCE_TYPE,),
        ).fetchone()[0],0)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM qg09_external_research_runs").fetchone()[0],1)
        c.close()

    def test_hold_or_uncertain_country_not_eligible(self):
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_candidates SET discovery_status='on_hold'")
        c.commit();c.close()
        out=Q.run_once(searcher=self.fake_search)
        self.assertEqual(out["selected"],0)
        self.assertEqual(self.calls,0)
        c=db.get_conn(self.path)
        c.execute("UPDATE prospect_candidates SET discovery_status='discovered',country_validation_status='likely'")
        c.commit();c.close()
        self.assertEqual(Q.run_once(searcher=self.fake_search)["selected"],0)

    def test_daily_quota_blocks_other_candidates(self):
        c=db.get_conn(self.path)
        stamp=db.now_str()
        c.execute(Q.DDL)
        for i in range(Q.DAILY_ATTEMPT_CAP):
            c.execute(
                """INSERT INTO qg09_external_research_runs(
                  id,candidate_id,status,query_json,query_count,created_at)
                  VALUES(?,?,'completed','[]',0,?)""",
                (f"QG09-T{i}",f"PRO-OTHER{i}",stamp),
            )
        c.commit();c.close()
        self.assertEqual(Q.run_once(searcher=self.fake_search)["selected"],0)
        self.assertEqual(self.calls,0)

    def test_candidate_30_day_quota(self):
        c=db.get_conn(self.path)
        stamp=db.now_str()
        c.execute(Q.DDL)
        for i in range(Q.MAX_ATTEMPTS_PER_30_DAYS):
            c.execute(
                """INSERT INTO qg09_external_research_runs(
                   id,candidate_id,status,query_json,query_count,created_at)
                   VALUES(?, 'PRO-Q9','completed','[]',0,datetime(?,?))""",
                (f"QG09-T{i}",stamp,f"-{8+i*8} days"),
            )
        c.commit()
        self.assertFalse(Q._eligible(c))
        c.close()

    def test_seo_tagline_candidate_never_enters_third_party_search_queue(self):
        c=db.get_conn(self.path)
        stamp=db.now_str()
        c.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,country,domain,website,discovery_status,
               contact_research_attempts,buyer_fit,country_validation_status,
               review_priority,created_at,updated_at)
               VALUES('PRO-Q9-SEO','The reputable Vietnamese distributor of plastic additives since 2008',
               'Vietnam','en.vutran.com.vn','https://en.vutran.com.vn','discovered',
               0,'distributor_buyer','confirmed',90,?,?)""",(stamp,stamp),
        )
        c.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,created_at)
               VALUES('PEV-Q9-SEO','PRO-Q9-SEO','website_page',
               'https://en.vutran.com.vn/','Official homepage text for this test.',?)""",(stamp,),
        )
        c.commit()
        eligible=Q._eligible(c)
        self.assertNotIn("PRO-Q9-SEO",[x["id"] for x in eligible])
        self.assertIn("PRO-Q9",[x["id"] for x in eligible])
        c.close()


if __name__=="__main__":
    unittest.main()
