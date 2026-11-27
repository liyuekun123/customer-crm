"""M714 diagnostic: only aggregate metadata; synthetic CRM and SMTP queue."""
import base64
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts import audit_legacy_email_handoff_m714 as REPORT

class AuditFixtureTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix="m714_audit_")
        self.addCleanup(temp.cleanup)
        self.crm=Path(temp.name)/"crm.sqlite"
        self.physical=Path(temp.name)/"physical.sqlite"
        self.keys=Path(temp.name)/"keys.json"
        self.keys.write_text(json.dumps({
          "version":"m710-ed25519-imap-scan-v1",
          "accounts":{REPORT.ACCOUNT:base64.b64encode(bytes(range(32))).decode()},
          "required_accounts":[]}))
        with sqlite3.connect(self.crm) as c:
            c.executescript("""
            CREATE TABLE channel_accounts (id TEXT,company_id TEXT,channel TEXT,
              address_normalized TEXT,enabled INTEGER,verification_status TEXT);
            CREATE TABLE mailbox_transport_profiles (
              mailbox_account_id TEXT,transport_key TEXT,status TEXT);
            CREATE TABLE user_channel_bindings (
              user_id TEXT,account_id TEXT,active INTEGER,permission TEXT);
            CREATE TABLE crm_users(id TEXT,status TEXT,role TEXT);
            CREATE TABLE email_outbox (
              id TEXT,status TEXT,sales_owner_user_id TEXT,
              mailbox_account_id TEXT,smtp_message_id TEXT,
              email_mcp_msgid TEXT,content_hash TEXT,to_addr TEXT,cc TEXT,
              customer_id TEXT);
            CREATE TABLE customers(id TEXT,owner_user_id TEXT,excluded INTEGER,
              merged_into TEXT);
            CREATE TABLE email_sync_state(scope TEXT,folder TEXT,
              uidvalidity TEXT,last_uid INT,last_sync_at TEXT,last_error TEXT);
            CREATE TABLE email_account_sync_cursors(account_id TEXT,
              stream TEXT,folder TEXT,uidvalidity TEXT,last_uid INT);
            CREATE TABLE email_account_sync_leases(
              account_id TEXT, lease_token TEXT,lease_expires_at INTEGER);
            INSERT INTO channel_accounts VALUES
              ('mail_alex_lanjing','LANJING','email',
               'alex@lanjingchemical.com',0,'verified');
            INSERT INTO mailbox_transport_profiles VALUES
              ('mail_alex_lanjing','http://127.0.0.1:4192','ready');
            INSERT INTO user_channel_bindings VALUES
              ('usr_alex','mail_alex_lanjing',1,'owner');
            INSERT INTO crm_users VALUES('usr_alex','active','admin');
            INSERT INTO customers VALUES('c1','usr_alex',0,NULL);
            INSERT INTO customers VALUES('c2','usr_alex',0,NULL);
            INSERT INTO email_outbox VALUES
              ('EML-1','sent','usr_alex',NULL,'<a@demo.test>','job1','hash1',
                'buyer1@demo.test','', 'c1'),
              ('EML-2','sent',NULL,NULL,'<b@demo.test>','job2','hash2',
                'buyer2@demo.test','', 'c2');
            INSERT INTO email_sync_state VALUES
              ('replies:INBOX:alex@lanjingchemical.com','INBOX',
                'gen-99',43,'2026-11-04 14:15:00',NULL),
              ('bounces:INBOX:alex@lanjingchemical.com','INBOX',
                'gen-99',43,'2026-11-04 14:15:00',NULL);
            """)
        with sqlite3.connect(self.physical) as q:
            q.executescript("""
            CREATE TABLE outbox (external_id TEXT,msgid TEXT,
              smtp_message_id TEXT,request_hash TEXT,to_addr TEXT,
              cc TEXT,status TEXT);
            INSERT INTO outbox VALUES
              ('EML-1','job1','<a@demo.test>','hash1',
               'buyer1@demo.test','','sent'),
              ('EML-2','job2','<b@demo.test>','hash2',
               'buyer2@demo.test','','sent');
            """)
        self.health={"ok":True,"mailbox_id":REPORT.MAIL,
                     "company_id":"LANJING",
                     "imap_attestation":{"signing_ready":True}}

    def run_audit(self):
        return REPORT.audit(crm=self.crm,queue=self.physical,trust=self.keys,
                            probe=self.health)

    def test_aggregate_proof_does_not_assign_missing_owner(self):
        output=self.run_audit()
        self.assertTrue(output["read_only"])
        self.assertEqual(output["counts"]["exact_physical_smtp_proven"],2)
        self.assertEqual(output["counts"]["owner_and_customer_proven_candidates"],1)
        self.assertEqual(output["counts"]["owner_or_customer_insufficient"],1)
        self.assertFalse(output["production_cutover_completed"])
        self.assertIn("alex_signed_scan_not_enforced",
                      output["remaining_requirements"])
        self.assertIn("offline_quiescence_and_atomic_handoff_not_completed",
                      output["remaining_requirements"])
        with sqlite3.connect(self.crm) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],2)
            self.assertEqual(c.execute(
                "SELECT count(*) FROM email_account_sync_cursors").fetchone()[0],0)

    def test_fully_signed_cursors_still_require_offline_quiescence(self):
        policy=json.loads(self.keys.read_text())
        policy["required_accounts"]=[REPORT.ACCOUNT]
        self.keys.write_text(json.dumps(policy))
        with sqlite3.connect(self.crm) as c:
            c.executemany(
              "INSERT INTO email_account_sync_cursors VALUES(?,?,?,?,?)",
              [(REPORT.ACCOUNT,stream,"INBOX","gen-99",43)
               for stream in ("replies","bounces")])
        output=self.run_audit()
        self.assertTrue(output["signed_receipt_required"])
        self.assertEqual(output["remaining_requirements"],
                         ["offline_quiescence_and_atomic_handoff_not_completed"])

    def test_missing_owner_binding_is_reported_not_crash_or_auto_assign(self):
        with sqlite3.connect(self.crm) as c:
            c.execute("DELETE FROM user_channel_bindings")
        output=self.run_audit()
        self.assertFalse(output["formal_mailbox_verified"])
        self.assertNotIn("owner_and_customer_proven_candidates",output["counts"])
        self.assertEqual(output["counts"]["owner_or_customer_insufficient"],2)

if __name__=="__main__":
    unittest.main()
