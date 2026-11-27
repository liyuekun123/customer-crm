"""Synthetic production-yield regression: pending email is not a verified buyer.

Uses no real company, network calls, outbox edits or prospect discovery.
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import crm_contact_research_service as RESEARCH
import lanjing_existing_remediation_service as WORK

class RetainedYieldTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=str(Path(self.temp.name)/"retained.db")
        c=db.get_conn(self.path)
        db.init_db(c)
        c.execute("""INSERT INTO customers
           (id,name,domain,country,status,created_at,updated_at)
           VALUES('CUS-DEMO','Synthetic Polymer','synthetic-polymer.test',
             'Germany','待开发','now','now')""")
        c.execute("""INSERT INTO tasks
           (id,customer_id,task_type,kind,priority,status,processing_state,
            due_date,is_send,auto_policy,created_at,updated_at)
           VALUES('TSK-DEMO','CUS-DEMO',?,'action','A','open','research_due',
                  '2026-10-22 09:00:00',0,'human_review','now','now')""",
           (WORK.CONTACT,))
        c.commit()
        c.close()

    def _conn(self):
        c=sqlite3.connect(self.path)
        c.row_factory=sqlite3.Row
        return c

    def _run(self,contact_research):
        with patch.object(WORK.SCOPE,"active_company",return_value="LANJING"),\
             patch.object(WORK,"get_conn",side_effect=self._conn),\
             patch.object(WORK,"plan",return_value={"created_count":0}),\
             patch.object(WORK.TASK_SCHEDULER,"_history_signal_map",return_value={}):
            return WORK.run_batch(limit=1,contact_research=contact_research)

    def test_generic_official_mailbox_is_candidate_not_completion(self):
        def research(conn,cid,**kwargs):
            conn.execute(
                """INSERT INTO contacts(
                     id,customer_id,email,source,verify_result,verify_note,
                     is_do_not_send)
                   VALUES('CON-DEMO','CUS-DEMO','info@synthetic-polymer.test',?,
                          '待核验',?,1)""",
                (RESEARCH.SOURCE_PREFIX+":https://synthetic-polymer.test/contact",
                 RESEARCH.PENDING_VERIFY_NOTE))
            return {"status":"contact_candidate_pending_verification",
                    "actionable_created_count":1,
                    "pending_research_candidate_count":1,"created_count":1}
        # Only an explicitly verified MX result may finish research.
        # Isolate all network-dependent validators in the engineering test.
        with patch.object(WORK,"_verify_staged_contact_for_recovery",
                          return_value={"status":"candidate_verification_pending",
                                        "verified_contact_count":0}):
            result=self._run(research)
        self.assertEqual(result["processed"],1)
        self.assertEqual(result["pending_candidate_results"],1)
        self.assertEqual(result["verified_contact_completions"],0)
        with self._conn() as conn:
            t=conn.execute("SELECT status,processing_state FROM tasks WHERE id='TSK-DEMO'").fetchone()
            self.assertEqual(tuple(t),("open","research_retry"))
            row=conn.execute("SELECT verify_result,is_do_not_send FROM contacts").fetchone()
            self.assertEqual(tuple(row),("待核验",1))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_repair_old_false_done_is_idempotent_and_preserves_daily_count(self):
        with self._conn() as c:
            c.execute("""UPDATE tasks SET status='done',processing_state='research_evidence_ready',
                         note='Worker公开证据：pending',
                         last_worker_at='2026-10-27 08:11:00'
                         WHERE id='TSK-DEMO'""")
            c.commit()
            self.assertEqual(WORK.repair_false_contact_completion(c,apply=False)["count"],1)
            self.assertEqual(c.execute("SELECT status FROM tasks WHERE id='TSK-DEMO'").fetchone()[0],"done")
            self.assertEqual(WORK.repair_false_contact_completion(c,apply=True)["count"],1)
            self.assertEqual(WORK.repair_false_contact_completion(c,apply=True)["count"],0)
            row=c.execute("SELECT status,processing_state,is_send,last_worker_at FROM tasks WHERE id='TSK-DEMO'").fetchone()
            self.assertEqual(tuple(row),("open","research_retry",0,"2026-10-27 08:11:00"))
            self.assertEqual(conn_count(c,'email_outbox'),0)

    def test_previous_32_work_items_no_longer_stop_valid_due_research(self):
        with patch.object(WORK.SCOPE,"active_company",return_value="LANJING"),\
             patch.object(WORK,"get_conn",side_effect=self._conn),\
             patch.object(WORK.TASK_SCHEDULER,"used_today",return_value=32),\
             patch.object(WORK.TASK_SCHEDULER,"daily_max",return_value=None),\
             patch.object(WORK,"plan",return_value={"created_count":0}),\
             patch.object(WORK.TASK_SCHEDULER,"_history_signal_map",return_value={}):
            result=WORK.run_batch(limit=2,contact_research=lambda *a,**k:
                                  {"status":"needs_review"})
        self.assertEqual(result["processed"],1)
        self.assertEqual(result["planned"],0)
        with self._conn() as c:
            self.assertEqual(conn_count(c,'tasks'),1)
            self.assertEqual(conn_count(c,'email_outbox'),0)
            self.assertEqual(c.execute(
                "SELECT processing_state FROM tasks WHERE id='TSK-DEMO'"
            ).fetchone()[0],"research_retry")

    def test_pending_candidates_use_mx_preflight_not_another_site_search(self):
        with self._conn() as c:
            c.execute("""UPDATE tasks SET processing_state='research_retry',
                        attempt_index=1,due_date='2026-10-22 09:00:00'
                        WHERE id='TSK-DEMO'""")
            c.execute("""INSERT INTO contacts(
                        id,customer_id,email,source,verify_result,verify_note,
                        is_do_not_send)
                        VALUES('CON-DEMO','CUS-DEMO','info@synthetic-polymer.test',?,
                        '待核验',?,1)""",
                (RESEARCH.SOURCE_PREFIX+":https://synthetic-polymer.test/contact",
                 RESEARCH.PENDING_VERIFY_NOTE))
            c.commit()
        def verification(conn,task):
            conn.execute("""UPDATE contacts SET verify_result='通过',email_mx=1,
                  verified_at='now',is_do_not_send=0 WHERE id='CON-DEMO'""")
            return {"status":"verified_company_gateway_only",
                    "verified_contact_count":1,
                    "verified_named_buyer_count":0}
        with patch.object(WORK,"_verify_staged_contact_for_recovery",side_effect=verification):
            result=self._run(lambda *_a,**_k:self.fail("should not call website"))
        self.assertEqual(result["verified_contact_completions"],1)
        with self._conn() as c:
            row=c.execute("SELECT status,processing_state FROM tasks WHERE id='TSK-DEMO'").fetchone()
            self.assertEqual(tuple(row),("done","research_evidence_ready"))
            self.assertEqual(conn_count(c,'email_outbox'),0)

    def test_official_info_gateway_verified_during_same_worker_cycle(self):
        def official_gateway(conn,cid,**kwargs):
            conn.execute(
                """INSERT INTO contacts(
                    id,customer_id,email,source,verify_result,verify_note,
                    is_do_not_send)
                VALUES('CON-GATEWAY','CUS-DEMO','info@synthetic-polymer.test',?,
                       '待核验',?,1)""",
                (RESEARCH.SOURCE_PREFIX+":https://synthetic-polymer.test/contact",
                 RESEARCH.PENDING_VERIFY_NOTE))
            return {"status":"contact_candidate_pending_verification",
                    "actionable_created_count":1,"pending_research_candidate_count":1}
        def independently_verify(conn,task):
            conn.execute(
                """UPDATE contacts SET verify_result='通过',email_mx=1,
                   verified_at='2026-10-27 10:00:00',is_do_not_send=0
                   WHERE id='CON-GATEWAY'""")
            return {"status":"verified_company_gateway_only",
                    "verified_contact_count":1,"verified_named_buyer_count":0}
        with patch.object(WORK,"_verify_staged_contact_for_recovery",
                          side_effect=independently_verify) as mx:
            result=self._run(official_gateway)
        self.assertEqual(mx.call_count,1)
        self.assertEqual(result["verified_contact_completions"],1)
        with self._conn() as conn:
            self.assertEqual(tuple(conn.execute(
                "SELECT status,processing_state FROM tasks").fetchone()),
                ("done","research_evidence_ready"))
            self.assertEqual(conn_count(conn,"email_outbox"),0)

    def test_ai_research_routes_and_pauses_after_exhaustion(self):
        review={"status":"reviewed","decision":"relevant_buyer",
                "confidence":0.95,"grounded_evidence_refs":[
                    {"source_url":"https://synthetic-polymer.test/",
                     "excerpt":"Polymer compounding plant"}]}
        task={"domain":"synthetic-polymer.test"}
        research={"ai_semantic_review":review}
        self.assertEqual(WORK._contact_next_action(task,research,1),
                         "find_named_buyer_then_official_gateway")
        self.assertEqual(WORK._contact_next_action(task,research,3),
                         "exhausted_official_channels_review")
        self.assertEqual(WORK._contact_next_action(task,{
            "ai_semantic_review":{**review,"decision":"nonbuyer",
               "confidence":0.94}},1),"pause_low_fit_review")
        self.assertEqual(WORK._contact_next_action(task,{
            "pending_research_candidate_count":1},1),
            "verify_official_referral_or_buyer")

def conn_count(c,table):
    return c.execute("SELECT COUNT(*) FROM "+table).fetchone()[0]

if __name__=="__main__":unittest.main()
