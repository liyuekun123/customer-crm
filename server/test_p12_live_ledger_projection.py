"""P1-2: compare grouped ledgers with original per-owner admission queries."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import account_limit_config as CONFIG
import approval_budget_service as APPROVAL
import lanjing_procurement_contact_research_service as PROCUREMENT
import sqlite_connection_policy as POLICY

DAY="2026-11-27"
CAPS={"email":2,"whatsapp":3,"procurement_daily":4,"prospect_daily":5}


class LiveLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="p12-ledger-")
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"synthetic.db"
        self.c=sqlite3.connect(self.path)
        self.c.row_factory=sqlite3.Row
        self.addCleanup(self.c.close)
        self.c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE customers(id TEXT PRIMARY KEY,owner_user_id TEXT);
        CREATE TABLE crm_users(id TEXT PRIMARY KEY,display_name TEXT,role TEXT,status TEXT);
        CREATE TABLE email_outbox(id TEXT PRIMARY KEY,customer_id TEXT,sales_owner_user_id TEXT,
          approval_status TEXT,status TEXT,review_held_at TEXT);
        CREATE TABLE whatsapp_outbox(id TEXT PRIMARY KEY,customer_id TEXT,approval_status TEXT,status TEXT);
        CREATE TABLE provider_call_audit(id TEXT PRIMARY KEY,task_name TEXT,customer_id TEXT,
          started_at TEXT,status TEXT,skill_routing_json TEXT,receipt_source TEXT,error TEXT);
        INSERT INTO customers VALUES('a','u1'),('b','u2'),('c',NULL),('d','inactive');
        INSERT INTO crm_users VALUES('u1','Synthetic One','admin','active'),
          ('u2','Synthetic Two','sales','active'),('inactive','Synthetic Disabled','sales','suspended');
        INSERT INTO email_outbox VALUES
          ('e1','a',NULL,'awaiting_approval','draft',NULL),
          ('e2','b','u1','awaiting_approval','awaiting_approval',NULL),
          ('e3','b','','awaiting_approval','failed',NULL),
          ('e4','b',NULL,'awaiting_approval','awaiting_approval','held'),
          ('e5','b',NULL,'awaiting_approval','sent',NULL),
          ('e6','c',NULL,'awaiting_approval','draft',NULL),
          ('e7','missing','u1','awaiting_approval','draft',NULL),
          ('e8','d',NULL,'awaiting_approval','draft',NULL),
          ('e9','a',NULL,'approved','approved',NULL),
          ('e10','a',NULL,'awaiting_approval','cancelled',NULL);
        INSERT INTO whatsapp_outbox VALUES
          ('w1','a','awaiting_approval','draft'),
          ('w2','b','awaiting_approval','draft'),
          ('w3','missing','awaiting_approval','draft'),
          ('w4','a','awaiting_approval','cancelled');
        """)
        CONFIG.update(self.c,"u1","per_account",CAPS)

    def test_grouped_counts_match_original_including_orphans_and_held(self):
        p=APPROVAL.pending_usage(self.c)
        for key in ("email","whatsapp"):
            self.assertEqual(p["company"][key],APPROVAL._count(self.c,key+"_outbox"))
            for uid in ("u1","u2","inactive","unknown"):
                self.assertEqual(p["owners"].get(uid,{}).get(key,0),
                    APPROVAL._count(self.c,key+"_outbox",owner_user_id=uid))
        self.assertEqual(p["company"],{"email":6,"whatsapp":3})
        self.assertEqual(p["owners"]["u1"],{"email":2,"whatsapp":1})
        modes={"email":"per_account","whatsapp":"company","procurement_daily":"company","prospect_daily":"company"}
        CONFIG.update(self.c,"u1",modes,CAPS)
        snap=APPROVAL.snapshot(self.c)
        self.assertEqual(snap["unassigned_or_inactive_counts"],{"email":3,"whatsapp":1,"total":4})
        self.assertFalse(APPROVAL.check(self.c,"email",owner_user_id="u1")["allowed"])
        self.assertTrue(APPROVAL.check(self.c,"email",owner_user_id="u2")["allowed"])
        self.assertFalse(APPROVAL.check(self.c,"whatsapp",owner_user_id="u2")["allowed"])

    def test_no_stale_projection_across_commit_rollback_or_scope_change(self):
        self.assertFalse(APPROVAL.check(self.c,"email",owner_user_id="u1")["allowed"])
        self.c.execute("BEGIN IMMEDIATE")
        self.c.execute("UPDATE email_outbox SET review_held_at='hold' WHERE id='e1'")
        self.assertTrue(APPROVAL.check(self.c,"email",owner_user_id="u1",acquire_write_lock=True)["allowed"])
        self.assertTrue(self.c.in_transaction)
        self.c.rollback()
        self.assertFalse(APPROVAL.check(self.c,"email",owner_user_id="u1")["allowed"])
        self.assertFalse(self.c.in_transaction)
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("UPDATE email_outbox SET review_held_at='hold' WHERE id='e1'")
            writer.commit()
        self.assertTrue(APPROVAL.check(self.c,"email",owner_user_id="u1")["allowed"])
        CONFIG.update(self.c,"u1","company",CAPS)
        self.assertFalse(APPROVAL.check(self.c,"email",owner_user_id="u1")["allowed"])

    def test_short_read_snapshot_is_coherent_during_concurrent_wal_commit(self):
        with POLICY.read_snapshot(self.c):
            before=APPROVAL.pending_usage(self.c)
            with closing(sqlite3.connect(self.path,timeout=0.2)) as writer:
                writer.execute("UPDATE email_outbox SET review_held_at='hold' WHERE id='e1'")
                writer.commit()
            self.assertEqual(APPROVAL.pending_usage(self.c),before)
        self.assertFalse(self.c.in_transaction)
        self.assertEqual(APPROVAL.pending_usage(self.c)["company"]["email"],before["company"]["email"]-1)

    def test_read_snapshot_does_not_commit_or_rollback_caller_transaction(self):
        self.c.execute("BEGIN IMMEDIATE")
        self.c.execute("UPDATE email_outbox SET review_held_at='hold' WHERE id='e1'")
        with self.assertRaises(ValueError):
            with POLICY.read_snapshot(self.c):
                raise ValueError("synthetic")
        self.assertTrue(self.c.in_transaction)
        self.assertEqual(self.c.execute("SELECT review_held_at FROM email_outbox WHERE id='e1'").fetchone()[0],"hold")
        self.c.rollback()
        with self.assertRaises(ValueError):
            with POLICY.read_snapshot(self.c):
                self.c.execute("SELECT count(*) FROM email_outbox").fetchone()
                raise ValueError("synthetic")
        self.assertFalse(self.c.in_transaction)

    def test_provider_projection_reconciles_actual_admission_and_midnight(self):
        rows=[
            ("1","a","u2","completed","new_http_execution",DAY),
            ("2","a",None,"result_uncertain",None,DAY),
            ("3","a","u1","completed","cached",DAY),
            ("4","b",None,"failed","new_http_execution",DAY),
            ("5","b","u2","quota_paused",None,DAY),
            ("6","c",None,"result_uncertain",None,DAY),
            ("7","d",None,"completed","new_http_execution",DAY),
            ("8","b","u2","completed","new_http_execution","2026-11-28"),
            ("9","a","u1","completed","new_http_execution","2026-11-26"),
            ("10","b",["malformed"],"completed","new_http_execution",DAY),
        ]
        for i,cid,owner,status,receipt,day in rows:
            routing=json.dumps({"procurement_budget_owner":owner}) if owner is not None else "invalid-json"
            self.c.execute("INSERT INTO provider_call_audit VALUES(?,?,?,?,?,?,?,NULL)",
                (i,"discover_procurement_contacts_v1",cid,day+" 00:00:00",status,routing,receipt))
        self.c.commit()
        projected=PROCUREMENT.provider_research_usage(self.c,DAY)
        for uid in (None,"u1","u2","inactive","unknown"):
            actual=PROCUREMENT._provider_research_budget(self.c,DAY,owner_user_id=uid,usage_breakdown=True)
            bucket=projected["company"] if uid is None else projected["owners"].get(uid,{})
            for key in ("new_or_uncertain_calls","proven_receipt_reuses","legacy_current_owner_estimate"):
                self.assertEqual(actual[key],bucket.get(key,0),(uid,key))
        self.assertEqual(projected["company"]["new_or_uncertain_calls"],6)
        self.assertEqual(projected["company"]["proven_receipt_reuses"],2)

    def test_budget_query_count_is_bounded_as_roster_grows(self):
        def count():
            calls=[]
            self.c.set_trace_callback(calls.append)
            try:
                result=APPROVAL.snapshot(self.c)
            finally:
                self.c.set_trace_callback(None)
            return len(calls),result
        small,_=count()
        self.c.executemany("INSERT INTO crm_users VALUES(?,?,'sales','active')",
                           [(f"new{i}",f"Fixture {i}") for i in range(30)])
        self.c.commit()
        large,result=count()
        self.assertEqual(small,large)
        self.assertEqual(len(result["accounts"]),32)


if __name__=="__main__":
    unittest.main()
