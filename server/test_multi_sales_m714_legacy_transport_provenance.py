"""M714: synthetic CRM + physical queue proof, zero production I/O."""
import os
import json
import base64
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_legacy_transport_provenance_m714 as PROOF
import multi_sales_inbound_pipeline as PIPE

class LegacyProvenanceTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="m714_queue_")
        self.addCleanup(tmp.cleanup)
        self.crm=Path(tmp.name)/"crm.sqlite"
        self.queue=Path(tmp.name)/"physical.sqlite"
        self.pin=Path(tmp.name)/"pins.json"
        self.pin.write_text(json.dumps({
          "version":"m710-ed25519-imap-scan-v1",
          "accounts":{"acct":base64.b64encode(bytes(range(32))).decode("ascii")},
          "required_accounts":["acct"]}))
        with sqlite3.connect(self.crm) as db:
            db.executescript("""
            CREATE TABLE channel_accounts(
              id TEXT,company_id TEXT,channel TEXT,address_normalized TEXT,
              verification_status TEXT);
            CREATE TABLE mailbox_transport_profiles(
              mailbox_account_id TEXT,transport_key TEXT,status TEXT);
            CREATE TABLE crm_users(id TEXT,status TEXT,role TEXT);
            CREATE TABLE user_channel_bindings(
              user_id TEXT,account_id TEXT,active INTEGER,permission TEXT);
            CREATE TABLE customers(id TEXT,owner_user_id TEXT,excluded INT,merged_into TEXT);
            CREATE TABLE email_outbox(
              id TEXT,customer_id TEXT,status TEXT,mailbox_account_id TEXT,
              sales_owner_user_id TEXT,transport_job_account_id TEXT,
              smtp_message_id TEXT,email_mcp_msgid TEXT,content_hash TEXT,
              to_addr TEXT,cc TEXT);
            INSERT INTO channel_accounts VALUES(
              'acct','LANJING','email','alex@lanjingchemical.com','verified');
            INSERT INTO mailbox_transport_profiles VALUES(
              'acct','http://127.0.0.1:4192','ready');
            INSERT INTO crm_users VALUES('owner','active','admin');
            INSERT INTO user_channel_bindings VALUES('owner','acct',1,'owner');
            INSERT INTO customers VALUES('c1','owner',0,NULL);
            INSERT INTO email_outbox VALUES(
              'EML-01','c1','sent',NULL,'owner',NULL,
              '<unique@example.test>','wire-job','sha256-fixture',
              'buyer@example.test','cc@example.test');
            """)
        with sqlite3.connect(self.queue) as q:
            q.executescript("""
            CREATE TABLE outbox(external_id TEXT,msgid TEXT,status TEXT,
              smtp_message_id TEXT,request_hash TEXT,to_addr TEXT,cc TEXT);
            INSERT INTO outbox VALUES(
              'EML-01','wire-job','sent','<unique@example.test>',
              'sha256-fixture','buyer@example.test','cc@example.test');
            """)
        self.policy=patch.dict(os.environ,{
            "CRM_LEGACY_OUTBOUND_QUEUE_PROVENANCE_ENABLED":"1",
            "LANJING_IMAP_TRUSTED_KEYS_FILE":str(self.pin)})
        self.policy.start();self.addCleanup(self.policy.stop)
        self.route=patch.object(PROOF,"_ROUTES",{
            "http://127.0.0.1:4192":
            ("alex@lanjingchemical.com",self.queue)})
        self.route.start();self.addCleanup(self.route.stop)

    def conn(self):
        conn=sqlite3.connect(self.crm)
        conn.row_factory=sqlite3.Row
        return conn

    def row(self,db):
        return dict(db.execute("SELECT * FROM email_outbox").fetchone())

    def test_unique_smtp_evidence_allows_untagged_original_without_rewriting(self):
        with self.conn() as db:
            original,why=PIPE._original(
                db,account_id="acct",owner_user_id="owner",
                reference="<unique@example.test>")
            self.assertEqual(why,"verified_original")
            self.assertEqual(original["id"],"EML-01")
            self.assertIsNone(db.execute(
                "SELECT mailbox_account_id FROM email_outbox").fetchone()[0])

    def test_disabled_policy_retains_unmatched_legacy_reason(self):
        with patch.dict(os.environ,{
              "CRM_LEGACY_OUTBOUND_QUEUE_PROVENANCE_ENABLED":"0"}):
            with self.conn() as db:
                orig,why=PIPE._original(
                  db,account_id="acct",owner_user_id="owner",
                  reference="<unique@example.test>")
                self.assertIsNone(orig)
                self.assertEqual(why,"original_sender_mailbox_mismatch")

    def test_physical_proof_requires_strictly_signed_receiving_account(self):
        policy=json.loads(self.pin.read_text())
        policy["required_accounts"]=[]
        self.pin.write_text(json.dumps(policy))
        with self.conn() as db:
            self.assertFalse(PROOF.proves_original(
                db,account_id="acct",owner_user_id="owner",
                outbox=self.row(db)))

    def test_missing_owner_never_inferred_from_physical_sender(self):
        with self.conn() as db:
            db.execute("UPDATE email_outbox SET sales_owner_user_id=NULL")
            self.assertFalse(PROOF.proves_original(
                db,account_id="acct",owner_user_id="owner",
                outbox=self.row(db)))
            orig,why=PIPE._original(
                db,account_id="acct",owner_user_id="owner",
                reference="<unique@example.test>")
            self.assertIsNone(orig)
            self.assertEqual(why,"original_sender_mailbox_mismatch")

    def test_physical_queue_mismatch_never_falls_back_to_subject_or_recipient(self):
        for field,value in (
            ("msgid","other-job"),
            ("smtp_message_id","<other@example.test>"),
            ("request_hash","different"),
            ("to_addr","different@example.test"),
            ("cc","different@example.test"),
            ("status","pending"),
            ("external_id","EML-02"),
        ):
            with self.subTest(field=field),sqlite3.connect(self.queue) as q:
                q.execute(f"UPDATE outbox SET {field}=?",(value,))
                q.commit()
                with self.conn() as db:
                    self.assertFalse(PROOF.proves_original(
                        db,account_id="acct",owner_user_id="owner",
                        outbox=self.row(db)))
                q.execute(f"UPDATE outbox SET {field}=?",({
                    "msgid":"wire-job",
                    "smtp_message_id":"<unique@example.test>",
                    "request_hash":"sha256-fixture",
                    "to_addr":"buyer@example.test",
                    "cc":"cc@example.test",
                    "status":"sent","external_id":"EML-01",
                }[field],))

    def test_ambiguous_physical_queue_message_id_refused(self):
        with sqlite3.connect(self.queue) as q:
            q.execute("""INSERT INTO outbox VALUES(
                'other-id','job2','sent','<unique@example.test>',
                'another','other@example.test','')""")
        with self.conn() as db:
            self.assertFalse(PROOF.proves_original(
                db,account_id="acct",owner_user_id="owner",outbox=self.row(db)))

    def test_conflicting_account_owner_or_route_refused(self):
        with self.conn() as db:
            db.execute("UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4193'")
            self.assertFalse(PROOF.proves_original(
                db,account_id="acct",owner_user_id="owner",outbox=self.row(db)))
            with patch.dict(os.environ,{"CRM_4192_RETIRED":"1"}):
                self.assertTrue(PROOF.proves_original(
                    db,account_id="acct",owner_user_id="owner",outbox=self.row(db)))
            db.execute("UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4192'")
            db.execute("INSERT INTO crm_users VALUES('other','active','sales')")
            db.execute("INSERT INTO user_channel_bindings VALUES('other','acct',1,'owner')")
            self.assertFalse(PROOF.proves_original(
                db,account_id="acct",owner_user_id="owner",outbox=self.row(db)))

    def test_retired_profile_keeps_physical_queue_checks_and_rejects_other_routes(self):
        with self.conn() as db,patch.dict(os.environ,{"CRM_4192_RETIRED":"1"}):
            db.execute("UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:4193'")
            self.assertTrue(PROOF.proves_original(
                db,account_id="acct",owner_user_id="owner",outbox=self.row(db)))
            with sqlite3.connect(self.queue) as q:
                q.execute("UPDATE outbox SET request_hash='tampered'")
            self.assertFalse(PROOF.proves_original(
                db,account_id="acct",owner_user_id="owner",outbox=self.row(db)))
            db.execute("UPDATE mailbox_transport_profiles SET transport_key='http://127.0.0.1:9999'")
            self.assertFalse(PROOF.proves_original(
                db,account_id="acct",owner_user_id="owner",outbox=self.row(db)))

    def test_crm_two_originals_same_message_id_refused(self):
        with self.conn() as db:
            db.execute("""INSERT INTO email_outbox SELECT
              'EML-02',customer_id,status,mailbox_account_id,
              sales_owner_user_id,transport_job_account_id,smtp_message_id,
              email_mcp_msgid,content_hash,to_addr,cc
              FROM email_outbox WHERE id='EML-01'""")
            found,why=PIPE._original(
                db,account_id="acct",owner_user_id="owner",
                reference="<unique@example.test>")
            self.assertIsNone(found)
            self.assertEqual(why,"original_message_not_unique_or_missing")

    def test_other_employee_email_account_not_in_legacy_queue_route(self):
        with self.conn() as db:
            db.execute("INSERT INTO channel_accounts VALUES('iris','LANJING','email','iris@lanjingchemical.com','verified')")
            db.execute("INSERT INTO mailbox_transport_profiles VALUES('iris','http://127.0.0.1:4193','ready')")
            db.execute("INSERT INTO crm_users VALUES('iris-user','active','sales')")
            db.execute("INSERT INTO user_channel_bindings VALUES('iris-user','iris',1,'owner')")
            self.assertFalse(PROOF.proves_original(
                db,account_id="iris",owner_user_id="iris-user",
                outbox=self.row(db)))

if __name__=="__main__":
    unittest.main()
