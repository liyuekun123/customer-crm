"""M758 read-only uncertainty audit synthetic fixtures."""
import sys
from pathlib import Path
import sqlite3
import tempfile
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import m758_audit_delivery_uncertainty_readonly as M
class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="m758_fake_")
        self.addCleanup(self.tmp.cleanup)
        root=Path(self.tmp.name)
        self.crm=root/"crm.sqlite";self.alex=root/"alex.sqlite";self.iris=root/"iris.sqlite"
        with sqlite3.connect(self.crm) as c:
            c.execute("""CREATE TABLE email_outbox(status TEXT,email_mcp_msgid TEXT,
                smtp_message_id TEXT,smtp_status TEXT,delivery_status TEXT,
                approval_status TEXT,sales_owner_user_id TEXT,
                mailbox_account_id TEXT,sent_at TEXT)""")
        for p in (self.alex,self.iris):
            with sqlite3.connect(p) as c:
                c.execute("""CREATE TABLE outbox(msgid TEXT,status TEXT,smtp_message_id TEXT,
                    smtp_status TEXT,sent_at TEXT,last_attempt_at TEXT,error TEXT,
                    external_id TEXT)""")
    def test_empty_still_blocked(self):
        r=M.audit(self.crm,self.alex,self.iris)
        self.assertFalse(r["can_send"])
        self.assertTrue(r["iris_queue_zero_expected"])
    def test_uncertain_join_not_delivery_proof(self):
        with sqlite3.connect(self.crm) as c:
            c.execute("""INSERT INTO email_outbox VALUES
                ('delivery_unconfirmed','fake-job','<fake@example.test>',
                 'failed','unknown','revoked','alex',NULL,NULL)""")
        with sqlite3.connect(self.alex) as c:
            c.execute("""INSERT INTO outbox VALUES
                ('fake-job','failed','<fake@example.test>','failed',NULL,
                 '2026-11-06','fake error','fake-external')""")
        r=M.audit(self.crm,self.alex,self.iris)
        self.assertEqual(r["crm_delivery_unconfirmed"],1)
        self.assertTrue(r["uncertain_evidence"][0]["remote_job_match"])
        self.assertFalse(r["uncertain_evidence"][0]["evidence_is_independent_smtp_receipt"])
        self.assertNotIn("fake-job",str(r))
    def test_missing_queue_fail_closed(self):
        with self.assertRaises(FileNotFoundError):
            M.audit(self.crm,self.alex,Path(self.tmp.name)/"missing.sqlite")
if __name__=="__main__":unittest.main()
