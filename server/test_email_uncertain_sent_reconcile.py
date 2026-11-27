"""Only synthetic messages and mocked Email MCP evidence. Never sends mail."""
import json
import sqlite3
import unittest
from unittest.mock import patch

import email_uncertain_sent_reconcile as R


class SentUncertaintyReconcileTests(unittest.TestCase):
    def setUp(self):
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.addCleanup(self.c.close)
        self.c.executescript("""
           CREATE TABLE email_outbox(
              id TEXT PRIMARY KEY,customer_id TEXT,to_addr TEXT,
              status TEXT,smtp_message_id TEXT,sent_at TEXT,
              ai_metadata_json TEXT,needs_attention INTEGER,updated_at TEXT);
           CREATE TABLE change_log(
              id INTEGER PRIMARY KEY AUTOINCREMENT,entity TEXT,entity_id TEXT,
              field TEXT,old_value TEXT,new_value TEXT,actor TEXT,reason TEXT,
              worker_run_id TEXT,evidence_json TEXT,changed_at TEXT);
        """)
        self.c.execute("""INSERT INTO email_outbox VALUES
          ('OLD-001','CUS-SYN','buyer@example.invalid','delivery_unconfirmed',
          '<original@test.invalid>',NULL,?,0,'2026-10-20')""",
          (json.dumps({"replacement_review_draft_id":"NEW-002"}),))
        self.c.execute("""INSERT INTO email_outbox VALUES
          ('NEW-002','CUS-SYN','buyer@example.invalid','sent',
          '<new@test.invalid>','2026-10-23 09:00:00','{}',0,'2026-10-23')""")
        self.c.commit()

    @staticmethod
    def _job(mid):
        return {
            "external_id":mid,
            "smtp_message_id":"<original@test.invalid>" if mid=="OLD-001"
                              else "<new@test.invalid>",
            "status":"failed" if mid=="OLD-001" else "sent"}

    @staticmethod
    def _search(*,folder,criterion,limit):
        found=("<new@test.invalid>" in criterion)
        return {"ok":True,"status":"history_search","folder":folder,
                "items":[{"message_id":"<new@test.invalid>"}] if found else []}

    def test_replacement_confirmed_original_remains_locked(self):
        row=self.c.execute("SELECT * FROM email_outbox WHERE id='OLD-001'").fetchone()
        with patch.object(R.EMC,"job",side_effect=self._job), \
             patch.object(R.EMC,"history_search",side_effect=self._search) as sent:
            out=R.reconcile_one(self.c,row)
        self.c.commit()
        self.assertEqual(out["conclusion"],"replacement_sent_confirmed")
        self.assertEqual(out["replacement_id"],"NEW-002")
        self.assertEqual(out["needs_attention"],0)
        self.assertEqual(sent.call_count,2)
        original=self.c.execute("SELECT * FROM email_outbox WHERE id='OLD-001'").fetchone()
        self.assertEqual(original["status"],"delivery_unconfirmed")
        self.assertIsNone(original["sent_at"])
        meta=json.loads(original["ai_metadata_json"])["delivery_sent_reconciliation"]
        self.assertTrue(meta["replacement_message_id_in_sent"])
        self.assertFalse(meta["original_message_id_in_sent"])
        with patch.object(R.EMC,"job") as broker:
            again=R.reconcile_one(self.c,original)
        self.assertEqual(again["skipped"],"recently_checked")
        broker.assert_not_called()

    def test_no_sent_proof_stays_uncertain_but_visible_to_human(self):
        self.c.execute(
            "UPDATE email_outbox SET ai_metadata_json='{}' WHERE id='OLD-001'")
        row=self.c.execute("SELECT * FROM email_outbox WHERE id='OLD-001'").fetchone()
        with patch.object(R.EMC,"job",side_effect=self._job), \
             patch.object(R.EMC,"history_search",side_effect=self._search):
            out=R.reconcile_one(self.c,row)
        self.assertEqual(out["conclusion"],"no_successful_sent_evidence")
        self.assertEqual(out["needs_attention"],1)
        original=self.c.execute("SELECT * FROM email_outbox WHERE id='OLD-001'").fetchone()
        self.assertEqual(original["status"],"delivery_unconfirmed")
        self.assertIsNone(original["sent_at"])
        info=json.loads(original["ai_metadata_json"])["delivery_sent_reconciliation"]
        self.assertTrue(info["no_sent_match_is_not_proof_of_non_delivery"])
        self.assertTrue(info["no_retry"])

    def test_mismatched_broker_or_malicious_sent_response_fails_closed(self):
        before=self.c.execute(
            "SELECT ai_metadata_json FROM email_outbox WHERE id='OLD-001'").fetchone()[0]
        with patch.object(R.EMC,"job",return_value={
            "external_id":"WRONG","smtp_message_id":"<original@test.invalid>"
        }):
            with self.assertRaises(ValueError):
                R.reconcile_one(self.c,self.c.execute(
                    "SELECT * FROM email_outbox WHERE id='OLD-001'").fetchone())
        self.assertEqual(before,self.c.execute(
            "SELECT ai_metadata_json FROM email_outbox WHERE id='OLD-001'").fetchone()[0])

    def test_absent_match_and_broker_status_not_sent_does_not_invent_resent(self):
        row=self.c.execute("SELECT * FROM email_outbox WHERE id='OLD-001'").fetchone()
        with patch.object(R.EMC,"job",side_effect=lambda mid:{
            "external_id":mid,
            "smtp_message_id":"<original@test.invalid>" if mid=="OLD-001"
                              else "<new@test.invalid>",
            "status":"failed"}), \
             patch.object(R.EMC,"history_search",side_effect=self._search):
            out=R.reconcile_one(self.c,row)
        self.assertEqual(out["conclusion"],"no_successful_sent_evidence")
        self.assertIsNone(out["replacement_id"])


if __name__=="__main__":
    unittest.main()
