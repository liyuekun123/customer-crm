"""M757 status-stratified readonly reconciliation synthetic tests."""
import sys
from pathlib import Path
import sqlite3
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m757_audit_mail_status_reconciliation_readonly as M
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m757_fake_")
        self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.crm=root/"crm.sqlite";self.alex=root/"alex.sqlite";self.iris=root/"iris.sqlite"
        with sqlite3.connect(self.crm) as c:
            c.execute("""CREATE TABLE email_outbox(status TEXT,approval_status TEXT,
            smtp_status TEXT,email_mcp_msgid TEXT,smtp_message_id TEXT,
            approved_content_hash TEXT,mailbox_account_id TEXT,delivery_status TEXT)""")
        for p in (self.alex,self.iris):
            with sqlite3.connect(p) as c:
                c.execute("""CREATE TABLE outbox(status TEXT,smtp_status TEXT,
                    msgid TEXT,external_id TEXT,smtp_message_id TEXT,sent_at TEXT)""")
    def test_empty_always_blocks(self):
        r=M.audit(self.crm,self.alex,self.iris)
        self.assertFalse(r["production_switch_ready"])
        self.assertFalse(r["can_send"])
    def test_status_stratification_and_matching(self):
        with sqlite3.connect(self.crm) as c:
            c.execute("""INSERT INTO email_outbox VALUES
                ('sent','approved','sent','fake-job','<fake@example.test>','hash',NULL,'sent')""")
            c.execute("""INSERT INTO email_outbox VALUES
                ('cancelled','revoked',NULL,NULL,NULL,NULL,NULL,NULL)""")
        with sqlite3.connect(self.alex) as c:
            c.execute("""INSERT INTO outbox VALUES
                ('sent','sent','fake-job','fake-ext','<fake@example.test>','2026-11-06')""")
        r=M.audit(self.crm,self.alex,self.iris)
        self.assertEqual(r["crm_remote_job_id_match_alex"],1)
        self.assertEqual(r["crm_smtp_id_match_alex"],1)
        self.assertEqual(r["crm_by_status"]["cancelled"]["missing_smtp_message_id"],1)
        self.assertNotIn("fake-job",str(r))
    def test_iris_is_separate_queue(self):
        with sqlite3.connect(self.iris) as c:
            c.execute("""INSERT INTO outbox VALUES
                ('sent','sent','iris-job','iris-ext','<iris@example.test>','2026-11-06')""")
        r=M.audit(self.crm,self.alex,self.iris)
        self.assertEqual(r["iris_by_status"]["sent"]["count"],1)
    def test_missing_iris_db_fails_closed(self):
        with self.assertRaises(FileNotFoundError):
            M.audit(self.crm,self.alex,Path(self.tmp.name)/"absent.sqlite")
if __name__=="__main__":unittest.main()
