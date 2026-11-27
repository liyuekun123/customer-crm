"""M716: signed legacy outbox reply/bounce E2E, *synthetic* data only.

Mocks two account-bound IMAP streams and an independent physical SMTP queue.
No real Hostinger, no production database, no real buyers and no SMTP send.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_legacy_imap_cutover_m713 as CUTOVER
import multi_sales_legacy_transport_provenance_m714 as LEGACY
import multi_sales_inbound_worker as WORKER
import multi_sales_mailbox as MAIL
import multi_sales_inbound_review as REVIEW
import test_multi_sales_m711_signed_live_inbound_pipeline as BASE


class SignedLegacyInboundBusinessTests(unittest.TestCase):
    def setUp(self):
        fixture=BASE.SignedAccountWorkerTests(
            "test_real_worker_signed_reply_is_applied_once_with_audit_provenance")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.signed=fixture
        self.data=fixture.fixture
        temp=tempfile.TemporaryDirectory(prefix="m716_fake_legacy_queue_")
        self.addCleanup(temp.cleanup)
        self.physical=Path(temp.name)/"synthetic_physical_outbox.db"
        with sqlite3.connect(self.physical) as physical:
            physical.execute("""CREATE TABLE outbox (
                external_id TEXT,msgid TEXT,status TEXT,smtp_message_id TEXT,
                request_hash TEXT,to_addr TEXT,cc TEXT)""")
            physical.execute("""INSERT INTO outbox VALUES(
                'E-b','legacy-wire-job','sent','<out-b@lanjing.test>',
                'legacy-request-hash','bbuyer@example.test',NULL)""")
        with self.data.conn() as conn:
            conn.execute("""UPDATE channel_accounts SET enabled=0
                WHERE id='mail_b'""")
            conn.execute("""UPDATE mailbox_transport_profiles
                SET transport_key='http://127.0.0.1:4192'
                WHERE mailbox_account_id='mail_b'""")
            conn.execute("""UPDATE email_outbox SET
                mailbox_account_id=NULL,transport_job_account_id=NULL,
                email_mcp_msgid='legacy-wire-job',
                content_hash='legacy-request-hash'
                WHERE id='E-b'""")
            for stream in ("replies","bounces"):
                conn.execute("""INSERT INTO email_sync_state(
                    scope,folder,uidvalidity,last_uid)
                    VALUES(?,'INBOX','gen-b',10)""",
                    (f"{stream}:INBOX:b@lanjingchemical.com",))
                conn.execute("""INSERT INTO email_account_sync_cursors(
                    account_id,stream,folder,uidvalidity,last_uid)
                    VALUES('mail_b',?,'INBOX','gen-b',10)""",
                    (stream,))
            conn.commit()
        config=patch.dict(os.environ,{
            "CRM_MAILBOX_ID":"b@lanjingchemical.com",
            "CRM_LEGACY_INBOUND_CUTOVER_ACCOUNT_ID":"mail_b",
            "CRM_LEGACY_OUTBOUND_QUEUE_PROVENANCE_ENABLED":"1",
            "CRM_MULTI_INBOUND_STREAMS":"replies,bounces",
            "EMAIL_REPLY_FOLDER":"INBOX",
            "EMAIL_BOUNCE_FOLDER":"INBOX",
        })
        config.start();self.addCleanup(config.stop)
        routes=patch.object(LEGACY,"_ROUTES",{
            "http://127.0.0.1:4192":
            ("b@lanjingchemical.com",self.physical)})
        routes.start();self.addCleanup(routes.stop)

    def mailbox(self,records,*,unsigned=False,mutate=False):
        wrapped=self.signed.bridge(records,unsigned=unsigned,mutate=mutate)
        return MAIL.EmailAccountTransport(
            transport=wrapped.transport,allowed_ports={4192})

    def run_scan(self,records,stream="replies",**kwargs):
        return WORKER.run_one(
            owner_user_id="usr_b",account_id="mail_b",stream=stream,
            conn_factory=self.data.conn,
            transport=self.mailbox(records,**kwargs),
            worker_id="m716-synthetic-legacy")

    def test_verified_legacy_reply_is_signed_applied_once_without_outbox_backfill(self):
        with self.data.conn() as conn:
            self.assertTrue(CUTOVER.assess(conn,"mail_b")["ok"])
        reply=self.data.source.reply("b",uid="11",message="signed-legacy")
        run=self.run_scan([reply])
        self.assertTrue(run["ok"],run)
        self.assertTrue(run["attestation_verified"])
        self.assertEqual(run["applied"],1)
        self.assertEqual(run["quarantined"],0)
        with self.data.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT status FROM customers WHERE id='C-b'").fetchone()[0],
                "已回复")
            self.assertEqual(conn.execute(
                "SELECT mailbox_account_id FROM email_outbox WHERE id='E-b'"
            ).fetchone()[0],None)
            inbound=conn.execute(
                "SELECT mailbox_account_id FROM email_inbound").fetchone()
            self.assertEqual(inbound[0],"mail_b")
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_account_message_receipts "
                "WHERE account_id='mail_b' AND stream='replies'").fetchone()[0],1)
        second=self.run_scan([reply])
        self.assertTrue(second["ok"],second)
        self.assertEqual(second["applied"],0)
        with self.data.conn() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM email_inbound").fetchone()[0],1)

    def test_original_owner_missing_stays_in_owner_review_not_customer_status(self):
        with self.data.conn() as conn:
            conn.execute("UPDATE email_outbox SET sales_owner_user_id=NULL WHERE id='E-b'")
            conn.commit()
        reply=self.data.source.reply("b",uid="11",message="historical-unknown-owner")
        result=self.run_scan([reply])
        self.assertTrue(result["ok"],result)
        self.assertEqual((result["applied"],result["quarantined"]),(0,1))
        with self.data.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT status FROM customers WHERE id='C-b'").fetchone()[0],"待跟进")
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_inbound").fetchone()[0],0)
            row=conn.execute("""SELECT account_id,assigned_user_id,reason
                FROM email_account_inbound_review""").fetchone()
            self.assertEqual(tuple(row),(
                "mail_b","usr_b","original_sender_mailbox_mismatch"))
            assigned=REVIEW.list_assigned(conn,"usr_b")
            self.assertEqual(len(assigned),1)
            self.assertTrue(assigned[0]["imap_receipt_signed"])
            self.assertEqual(REVIEW.list_assigned(conn,"usr_c"),[])

    def test_independent_physical_queue_mismatch_quarantines_no_owner_transfer(self):
        with sqlite3.connect(self.physical) as queue:
            queue.execute("UPDATE outbox SET request_hash='tampered-hash'")
        reply=self.data.source.reply("b",uid="11",message="physical-hash-conflict")
        result=self.run_scan([reply])
        self.assertEqual(result["quarantined"],1,result)
        with self.data.conn() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM email_inbound").fetchone()[0],0)
            self.assertEqual(conn.execute(
                "SELECT status FROM customers WHERE id='C-b'").fetchone()[0],"待跟进")

    def test_unsigned_legacy_scan_refused_without_receipt_or_cursor_movement(self):
        reply=self.data.source.reply("b",uid="11",message="unsigned-injection")
        result=self.run_scan([reply],unsigned=True)
        self.assertEqual(result["status"],"error",result)
        with self.data.conn() as conn:
            self.assertEqual(conn.execute("""SELECT last_uid
                FROM email_account_sync_cursors
                WHERE account_id='mail_b' AND stream='replies'""").fetchone()[0],10)
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM email_account_inbound_review").fetchone()[0],0)
            self.assertEqual(conn.execute("SELECT count(*) FROM email_inbound").fetchone()[0],0)

    def test_signed_bounce_from_legacy_original_applies_only_matching_contact(self):
        evidence={"uid":"11","kind":"bounce","bounces":[{
            "original_message_id":"<out-b@lanjing.test>",
            "recipient":"bbuyer@example.test",
            "original_recipient_confirmed":True,"action":"failed",
            "status_code":"5.1.1","diagnostic":"550 5.1.1 user unknown",
            "bounced_at":"2026-11-04 10:00:00",
        }]}
        result=self.run_scan([evidence],stream="bounces")
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["applied"],1,result)
        with self.data.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT mailbox_account_id FROM email_bounces").fetchone()[0],"mail_b")
            self.assertEqual(conn.execute(
                "SELECT is_do_not_send FROM contacts WHERE id='CT-b'").fetchone()[0],1)
            self.assertEqual(conn.execute(
                "SELECT is_do_not_send FROM contacts WHERE id='CT-c'").fetchone()[0],0)
            self.assertIsNone(conn.execute(
                "SELECT mailbox_account_id FROM email_outbox WHERE id='E-b'").fetchone()[0])

if __name__=="__main__":
    unittest.main()
