"""M759 read-only SMTP failure hints must never authorize retry."""
import sys
from pathlib import Path
import sqlite3
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m759_audit_failed_smtp_phase_readonly as M
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m759_fake_")
        self.addCleanup(self.tmp.cleanup)
        self.crm=Path(self.tmp.name)/"crm.sqlite"
        self.alex=Path(self.tmp.name)/"alex.sqlite"
        with sqlite3.connect(self.crm) as c:
            c.execute("""CREATE TABLE email_outbox(email_mcp_msgid TEXT,
                smtp_message_id TEXT,status TEXT,smtp_status TEXT,approval_status TEXT)""")
        with sqlite3.connect(self.alex) as c:
            c.execute("""CREATE TABLE outbox(msgid TEXT,error TEXT,smtp_status TEXT,
                sent_at TEXT,last_attempt_at TEXT,recipient_results_json TEXT,
                status TEXT)""")
    def test_connection_hint_is_not_proof(self):
        self.assertEqual(M.classify_hint("SMTP connect failed"),"connection_stage_hint_unverified")
    def test_smtp_timeout_unknown(self):
        self.assertEqual(M.classify_hint("SMTP DATA timeout"),"smtp_transaction_or_transport_unknown")
    def test_unknown_error(self):
        self.assertEqual(M.classify_hint("some opaque failure"),"unclassified_unknown")
    def test_no_error(self):
        self.assertEqual(M.classify_hint(None),"no_error_detail")
    def test_fixture_no_auto_retry_even_connection_error(self):
        with sqlite3.connect(self.alex) as c:
            c.execute("""INSERT INTO outbox VALUES
                ('fictional-id','SMTP connect failed','failed',NULL,NULL,NULL,'failed')""")
        with sqlite3.connect(self.crm) as c:
            c.execute("""INSERT INTO email_outbox VALUES
                ('fictional-id','<fictional@example.test>','delivery_unconfirmed','failed','revoked')""")
        r=M.audit(self.crm,self.alex)
        self.assertEqual(r["uncertain_matching_failed_job"],1)
        self.assertEqual(r["safe_automatic_retry_count"],0)
        self.assertEqual(r["evidence_proven_pre_smtp"],0)
        self.assertFalse(r["can_send"])
    def test_missing_database_fails(self):
        with self.assertRaises(FileNotFoundError):
            M.audit(self.crm,Path(self.tmp.name)/"missing.sqlite")
if __name__=="__main__":unittest.main()
