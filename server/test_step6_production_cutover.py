"""No real ports, launchctl, customer data or SMTP in Step6 cutover tests."""
from __future__ import annotations

import json
import os
import plistlib
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import step6_production_cutover as STEP6
import multi_sales_step5_scheduler as SCHED
import multi_sales_step5_writer_stop as STOP
import multi_sales_step3_outbound as OUT
from test_multi_sales_step5_profile_switch import Step5SwitchTempOnlyTests


class Step6NoSendCutoverTests(unittest.TestCase):
    def setUp(self):
        self.fake=Step5SwitchTempOnlyTests(
            'test_stop_proof_and_atomic_profile_switch_never_imports_old_jobs')
        self.fake.setUp()
        self.addCleanup(self.fake.doCleanups)

    def test_live_preflight_rejects_unsettled_legacy_queue_without_stop(self):
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0'}),\
             patch.object(STEP6,'NEW_PLIST',self.fake.root/'fake-agent.plist'),\
             patch.object(STEP6.PINS,'verify',return_value=True),\
             patch.object(STEP6.STOP,'_legacy_drained',return_value=False),\
             patch.object(STEP6,'_listener',return_value=True),\
             patch.object(STEP6,'_original_identity',return_value=True),\
             patch.object(STEP6,'_loaded',side_effect=lambda label: label!=STEP6.NEW_LABEL),\
             patch.object(STEP6,'_verified_backup',return_value=True),\
             patch.object(STEP6,'_stop',side_effect=AssertionError('must not stop')):
            result=STEP6.preflight(root=self.fake.root)
        self.assertFalse(result['ready'])
        self.assertIn('legacy_pending_or_approved_mail_or_active_inbox_lease',
                      result['blockers'])
        self.assertEqual(result['smtp_sent'],0)

    def test_successful_readonly_preflight_still_never_changes_fake_crm(self):
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0'}),\
             patch.object(STEP6,'NEW_PLIST',self.fake.root/'fake-agent.plist'),\
             patch.object(STEP6.PINS,'verify',return_value=True),\
             patch.object(STEP6.STOP,'_legacy_drained',return_value=True),\
             patch.object(STEP6,'_listener',return_value=True),\
             patch.object(STEP6,'_original_identity',return_value=True),\
             patch.object(STEP6,'_loaded',side_effect=lambda label: label!=STEP6.NEW_LABEL),\
             patch.object(STEP6,'_verified_backup',return_value=True):
            result=STEP6.preflight(root=self.fake.root)
        self.assertTrue(result['ready'],result)
        self.assertEqual(self.fake.conn.execute(
            "SELECT enabled FROM channel_accounts WHERE id='mail_alex_lanjing'"
        ).fetchone()[0],0)

    def test_execute_never_stops_host_when_gate_fails(self):
        with patch.object(STEP6,'preflight',return_value={
             'ready':False,'blockers':['legacy_pending_mail']}),\
             patch.object(STEP6,'_stop',side_effect=AssertionError('must not stop')),\
             patch.object(STEP6,'_fresh_backup',side_effect=AssertionError('must not backup')):
            with self.assertRaisesRegex(STEP6.CutoverDenied,'NO CHANGES'):
                STEP6.execute(backup_decision='yes',owner_authorized=True)

    def test_execute_requires_both_owner_approval_and_backup(self):
        with patch.object(STEP6,'_stop',side_effect=AssertionError('must not stop')):
            with self.assertRaisesRegex(STEP6.CutoverDenied,'Owner'):
                STEP6.execute(backup_decision='no',owner_authorized=True)
            with self.assertRaisesRegex(STEP6.CutoverDenied,'Owner'):
                STEP6.execute(backup_decision='yes',owner_authorized=False)

    def test_private_unified_launchd_never_contains_active_smtp_in_staging(self):
        with tempfile.TemporaryDirectory(prefix='step6-launchd-') as home:
            dest=Path(home)/f'{STEP6.NEW_LABEL}.plist'
            with patch.object(STEP6,'NEW_PLIST',dest):
                STEP6._new_plist(release=False)
                data=plistlib.loads(dest.read_bytes())
                env=data['EnvironmentVariables']
                self.assertEqual(env['LANJING_4193_STEP3_SMTP_RELEASE_ENABLED'],'0')
                self.assertEqual(env['LANJING_4193_STEP5_SCHEDULER_ENABLED'],'0')
                self.assertEqual(stat.S_IMODE(dest.stat().st_mode),0o600)
                STEP6._new_plist(release=True)
                data=plistlib.loads(dest.read_bytes())
                env=data['EnvironmentVariables']
                self.assertEqual(env['LANJING_4193_STEP3_SMTP_RELEASE_ENABLED'],'1')
                self.assertEqual(env['LANJING_4193_STEP5_SCHEDULER_ENABLED'],'1')

    def test_new_scheduler_denies_if_any_former_keepalive_is_active(self):
        env={'CRM_TEST_MODE':'0',SCHED.ENV:'1',
             'LANJING_UNIFIED_HUB_PORT':'4193',OUT.CUTOVER:'1',OUT.RELEASE:'1'}
        with patch.dict(os.environ,env),\
             patch.object(STOP,'old_services_remain_disabled',return_value=False):
            self.assertFalse(SCHED.commissioned())
        with patch.dict(os.environ,env),\
             patch.object(STOP,'old_services_remain_disabled',return_value=True):
            self.assertTrue(SCHED.commissioned())


if __name__=='__main__':unittest.main()
