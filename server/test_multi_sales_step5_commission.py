"""Step5 production queue commissioning is modeled ONLY in temp fixtures."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import multi_sales_step5_commission as COMMISSION
import multi_sales_step3_outbound as OUT
import multi_sales_step5_writer_stop as STOP
import multi_sales_employee_queue_v2 as QUEUE
from test_multi_sales_step3_outbound_e2e import Step3AccountSMTPTests


class Stage5QueueCommissionTests(unittest.TestCase):
    def setUp(self):
        fx=Step3AccountSMTPTests(
          'test_account_approved_scheduler_original_engine_single_delivery')
        fx.setUp();self.addCleanup(fx.doCleanups)
        self.fx=fx

    def test_production_queue_requires_explicit_backup_answer(self):
        fx=self.fx
        with self.assertRaisesRegex(COMMISSION.CommissionDenied,'backup decision'):
            COMMISSION.commission(fx.db,fx.root,fx.owner,fx.account,
                                  backup_decision='',operator_authorized=True)
        with self.assertRaisesRegex(COMMISSION.CommissionDenied,'backup decision'):
            COMMISSION.commission(fx.db,fx.root,fx.owner,fx.account,
                                  backup_decision='no',operator_authorized=False)
        self.assertEqual(QUEUE.inspect(fx.identity,fx.queue)['queue_counts'],{})

    def test_old_port_and_uncommissioned_send_gate_prevent_new_queue(self):
        fx=self.fx
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0',OUT.CUTOVER:'1'}), \
             patch.object(OUT,'_writer_stopped',return_value=True), \
             patch.object(OUT,'_old_4192_listener_active',return_value=True):
            result=COMMISSION.plan(fx.db,fx.root,fx.owner,fx.account)
            self.assertIn('old_alex_4192_listener_still_active',result['blockers'])
        self.assertEqual(QUEUE.inspect(fx.identity,fx.queue)['queue_counts'],{})

    def test_empty_private_v2_queue_is_create_only_and_never_copies_old_jobs(self):
        fx=self.fx
        # Entire operation is confined to the self-cleaning fictional temp
        # fixture. The old queue is moved aside only inside this fake test.
        earlier=fx.queue.with_name('synthetic-old-queue-not-for-migration.db')
        fx.queue.rename(earlier)
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0',OUT.CUTOVER:'1'}), \
             patch.object(OUT,'_writer_stopped',return_value=True), \
             patch.object(OUT,'_old_4192_listener_active',return_value=False), \
             patch.object(STOP,'host_stop_verified',return_value=True), \
             patch.object(STOP,'_legacy_drained',return_value=True):
            planned=COMMISSION.plan(fx.db,fx.root,fx.owner,fx.account)
            self.assertTrue(planned['ready'],planned)
            result=COMMISSION.commission(fx.db,fx.root,fx.owner,fx.account,
                              backup_decision='no',operator_authorized=True)
            self.assertTrue(result['queue_created'])
            self.assertEqual(result['smtp_sent'],0)
            self.assertEqual(QUEUE.inspect(fx.identity,fx.queue)['queue_counts'],{})
            self.assertTrue(earlier.is_file())
            with self.assertRaisesRegex(COMMISSION.CommissionDenied,
                                        'new_account_queue_already_exists'):
                COMMISSION.commission(fx.db,fx.root,fx.owner,fx.account,
                              backup_decision='no',operator_authorized=True)


if __name__=='__main__':unittest.main()
