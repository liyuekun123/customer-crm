"""Synthetic-only 4193 hub capability projection for Alex, Iris, and peers."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import multi_sales_personal_release_m672 as RELEASE
import multi_sales_mailbox as MAIL
from test_multi_sales_step5_profile_switch import Step5SwitchTempOnlyTests


FLAGS={
  'CRM_ACTIVE_COMPANY':'LANJING',
  'CRM_OUTBOUND_BRAND':'lanjing',
  'CRM_EMPLOYEE_SCOPED_WRITES_ENABLED':'1',
  'CRM_PERSONAL_APPROVAL_RELEASE_ENABLED':'1',
  'CRM_PERSONAL_HANDOFF_PREPARE_ENABLED':'1',
  'CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED':'1',
  'CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED':'1',
  'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'1',
  'LANJING_4193_STEP4_UNIFIED_CLIENT_ENABLED':'1',
}

HEALTH={
 'ok':True,'company_id':'LANJING','service':'lanjing-unified-email-hub',
 'hub_port':4193,'account_isolated':True,
 'original_4192_business_engine_reused':True,
 'legacy_iris_scheduler_running_here':False,
 'unified_scheduler_running':True,'smtp_release_switch_enabled':True,
}

class New4193ReviewReleaseTests(unittest.TestCase):
    def setUp(self):
        f=Step5SwitchTempOnlyTests(
            'test_stop_proof_and_atomic_profile_switch_never_imports_old_jobs')
        f.setUp();self.addCleanup(f.doCleanups);self.f=f
        f.conn.execute("UPDATE channel_accounts SET enabled=1 WHERE id='mail_alex_lanjing'")
        f.conn.execute("""UPDATE mailbox_transport_profiles
                      SET transport_key='http://127.0.0.1:4193'
                      WHERE mailbox_account_id='mail_alex_lanjing'""")
        f.conn.commit()
        env=patch.dict(os.environ,FLAGS);env.start();self.addCleanup(env.stop)
        sig=patch.object(RELEASE.MAIL,'signature_snapshot',return_value={
            'signature_text':'Best regards, test employee',
            'signature_html':'<p>Test signature</p>',
            'snapshot_hash':'a'*64})
        sig.start();self.addCleanup(sig.stop)

    def check(self,actor,account,health=HEALTH):
        return RELEASE.inspect(self.f.conn,actor,account,
                               health_reader=lambda:health)

    def test_alex_admin_alias_and_iris_sales_both_can_review_and_schedule(self):
        for actor,account,_ in self.f.ids:
            status=self.check(actor,account)
            self.assertTrue(status['mailbox_identity_ready'],status)
            self.assertTrue(status['approval_available'],status)
            self.assertTrue(status['schedule_available'],status)
            self.assertTrue(status['dispatch_adapter_ready'],status)
            self.assertFalse(status['automatic_approval_enabled'])
            self.assertFalse(status['automatic_scheduling_enabled'])

    def test_cross_account_and_unverified_identity_never_release(self):
        self.assertFalse(self.check('usr_alex','mail_iris')['approval_available'])
        self.f.conn.execute("UPDATE channel_accounts SET verification_status='unverified' WHERE id='mail_alex_lanjing'")
        self.f.conn.commit()
        self.assertFalse(self.check('usr_alex','mail_alex_lanjing')['approval_available'])

    def test_new_hub_health_must_match_exclusive_port_and_service(self):
        for invalid in (
          {**HEALTH,'service':'lanjing-iris-email-mcp'},
          {**HEALTH,'hub_port':4192},
          {**HEALTH,'unified_scheduler_running':False},
          {**HEALTH,'smtp_release_switch_enabled':False},
          {**HEALTH,'legacy_iris_scheduler_running_here':True},
        ):
            self.assertFalse(self.check('usr_alex','mail_alex_lanjing',invalid)
                             ['schedule_available'])
        self.assertTrue(self.check('usr_alex','mail_alex_lanjing')
                        ['schedule_available'])

    def test_unified_4193_immediate_reply_does_not_require_retired_iris_health_flag(self):
        with patch.dict(os.environ,{'CRM_PERSONAL_IMMEDIATE_RELEASE_ENABLED':'1'}):
            approved=self.check('usr_alex','mail_alex_lanjing')
            self.assertTrue(approved['immediate_send_available'])
            self.assertNotIn('m700_immediate_release_enabled',HEALTH)
            self.assertFalse(self.check('usr_alex','mail_alex_lanjing',
                {**HEALTH,'unified_scheduler_running':False})['immediate_send_available'])
        with patch.dict(os.environ,{'CRM_PERSONAL_IMMEDIATE_RELEASE_ENABLED':'0'}):
            self.assertFalse(self.check('usr_alex','mail_alex_lanjing')
                             ['immediate_send_available'])

    def test_missing_personal_signature_prevents_review_without_faking_release(self):
        with patch.object(RELEASE.MAIL,'signature_snapshot',
                          side_effect=MAIL.MailboxIdentityError('no signature')):
            status=self.check('usr_alex','mail_alex_lanjing')
        self.assertFalse(status['approval_available'])
        self.assertFalse(status['schedule_available'])
        self.assertIn('签名',status['approval_block_reason'])

    def test_without_single_writer_release_admin_is_not_treated_as_iris(self):
        with patch.dict(os.environ,{'LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED':'0'}):
            result=self.check('usr_alex','mail_alex_lanjing')
        self.assertFalse(result['approval_available'])
        self.assertFalse(result['schedule_available'])


if __name__=='__main__':unittest.main()
