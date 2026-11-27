"""M6-49: old Alex manual sync is read-only for Iris, not another writer."""
from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

import email_result_sync as LEGACY
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests


class LegacyExplicitResultGuardTests(unittest.TestCase):
    def setUp(self):
        fixture=IrisEmailIsolationTests(
            'test_bridge_never_uses_alex_and_needs_exact_current_owner_grant')
        fixture.setUp()
        self.fixture=fixture
        self.addCleanup(fixture.doCleanups)
        self.fixture.seed_approved()
        self.db=fixture.conn

    def connection(self):
        c=sqlite3.connect(self.fixture.path)
        c.row_factory=sqlite3.Row
        return c

    def snapshot(self):
        with self.connection() as conn:
            return dict(conn.execute('SELECT * FROM email_outbox WHERE id=?',
                                     ('EML-FICT',)).fetchone())

    def test_manual_iris_sync_never_applies_sent_result(self):
        before=self.snapshot()
        with patch.object(LEGACY,'get_conn',side_effect=self.connection),\
             patch.object(LEGACY.PERSONAL_RECEIPT,'read',return_value={
                 'ok':True,'found':True,'status':'sent',
                 'job':{'ok':True,'status':'sent','external_id':'EML-FICT'}}) as reader,\
             patch.object(LEGACY.ERS,'apply_email_result',
                          side_effect=AssertionError('No legacy Iris mutation')),\
             patch.object(LEGACY.EMC,'job',
                          side_effect=AssertionError('No Alex mailbox')):
            result=LEGACY.sync_one('EML-FICT')
        self.assertTrue(result['ok'])
        self.assertTrue(result['read_only'])
        self.assertTrue(result['requires_personal_reconciliation'])
        self.assertFalse(result['changed'])
        self.assertFalse(result['safe_to_auto_retry'])
        self.assertEqual(result['status'],before['status'])
        reader.assert_called_once_with(unittest.mock.ANY,self.fixture.uid,'EML-FICT')
        self.assertEqual(self.snapshot(),before)

    def test_no_remote_job_keeps_current_status(self):
        before=self.snapshot()
        with patch.object(LEGACY,'get_conn',side_effect=self.connection),\
             patch.object(LEGACY.PERSONAL_RECEIPT,'read',return_value={
                 'ok':True,'found':False,'status':'not_found'}),\
             patch.object(LEGACY.ERS,'apply_email_result',
                          side_effect=AssertionError('No writes')):
            result=LEGACY.sync_one('EML-FICT')
        self.assertTrue(result['ok'])
        self.assertFalse(result['found'])
        self.assertTrue(result['read_only'])
        self.assertEqual(self.snapshot(),before)

    def test_private_receipt_failure_is_not_permission_to_retry(self):
        before=self.snapshot()
        error=LEGACY.PERSONAL_RECEIPT.PrivateJobReadError('offline')
        with patch.object(LEGACY,'get_conn',side_effect=self.connection),\
             patch.object(LEGACY.PERSONAL_RECEIPT,'read',side_effect=error),\
             patch.object(LEGACY.ERS,'apply_email_result',
                          side_effect=AssertionError('No legacy mutation')):
            result=LEGACY.sync_one('EML-FICT')
        self.assertFalse(result['ok'])
        self.assertTrue(result['read_only'])
        self.assertFalse(result['safe_to_auto_retry'])
        self.assertEqual(self.snapshot(),before)

    def test_disconnected_iris_binding_must_not_fall_back_to_alex(self):
        before=self.snapshot()
        self.db.execute("UPDATE mailbox_transport_profiles SET status='unconfigured',transport_key=NULL WHERE mailbox_account_id='mail_iris_fake'")
        self.db.commit()
        # Signature resolver may still return an Iris row with disabled
        # transport, but the legacy result applier must remain inaccessible.
        with patch.object(LEGACY,'get_conn',side_effect=self.connection),\
             patch.object(LEGACY.PERSONAL_RECEIPT,'read',
                          side_effect=LEGACY.PERSONAL_RECEIPT.PrivateJobReadError('no route')),\
             patch.object(LEGACY.ERS,'apply_email_result',
                          side_effect=AssertionError('Never apply personal result')),\
             patch.object(LEGACY.EMC,'job',
                          side_effect=AssertionError('No Alex fallback')):
            result=LEGACY.sync_one('EML-FICT')
        self.assertFalse(result['ok'])
        self.assertTrue(result['read_only'])
        self.assertEqual(self.snapshot(),before)

