"""Regression coverage for stranded warm leads and queue head starvation; no network/send."""
import datetime as dt
import sqlite3
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import lanjing_development_activation_service as A
import lanjing_verified_research_outreach_service as V
import crm_contact_research_service as R


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.c.executescript("""
        CREATE TABLE tasks(id TEXT PRIMARY KEY,customer_id TEXT,task_type TEXT,status TEXT,
            processing_state TEXT,due_date TEXT,priority TEXT,attempt_index INTEGER,
            kind TEXT,is_send INTEGER,next_worker_at TEXT,max_attempts INTEGER,last_worker_at TEXT,
            updated_at TEXT,note TEXT);
        CREATE TABLE contacts(id TEXT PRIMARY KEY,customer_id TEXT,email TEXT,verify_result TEXT,
            is_do_not_send INTEGER,verify_note TEXT,source TEXT,role_class TEXT);
        INSERT INTO tasks(id,customer_id,task_type,status,processing_state,due_date,priority,note)
        VALUES('T1','C1','lanjing_development_activate','open','needs_contact_replacement',
               '2026-10-22 09:00:00','A','original evidence');
        INSERT INTO contacts VALUES('OLD','C1','old@buyer.example','退信',1,
               'bounce','historical','采购');
        INSERT INTO contacts VALUES('NEW','C1','info@buyer.example','待核验',1,
               'Agent官网研究候选；自动核验通过前禁止外发',
               'Agent官网研究:https://buyer.example/contact','其他');
        """)
        self.c.commit()
        self.clock=dt.datetime(2026,10,23,15,0,tzinfo=ZoneInfo("Asia/Shanghai"))
        self.guards=[
            patch.object(A.FIRST,"_scope"),
            patch.object(A.FIRST,"_facts",return_value=(
                {"id":"C1","domain":"buyer.example"},{"company":{"legacy_customer_id":"L1"}})),
            patch.object(A.FIRST,"_restriction_errors",return_value=[]),
            patch.object(A.FIRST,"_has_touch",return_value=False),
            patch.object(A.FIRST,"_has_customer_inbound",return_value=False),
            patch.object(A.FIRST,"_active_draft",return_value=False),
            patch.object(A.FIRST,"_products",return_value=([],[{"code":"AO-168"}])),
            patch.object(A.POOL,"_historical_research_allowed",return_value=True),
        ]
        for p in self.guards:p.start()
        self.addCleanup(self.c.close)
        for p in self.guards:self.addCleanup(p.stop)

    def test_new_official_candidate_does_not_unblock_old_address(self):
        with patch.object(A,"_verify_staged",return_value={"ready":True}) as verify, \
             patch.object(A,"_make_approval_draft",return_value={"created":True,"outbox_id":"E1"}) as draft:
            result=A.recover_replacement_contacts(self.c,current=self.clock)
        self.assertEqual(result["created"],1)
        verify.assert_called_once_with(self.c,"NEW")
        account=draft.call_args.args[2]
        self.assertEqual(account["address"],"info@buyer.example")
        self.assertIsNone(account["legacy_contact_id"])
        self.assertEqual(self.c.execute("SELECT is_do_not_send FROM contacts WHERE id='OLD'").fetchone()[0],1)
        self.assertFalse(result["sent"])

    def test_customer_suppression_stops_research_and_draft(self):
        with patch.object(A.POOL,"_historical_research_allowed",return_value=False), \
             patch.object(R,"research_customer_contacts") as research, \
             patch.object(A,"_make_approval_draft") as draft:
            result=A.recover_replacement_contacts(self.c,current=self.clock)
        research.assert_not_called()
        draft.assert_not_called()
        self.assertEqual(result["items"][0]["blocked"],"historical_suppression")

    def test_missing_product_and_budget_hold_have_owned_wait_nodes(self):
        with patch.object(A,"_verify_staged",return_value={"ready":True}), \
             patch.object(A.FIRST,"_products",return_value=([],[])):
            result=A.recover_replacement_contacts(self.c,current=self.clock)
        self.assertEqual(result["items"][0]["blocked"],"no_product_evidence")
        self.c.execute("UPDATE tasks SET due_date='2026-10-22 09:00:00'")
        self.c.commit()
        with patch.object(A,"_verify_staged",return_value={"ready":True}), \
             patch.object(A,"_make_approval_draft",return_value={"created":False,"blocked":"approval_cap_reached"}):
            result=A.recover_replacement_contacts(self.c,current=self.clock)
        self.assertEqual(result["items"][0]["next_check"],"2026-10-23 15:10:00")
        self.assertEqual(self.c.execute("SELECT kind FROM tasks").fetchone()[0],"waiting")

    def test_failed_lookup_has_backoff_instead_of_every_cycle(self):
        self.c.execute("DELETE FROM contacts WHERE id='NEW'");self.c.commit()
        with patch.object(R,"research_customer_contacts",return_value={"status":"needs_manual_review"}) as research:
            result=A.recover_replacement_contacts(self.c,current=self.clock)
            again=A.recover_replacement_contacts(self.c,current=self.clock+dt.timedelta(minutes=10))
        self.assertEqual(research.call_count,1)
        self.assertEqual(result["items"][0]["next_check"],"2026-10-23 21:00:00")
        self.assertEqual(again["items"],[])


class QueueTraversalTests(unittest.TestCase):
    def test_ineligible_head_does_not_hide_later_candidate(self):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        self.addCleanup(c.close)
        c.executescript("""
        CREATE TABLE customers(id TEXT,name TEXT,domain TEXT,customer_type TEXT,
            status TEXT,country TEXT,tz TEXT,excluded INTEGER,merged_into TEXT);
        CREATE TABLE contacts(id TEXT,customer_id TEXT,email TEXT,source TEXT,verify_result TEXT,
            email_mx INTEGER,verified_at TEXT,is_do_not_send INTEGER,
            role_class TEXT DEFAULT '采购',is_primary INTEGER DEFAULT 0);
        CREATE TABLE lanjing_history_links(lanjing_customer_id TEXT,legacy_customer_id TEXT);
        """)
        for n in range(7):
            c.execute("INSERT INTO customers VALUES(?,?,?,'masterbatch','待开发','India','Asia/Kolkata',0,NULL)",
                      (str(n),str(n),"buyer.example"))
            c.execute("INSERT INTO contacts(id,customer_id,email,source,verify_result,email_mx,verified_at,is_do_not_send) VALUES(?,?,?,'Agent官网研究:https://buyer.example','通过',1,'2026-10-23',0)",
                      (str(n),str(n),str(n)+"@buyer.example"))
            c.execute("INSERT INTO lanjing_history_links VALUES(?,?)",(str(n),str(n)))
        with patch.object(V,"_customer_eligible",side_effect=lambda conn,contact,*_:contact["id"]=="6"):
            rows=V._rows(c,unverified=False,limit=1)
        self.assertEqual([r[0]["id"] for r in rows],["6"])


if __name__=="__main__":
    unittest.main()
