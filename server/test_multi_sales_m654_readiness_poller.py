"""M6-54 isolated readiness and personal receipt scanner regression tests."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_personal_readiness_m654 as READINESS
import multi_sales_personal_receipt_poller_m654 as POLLER
from test_multi_sales_m642_personal_readiness import IrisPersonalReadinessTests,IRIS
from test_multi_sales_m653_delivery_writer import PersonalDeliveryTwoLedgerTests,RECEIPT_KEY


class M654ReadinessTests(unittest.TestCase):
    def setUp(self):
        seed=IrisPersonalReadinessTests("test_disabled_email_keeps_clear_independent_blockers_no_send")
        seed.setUp()
        self.addCleanup(seed.doCleanups)
        self.seed=seed

    def test_readiness_never_grants_outbound(self):
        result=READINESS.inspect(self.seed.db,IRIS,"mail_iris_mock",health=self.seed.health)
        self.assertFalse(result["can_send"])
        self.assertFalse(result["can_approve"])
        self.assertTrue(result["read_only"])
        self.assertEqual(result["reconcile_candidates"],0)


class M654ReceiptTests(unittest.TestCase):
    def setUp(self):
        seed=PersonalDeliveryTwoLedgerTests("test_receipt_pending_does_not_create_outbound_or_event")
        seed.setUp()
        self.addCleanup(seed.doCleanups)
        self.seed=seed
        self.flags=patch.dict(os.environ,{"CRM_PERSONAL_RECEIPT_POLL_ENABLED":"1"})
        self.flags.start()
        self.addCleanup(self.flags.stop)

    def test_signed_read_only_queue_poll(self):
        self.seed.remote(status="sent",sent_at="2035-11-15 09:00:31",
                         smtp_message_id="<fictional@example.test>",smtp_status="sent")
        result=POLLER.scan_batch(self.seed.db,transport=self.seed.inner.transport,
                                  receipt_key=RECEIPT_KEY)
        self.assertEqual(result["checked"],1)
        self.assertEqual(result["changed"],1)
        self.assertEqual(self.seed.outbox()["status"],"sent")

    def test_gate_off_does_not_access_queue(self):
        with patch.dict(os.environ,{"CRM_PERSONAL_RECEIPT_POLL_ENABLED":"0"}):
            self.assertEqual(POLLER.candidates(self.seed.db),[])
            self.assertFalse(POLLER.start(self.seed.db))

    def test_unified_alex_handoff_is_polled_only_after_cutover(self):
        with tempfile.TemporaryDirectory(prefix='synthetic_unified_poll_') as root:
            path=Path(root)/'synthetic.sqlite'
            conn=sqlite3.connect(path)
            conn.executescript('''
                CREATE TABLE channel_accounts(id TEXT,company_id TEXT,channel TEXT,
                    address_normalized TEXT);
                CREATE TABLE mailbox_transport_profiles(mailbox_account_id TEXT,transport_key TEXT);
                CREATE TABLE email_outbox(id TEXT,status TEXT,sales_owner_user_id TEXT,
                    mailbox_account_id TEXT,approved_content_hash TEXT,content_hash TEXT,
                    send_at_beijing TEXT,transport_job_account_id TEXT,email_mcp_msgid TEXT);
                CREATE TABLE personal_email_handoff_intents(email_id TEXT,state TEXT,
                    sales_owner_user_id TEXT,mailbox_account_id TEXT,approved_content_hash TEXT,
                    send_at_beijing TEXT,remote_msgid TEXT,changed_at TEXT);
                INSERT INTO channel_accounts VALUES('mail_alex','LANJING','email','alex@lanjingchemical.com');
                INSERT INTO mailbox_transport_profiles VALUES('mail_alex','http://127.0.0.1:4193');
                INSERT INTO email_outbox VALUES('EML-ALEX','scheduled','usr_alex',
                    'mail_alex','HASH','HASH','2035-11-15 09:00','mail_alex','<fictional@test.invalid>');
                INSERT INTO personal_email_handoff_intents VALUES('EML-ALEX','accepted',
                    'usr_alex','mail_alex','HASH','2035-11-15 09:00',
                    '<fictional@test.invalid>','2035-11-15 08:00');
            ''')
            conn.commit();conn.close()
            with patch.dict(os.environ,{
                'LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED':'0',
                'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'0',
                'CRM_TEST_MODE':'0'}):
                self.assertEqual(POLLER.candidates(path),[])
            with patch.dict(os.environ,{
                'LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED':'1',
                'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'1'}):
                self.assertEqual(POLLER.candidates(path),[
                    {'email_id':'EML-ALEX','actor':'usr_alex'}])
