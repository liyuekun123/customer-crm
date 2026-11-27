"""Regression for source-bounded, audit-preserving HQ-03 brand repair."""
import hashlib
import json
import sqlite3
import unittest

import db
import prospect_hq03_brand_repair as FIX


class HQ03BrandRepairTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        db.init_db(self.conn)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,norm_name,source_primary,source_ref,
               profile_md,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)""",
            ("CUS-T","Example Test","example test","Prospect Discovery","PRO-T",
             "客户背景\n- 最强来源："+FIX.OLD,now,now))
        self.conn.execute(
            """INSERT INTO prospect_candidates(
               id,company_name,normalized_name,discovery_status,crm_customer_id,
               created_at,updated_at) VALUES(?,?,?,?,?,?,?)""",
            ("PRO-T","Example Test","example test","promoted_to_crm","CUS-T",now,now))
        metadata=json.dumps({
            "level":"P1","purchase_score":15,
            "strongest":{"relation":"application_implied_need","reason":FIX.OLD},
            "has_confirmed_trade_buyer":False,
        },ensure_ascii=False)
        self.conn.execute(
            """INSERT INTO prospect_evidence(
               id,candidate_id,evidence_type,source_url,raw_text,metadata_json,
               provenance,created_at) VALUES(?,?,?,?,?,?,?,?)""",
            ("PEV-T","PRO-T","purchase_signal","https://example.test/", "P1 · "+FIX.OLD,
             metadata,"hq03:purchase:v1",now))
        immutable=json.dumps({"evidence_original":FIX.OLD},ensure_ascii=False)
        sha=hashlib.sha256(immutable.encode()).hexdigest()
        self.conn.execute(
            """INSERT INTO crm_prospect_research_snapshots(
               customer_id,candidate_id,version,snapshot_json,snapshot_hash,evidence_count,captured_at)
               VALUES(?,?,?,?,?,?,?)""",
            ("CUS-T","PRO-T","v1",immutable,sha,1,now))
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def test_repair_changes_only_generated_text_and_live_profile(self):
        preview=FIX.repair(self.conn,apply=False)
        self.assertEqual((preview["generated_p1_evidence"],preview["linked_crm_profiles"]),(1,1))
        self.assertIn(FIX.OLD,self.conn.execute(
            "SELECT raw_text FROM prospect_evidence WHERE id='PEV-T'").fetchone()[0])
        fixed=FIX.repair(self.conn,apply=True)
        self.assertEqual((fixed["generated_p1_evidence"],fixed["linked_crm_profiles"]),(1,1))
        evidence=self.conn.execute(
            "SELECT raw_text,metadata_json FROM prospect_evidence WHERE id='PEV-T'").fetchone()
        self.assertIn(FIX.NEW,evidence["raw_text"])
        self.assertIn(FIX.NEW,evidence["metadata_json"])
        self.assertNotIn(FIX.OLD,evidence["metadata_json"])
        profile=self.conn.execute("SELECT profile_md FROM customers WHERE id='CUS-T'").fetchone()[0]
        self.assertIn(FIX.NEW,profile)
        archive=self.conn.execute(
            "SELECT snapshot_json,snapshot_hash FROM crm_prospect_research_snapshots WHERE customer_id='CUS-T'"
        ).fetchone()
        self.assertIn(FIX.OLD,archive["snapshot_json"])
        self.assertEqual(hashlib.sha256(archive["snapshot_json"].encode()).hexdigest(),
                         archive["snapshot_hash"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE actor='hq03_brand_repair'").fetchone()[0],3)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual((FIX.repair(self.conn,apply=True)["generated_p1_evidence"],
                          FIX.repair(self.conn,apply=True)["linked_crm_profiles"]),(0,0))

    def test_wrong_relation_rolls_back_without_relabelling_trade(self):
        bad=json.loads(self.conn.execute(
            "SELECT metadata_json FROM prospect_evidence WHERE id='PEV-T'").fetchone()[0])
        bad["strongest"]["relation"]="buyer_importer"
        self.conn.execute("UPDATE prospect_evidence SET metadata_json=? WHERE id='PEV-T'",
                          (json.dumps(bad,ensure_ascii=False),))
        with self.assertRaises(RuntimeError):
            FIX.repair(self.conn,apply=True)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE actor='hq03_brand_repair'").fetchone()[0],0)
        self.assertIn(FIX.OLD,self.conn.execute(
            "SELECT profile_md FROM customers WHERE id='CUS-T'").fetchone()[0])


if __name__=="__main__":
    unittest.main()
