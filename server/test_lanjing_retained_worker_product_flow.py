"""Synthetic retained-account Worker integration: website evidence and failure backoff."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import db
import lanjing_existing_remediation_service as WORKER

class RetainedProductWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=str(Path(self.temp.name)/"crm.db")
        conn=db.get_conn(self.path)
        db.init_db(conn)
        conn.execute("""INSERT INTO customers
          (id,name,domain,country,status,excluded,created_at,updated_at)
          VALUES('CUS-DEMO','Demo Polymer Lab','demo-polymer.example','德国',
                 '待开发',0,'now','now')""")
        conn.execute("""INSERT INTO contacts
          (id,customer_id,email,verify_result,email_mx,verified_at,is_do_not_send)
          VALUES('CON-DEMO','CUS-DEMO','buyer@demo-polymer.example','通过',1,'now',0)""")
        conn.execute("""INSERT INTO tasks
           (id,customer_id,task_type,due_date,kind,priority,status,is_send,
            processing_state,created_at,updated_at)
            VALUES('TSK-PROD','CUS-DEMO',?,'2026-10-22 09:00:00',
             'action','A','open',0,'research_due','now','now')""",
             (WORKER.PRODUCT,))
        conn.commit();conn.close()

    def _open(self):
        conn=sqlite3.connect(self.path)
        conn.row_factory=sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _site(_domain,_catalog,**_kwargs):
        return {"pages":[{"url":"https://demo-polymer.example/products",
                  "page_type":"products",
                  "text":"Polymer antioxidant AO-168 is in our product portfolio for polypropylene."}]}

    def _run(self,site,review=None):
        if review is None:
            review={"status":"reviewed","called":True,
                    "decision":"relevant_buyer","confidence":0.92,
                    "grounded_evidence_refs":[{
                        "source_url":"https://demo-polymer.example/products",
                        "excerpt":"polymer antioxidant AO-168"}]}
        with patch.object(WORKER.SCOPE,"active_company",return_value="LANJING"),\
             patch.object(WORKER,"get_conn",side_effect=self._open),\
             patch.object(WORKER,"_ai_semantic_evidence_review",
                          return_value=review),\
             patch.object(WORKER.TASK_SCHEDULER,"_history_signal_map",return_value={}):
            return WORKER.run_batch(limit=1,searcher=lambda *_a,**_kw:[],
                                    site_research=site)

    def test_site_evidence_is_written_without_new_contact_or_outbound(self):
        result=self._run(self._site)
        self.assertEqual(result["processed"],1)
        conn=self._open()
        rows=[dict(x) for x in conn.execute(
            "SELECT product_code,match_type,confidence,source_url FROM lanjing_retained_product_evidence")]
        self.assertTrue(any(x["product_code"]=="AO-168" for x in rows))
        state=conn.execute("SELECT status,processing_state FROM tasks WHERE id='TSK-PROD'").fetchone()
        self.assertEqual(tuple(state),("done","product_evidence_for_review"))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],1)
        self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0],"ok")
        conn.close()

    def test_quota_wait_preserves_due_task_and_source_evidence(self):
        result=self._run(self._site,review={"status":"provider_quota_wait","called":False})
        self.assertEqual(result["processed"],0)
        self.assertEqual(result["results"][0]["status"],"provider_quota_wait")
        with self._open() as conn:
            row=conn.execute("SELECT status,processing_state,attempt_index,due_date FROM tasks WHERE id='TSK-PROD'").fetchone()
            self.assertEqual(tuple(row),("open","research_due",None,"2026-10-22 09:00:00"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
            self.assertGreater(conn.execute("SELECT COUNT(*) FROM lanjing_retained_product_evidence").fetchone()[0],0)
        self.assertEqual(self._run(self._site)["processed"],1)

    def test_failed_product_parser_is_delayed_instead_of_spinning(self):
        with patch.object(WORKER.PRODUCT_EVIDENCE,"evaluate",side_effect=RuntimeError("offline")):
            result=self._run(self._site)
        self.assertEqual(result["processed"],1)
        conn=self._open()
        state=conn.execute("SELECT processing_state,attempt_index,last_worker_at,due_date "
                           "FROM tasks WHERE id='TSK-PROD'").fetchone()
        self.assertEqual(state["processing_state"],"research_retry")
        self.assertEqual(state["attempt_index"],1)
        self.assertTrue(state["last_worker_at"])
        self.assertGreater(state["due_date"][:10],"2026-10-22")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        conn.close()

    def test_grade_mention_without_positive_provider_does_not_finish_research(self):
        self._run(self._site,review={"status":"needs_source_anchoring",
                                   "called":True,"decision":"relevant_buyer",
                                   "confidence":0.95,
                                   "grounded_evidence_refs":[]})
        with self._open() as conn:
            row=conn.execute("SELECT status,processing_state FROM tasks "
                             "WHERE id='TSK-PROD'").fetchone()
            self.assertEqual(tuple(row),("open","research_retry"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM email_outbox"
                                          ).fetchone()[0],0)

if __name__=="__main__":unittest.main()
