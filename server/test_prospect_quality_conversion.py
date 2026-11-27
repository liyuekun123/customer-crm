"""Quality-stage counters and official evidence-only promotion safety."""
import datetime as dt
import sqlite3
import unittest

import db
import agent_work_service as AWS
import prospect_official_match_refresh as MATCH
import prospect_quality_conversion as QUALITY
import prospect_score_service as SCORE


class OfficialProofTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO discovery_runs
                (id,status,created_by,started_at,product_scope,country_scope)
               VALUES('DRN-Q','completed','daily_acquisition',?,
                      '["AO-1010"]','["India"]')""",(now,),
        )
        self.conn.execute(
            """INSERT INTO prospect_candidates (
                 id,discovery_run_id,company_name,website,domain,buyer_fit,
                 country_validation_status,discovery_status,created_at,updated_at
               ) VALUES('PRO-Q','DRN-Q','Aster Compounding Ltd',
                        'https://aster.example/','aster.example','target_buyer',
                        'confirmed','discovered',?,?)""",(now,now),
        )
        self.conn.commit()

    def _source(self,host="aster.example", *, grade=True, match="strong"):
        uri=f"https://{host}/products"
        phrase="AO-1010" if grade else "generic plastics"
        return {"pages":[{"url":uri,"text":f"Our product {phrase} is listed."}],
                "matches":[{"product_code":"AO-1010","match_type":match,
                            "match_score":40 if match=="strong" else 25,
                            "reason":"official product mention",
                            "evidence_count":1,
                            "evidence":[{"source_url":uri,"page_type":"products",
                                         "match_type":match,
                                         "matched_terms":["AO-1010"]}]}]}

    def test_strong_company_site_evidence_scores_once(self):
        first=MATCH.refresh(self.conn,"PRO-Q",self._source(),
                            allowed_product_codes={"AO-1010"})
        self.assertEqual(first["created_or_upgraded_matches"],1)
        self.assertEqual(first["saved_evidence"],1)
        self.assertEqual(MATCH.refresh(self.conn,"PRO-Q",self._source(),
                         allowed_product_codes={"AO-1010"})["saved_evidence"],0)
        score=SCORE.recalculate(self.conn,"PRO-Q")
        self.assertEqual(score["product_score"],35)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox"
        ).fetchone()[0],0)
        report=QUALITY.calculate(self.conn)
        self.assertEqual(report["stages"]["specific_product_match"],1)
        self.assertEqual(report["stages"].get("promoted_to_crm",0),0)

    def test_no_grade_in_page_or_foreign_domain_never_scores(self):
        for obj in [self._source("other.example"),self._source(grade=False)]:
            self.assertEqual(MATCH.refresh(self.conn,"PRO-Q",obj,
                             allowed_product_codes={"AO-1010"})["created_or_upgraded_matches"],0)
        self.assertEqual(SCORE.recalculate(self.conn,"PRO-Q")["product_score"],0)

    def test_explicit_grade_must_be_allowed_and_same_evidence_strength(self):
        self.assertEqual(MATCH.refresh(self.conn,"PRO-Q",self._source(),
                         allowed_product_codes={"AO-168"})["saved_evidence"],0)
        switched=self._source()
        switched["matches"][0]["evidence"][0]["match_type"]="medium"
        self.assertEqual(MATCH.refresh(self.conn,"PRO-Q",switched,
                         allowed_product_codes={"AO-1010"})["saved_evidence"],0)

    def test_on_hold_does_not_reenter_first_pass_and_bad_identity_not_rushed(self):
        base={
            "id":"PRO-Q","company_name":"Aster Compounding Ltd",
            "domain":"aster.example","website":"https://aster.example/",
            "buyer_fit":"target_buyer","country_validation_status":"unknown",
            "review_priority":10,"contact_research_attempts":0,
            "discovery_status":"discovered","v2_score":{"total_score":20,
              "product_score":0,"industry_score":15},"contact_summary":{},
        }
        self.assertEqual(AWS._review_lane(base),"deep_research")
        self.assertNotEqual(AWS._review_lane(dict(base,discovery_status="on_hold",
                     review_due=False)),"deep_research")
        self.assertNotEqual(AWS._review_lane(dict(base,
                     contact_research_attempts=1)),"deep_research")
        self.assertNotEqual(AWS._review_lane(dict(base,buyer_fit="supplier_peer")),
                            "deep_research")
        self.assertNotEqual(AWS._review_lane(dict(base,company_name="Home")),
                            "deep_research")


if __name__=="__main__":
    unittest.main()
