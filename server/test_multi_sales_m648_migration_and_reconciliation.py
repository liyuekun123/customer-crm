"""M6-48: additive schema rehearsal + real two-ledger cancel confirmation.

ALL writes are made to isolated fictional SQLite. No SMTP, no real queue.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import email_result_sync as WORKER
import multi_sales_personal_schema_m648 as SCHEMA
import multi_sales_personal_cancel_finalize_m648 as FINAL
from test_multi_sales_m645_handoff import TwoLedgerAcceptanceTests


class MigrationDryRunTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='m648_empty_synthetic_')
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'fictional_crm.sqlite'
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        self.conn.commit()
        env=patch.dict(os.environ,{'CRM_TEST_MODE':'1'})
        env.start();self.addCleanup(env.stop)

    def test_empty_formal_schema_additive_and_idempotent(self):
        before=SCHEMA.inspect(self.conn)
        self.assertFalse(before['all_present_and_valid'])
        first=SCHEMA.install_in_synthetic_db(self.conn)
        self.assertTrue(first['all_present_and_valid'])
        second=SCHEMA.install_in_synthetic_db(self.conn)
        self.assertEqual(first,second)
        self.assertEqual(first['tables']['personal_email_handoff_intents']['row_count'],0)
        self.assertEqual(first['tables']['personal_email_attachment_receipts']['row_count'],0)
        self.assertEqual(self.conn.execute('PRAGMA integrity_check').fetchone()[0],'ok')

    def test_corrupt_partial_schema_does_not_silently_self_certify(self):
        self.conn.execute('CREATE TABLE personal_email_handoff_intents(email_id TEXT PRIMARY KEY)')
        self.conn.commit()
        with self.assertRaises(SCHEMA.MigrationCheckError):
            SCHEMA.install_in_synthetic_db(self.conn)
        self.assertFalse(SCHEMA.inspect(self.conn)['all_present_and_valid'])

    def test_test_flag_required_for_any_schema_mutation(self):
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0'}):
            with self.assertRaises(Exception):
                SCHEMA.install_in_synthetic_db(self.conn)
        self.assertFalse(SCHEMA.inspect(self.conn)['all_present_and_valid'])

    def test_alex_original_email_result_worker_excludes_iris_scheduled(self):
        conn=self.conn
        conn.execute("INSERT INTO crm_users(id,username,display_name,role,status) VALUES('usr_iris_mock','iris_mock','Iris','sales','active')")
        conn.execute("INSERT INTO customers(id,name) VALUES('CUS-FAKE-M648','Synthetic historical buyer')")
        for eid,owner in [('EML-LEGACY',None),('EML-ALEX', 'usr_alex'),('EML-IRIS', 'usr_iris_mock')]:
            conn.execute('INSERT INTO email_outbox(id,customer_id,status,sales_owner_user_id) VALUES(?,?,?,?)',
                        (eid,'CUS-FAKE-M648','scheduled',owner))
        conn.commit()
        seen=[]
        def get():
            res=sqlite3.connect(self.path)
            res.row_factory=sqlite3.Row
            return res
        with patch.object(WORKER,'get_conn',side_effect=get),\
             patch.object(WORKER,'sync_one',side_effect=lambda eid:seen.append(eid) or {'ok':True,'changed':False}):
            result=WORKER._sync_all_unlocked()
        self.assertEqual(result['checked'],2)
        self.assertEqual(set(seen),{'EML-ALEX','EML-LEGACY'})
        self.assertNotIn('EML-IRIS',seen)

    def test_unified_scan_includes_only_bound_employee_4193_jobs(self):
        c=self.conn
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("INSERT INTO customers(id,name) VALUES('CUS-SYN-SYNC','Synthetic')")
        c.execute("INSERT INTO mailbox_transport_profiles(mailbox_account_id,transport_key,status) VALUES('MAIL-SYN-4193','http://127.0.0.1:4193','ready')")
        for eid,account,job in [('EML-SYN-BOUND','MAIL-SYN-4193','MAIL-SYN-4193'),('EML-SYN-OTHER','MAIL-SYN-4193','MAIL-OTHER')]:
            c.execute("INSERT INTO email_outbox(id,customer_id,status,sales_owner_user_id,mailbox_account_id,transport_job_account_id) VALUES(?,'CUS-SYN-SYNC','scheduled','usr_syn',?,?)",(eid,account,job))
        c.commit()
        seen=[]
        def get():
            r=sqlite3.connect(self.path);r.row_factory=sqlite3.Row;return r
        with patch.dict(os.environ,{'LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED':'1','LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'1'}),patch.object(WORKER,'get_conn',side_effect=get),patch.object(WORKER,'sync_one',side_effect=lambda eid:seen.append(eid) or {'ok':True}):
            WORKER._sync_all_unlocked()
        self.assertEqual(seen,['EML-SYN-BOUND'])


class ConfirmedCancelTests(unittest.TestCase):
    def setUp(self):
        fixture=TwoLedgerAcceptanceTests('test_only_one_enqueued_durable_job_and_exact_payload')
        fixture.setUp()
        self.fixture=fixture
        self.addCleanup(fixture.doCleanups)
        self.db=fixture.db
        self.uid=fixture.uid
        SCHEMA.install_in_synthetic_db(self.db)
        fixture.prepare()
        fixture.handoff()
        self.remote=fixture.bridge.job('EML-FICT')
        self.db.execute("UPDATE personal_email_handoff_intents SET state='cancel_requested' WHERE email_id='EML-FICT'")
        self.db.commit()
        fixture.bridge.cancel(self.remote['msgid'])
        self.remote=fixture.bridge.job('EML-FICT')

    def finalize(self,receipt=None,actor=None):
        return FINAL.confirm_cancelled_in_synthetic_db(
            self.db,actor or self.uid,'EML-FICT',self.remote if receipt is None else receipt)

    def test_exact_receipt_revokes_crm_intent_and_queue_atomically(self):
        result=self.finalize()
        self.assertTrue(result['approval_revoked'])
        self.assertTrue(result['new_draft_id_required'])
        self.assertEqual(self.fixture.inner.row()['approval_status'],'revoked')
        self.assertEqual(self.fixture.inner.row()['status'],'awaiting_approval')
        self.assertEqual(self.db.execute('SELECT state FROM personal_email_handoff_intents').fetchone()[0],'cancelled')
        self.assertEqual(self.db.execute('SELECT status FROM personal_email_synthetic_queue').fetchone()[0],'cancelled')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM personal_email_attachment_receipts').fetchone()[0],1)
        with self.assertRaises(FINAL.CancelFinalizationError):self.finalize()

    def test_foreign_employee_and_modified_receipt_rejected_without_partial_revocation(self):
        with self.assertRaises(Exception):self.finalize(actor='usr_alex')
        for change in ({'status':'sending'}, {'status':'sent'},
                       {'request_hash':'0'*64}, {'send_at_beijing':'2035-11-16 09:00:00'},
                       {'msgid':'<someone-else@example.test>'}, {'external_id':'EML-OTHER'},
                       {'mode':'immediate'}, {'smtp_message_id':'<already-sent@example.test>'}):
            with self.subTest(change=change):
                with self.assertRaises(FINAL.CancelFinalizationError):
                    self.finalize(receipt={**self.remote,**change})
                self.assertEqual(self.fixture.inner.row()['approval_status'],'approved')
                self.assertEqual(self.db.execute('SELECT state FROM personal_email_handoff_intents').fetchone()[0],
                                 'cancel_requested')

    def test_crm_approval_content_mutated_does_not_allow_revoke_as_success(self):
        self.db.execute("UPDATE email_outbox SET body_text='changed after human approval' WHERE id='EML-FICT'")
        self.db.commit()
        with self.assertRaises(FINAL.CancelFinalizationError):self.finalize()
        self.assertEqual(self.db.execute('SELECT state FROM personal_email_handoff_intents').fetchone()[0],
                         'cancel_requested')

    def test_cancellation_cannot_execute_with_testing_disabled(self):
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0'}):
            with self.assertRaises(Exception):self.finalize()
        self.assertEqual(self.fixture.inner.row()['approval_status'],'approved')

