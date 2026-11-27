import os
import json
import tempfile
import unittest

import db
import prospect_application_enrichment as A


class ApplicationEnrichmentTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="app-enrich-",suffix=".db")
        os.close(fd); os.unlink(self.path)
        self.conn=db.get_conn(self.path); db.init_db(self.conn)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,normalized_name,country,target_country,country_validation_status,
               website,domain,company_type,buyer_fit,description,discovery_status,total_score,
               review_priority,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("PRO-APP","Packaging Buyer","packaging buyer","India","India","likely",
             "https://buyer.example/","buyer.example","manufacturer","target_buyer",
             "PP woven packaging manufacturer","discovered",10,60,now,now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path): os.unlink(self.path)

    def test_queue_includes_buyer_without_application_profile(self):
        q=A.queue(self.conn,limit=5)
        self.assertEqual([x["id"] for x in q["items"]],["PRO-APP"])
        self.assertTrue(q["safety"]["evidence_only"])

    def test_recent_weak_application_attempt_is_cooled_down(self):
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,source_title,raw_text,
               confidence,metadata_json,provenance,observed_at,created_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "PEV-WEAK","PRO-APP","application_signal","https://buyer.example/",
                "HQ-03 Application Evidence","weak",0.35,
                json.dumps({"strength":"weak","resins":[],"applications":[]}),
                "hq03:application:v1",now,now,
            ),
        )
        self.conn.commit()
        q=A.queue(self.conn,limit=5)
        self.assertEqual(q["items"],[])
        self.assertEqual(q["rules"]["recheck_days"],14)

