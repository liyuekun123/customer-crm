"""Final hold-marker release: fake dual-account switch, no production touch."""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import multi_sales_step3_outbound as OUT
import multi_sales_step5_writer_stop as STOP
import multi_sales_step5_profile_switch as SWITCH
import multi_sales_step5_imap_pins as PINS
import multi_sales_employee_transport_protocol as CONTROL
from test_multi_sales_step5_profile_switch import Step5SwitchTempOnlyTests,KEY
from scripts import verify_step5_runtime_ready as READINESS


class Step5RuntimeReadinessTests(unittest.TestCase):
    def setUp(self):
        fake=Step5SwitchTempOnlyTests(
            'test_stop_proof_and_atomic_profile_switch_never_imports_old_jobs')
        fake.setUp()
        self.addCleanup(fake.doCleanups)
        self.fake=fake

    def test_without_cutover_marker_leaves_legacy_service_unmodified(self):
        self.assertEqual(READINESS.status(root=self.fake.root),'unchanged')

    def test_marker_with_unfinished_migration_is_closed_hold(self):
        (self.fake.runtime/'step5_transition_hold.active').write_text(
            'synthetic-incomplete-marker')
        self.assertEqual(READINESS.status(root=self.fake.root),'hold')

    def test_only_verified_both_queues_proofs_and_correct_new_health_release(self):
        fake=self.fake
        fake._queues()
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0',OUT.CUTOVER:'1',
                                    OUT.RELEASE:'0'}), \
             patch.object(STOP,'host_stop_verified',return_value=True), \
             patch.object(STOP,'_legacy_drained',return_value=True), \
             patch.object(OUT,'_old_4192_listener_active',return_value=False), \
             patch.object(STOP.VAULT,'master_key',return_value=KEY):
            pin_result=PINS.install(fake.db,fake.runtime,
                                    backup_decision='no',operator_authorized=True)
            self.assertTrue(pin_result['new_pin_policy_installed'])
            for owner,account,sender in fake.ids:
                STOP.issue(fake.runtime,CONTROL.Identity(
                    owner,account,sender,'http://127.0.0.1:4193'),
                    backup_decision='no',operator_authorized=True)
            SWITCH.switch(fake.db,fake.runtime,backup_decision='no',
                          operator_authorized=True)
        self.assertTrue((fake.runtime/'step5_transition_hold.active').is_file())
        ready={'ok':True,'service':'lanjing-unified-email-hub',
               'account_isolated':True,'legacy_iris_scheduler_running_here':False,
               'smtp_release_switch_enabled':True,
               'unified_scheduler_running':True}

        class Response:
            status_code=200
            def json(self):return ready

        with patch.dict(os.environ,{'CRM_TEST_MODE':'0'}), \
             patch.object(OUT,'_old_4192_listener_active',return_value=False), \
             patch.object(STOP,'_legacy_drained',return_value=True), \
             patch.object(STOP,'old_services_remain_disabled',return_value=True), \
             patch.object(STOP.VAULT,'master_key',return_value=KEY), \
             patch.object(READINESS.httpx,'Client') as client:
            client.return_value.__enter__.return_value.get.return_value=Response()
            self.assertEqual(READINESS.status(root=fake.root),'ready')
            ready['unified_scheduler_running']=False
            self.assertEqual(READINESS.status(root=fake.root),'hold')
            ready['unified_scheduler_running']=True
            ready['service']='lanjing-iris-email-mcp'
            self.assertEqual(READINESS.status(root=fake.root),'hold')
            ready['service']='lanjing-unified-email-hub'
            with patch.object(STOP,'old_services_remain_disabled',return_value=False):
                self.assertEqual(READINESS.status(root=fake.root),'hold')

    def test_forged_marker_never_enables_mail(self):
        marker=self.fake.runtime/'step5_transition_hold.active'
        marker.write_text('wrong marker\n')
        self.assertEqual(READINESS.status(root=self.fake.root),'hold')


if __name__=='__main__':unittest.main()
