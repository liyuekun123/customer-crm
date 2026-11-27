"""Full Step5 stop->new empty queues->CRM routing, temp-only simulation."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_employee_queue_v2 as QUEUE
import multi_sales_step5_writer_stop as STOP
import multi_sales_step5_profile_switch as SWITCH
import multi_sales_step5_imap_pins as PINS
import multi_sales_step3_outbound as OUT
from test_multi_sales_m722_unified_imap_shadow import SinglePortShadowTests

KEY=bytes(range(32))


class Step5SwitchTempOnlyTests(unittest.TestCase):
    def setUp(self):
        source=SinglePortShadowTests(
            'test_disabled_in_production_never_reads_an_actual_account')
        source.setUp();self.addCleanup(source.doCleanups)
        self.source=source
        self.temp=tempfile.TemporaryDirectory(prefix='step5-fake-profile-switch-')
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)/'customer-crm'
        self.runtime=self.root/'runtime'
        self.runtime.mkdir(mode=0o700,parents=True)
        self.db=self.root/'server/data/lanjing_crm.db'
        self.db.parent.mkdir(mode=0o700,parents=True)
        with sqlite3.connect(self.db) as c:source.conn.backup(c)
        self.conn=sqlite3.connect(self.db)
        self.conn.row_factory=sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.execute('''UPDATE channel_accounts SET enabled=0
             WHERE id='mail_alex_lanjing' ''')
        self.conn.commit()
        self.ids=(('usr_alex','mail_alex_lanjing',
                   'alex@lanjingchemical.com'),
                  ('usr_iris','mail_iris','iris@lanjingchemical.com'))

    def _queues(self):
        with patch.dict(os.environ,{'CRM_TEST_MODE':'1'}):
            for owner,account,sender in self.ids:
                data=HUB.inspect_readonly(self.db,owner,account)
                spec=RUNTIME.spec_for(data,self.runtime)
                spec.queue_path.parent.parent.mkdir(
                    mode=0o700,parents=True,exist_ok=True)
                spec.queue_path.parent.mkdir(mode=0o700,parents=True,
                                             exist_ok=True)
                ident=CONTROL.Identity(owner,account,sender,
                                        'http://127.0.0.1:4193')
                QUEUE.initialize_empty_v2(ident,spec.queue_path,synthetic=True)

    def test_stop_proof_and_atomic_profile_switch_never_imports_old_jobs(self):
        self._queues()
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0',OUT.CUTOVER:'1',
                                    OUT.RELEASE:'0'}), \
             patch.object(STOP,'host_stop_verified',return_value=True), \
             patch.object(STOP,'_legacy_drained',return_value=True), \
             patch.object(OUT,'_old_4192_listener_active',return_value=False), \
             patch.object(STOP.VAULT,'master_key',return_value=KEY):
            policy=PINS.install(self.db,self.runtime,
                                backup_decision='no',operator_authorized=True)
            self.assertTrue(policy['old_pin_policy_unchanged'])
            self.assertTrue(PINS.verify(self.db,self.runtime))
            for owner,account,sender in self.ids:
                ident=CONTROL.Identity(owner,account,sender,
                                        'http://127.0.0.1:4193')
                receipt=STOP.issue(self.runtime,ident,backup_decision='no',
                                   operator_authorized=True)
                self.assertTrue(receipt['proof_verified'])
            changed=SWITCH.switch(self.db,self.runtime,
                  backup_decision='no',operator_authorized=True)
        self.assertEqual(changed['crm_profile_rows_updated'],2)
        self.assertEqual(changed['smtp_sent'],0)
        self.assertEqual(changed['new_queue_messages_created'],0)
        self.assertEqual([r[0] for r in self.conn.execute('''
          SELECT transport_key FROM mailbox_transport_profiles
          WHERE mailbox_account_id IN ('mail_alex_lanjing','mail_iris')
          ORDER BY mailbox_account_id''')],['http://127.0.0.1:4193']*2)
        self.assertEqual(self.conn.execute('''SELECT enabled
             FROM channel_accounts WHERE id='mail_alex_lanjing' ''').fetchone()[0],1)

    def test_switch_refuses_live_old_writer_or_missing_backup_decision(self):
        self._queues()
        with self.assertRaisesRegex(SWITCH.SwitchDenied,'back up'):
            SWITCH.switch(self.db,self.runtime,backup_decision='',
                          operator_authorized=True)
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0',OUT.CUTOVER:'1',
                                    OUT.RELEASE:'0'}), \
             patch.object(STOP,'host_stop_verified',return_value=False):
            with self.assertRaisesRegex(SWITCH.SwitchDenied,'stopped'):
                SWITCH.switch(self.db,self.runtime,backup_decision='yes',
                              operator_authorized=True)
        self.assertEqual(self.conn.execute('''SELECT transport_key FROM
           mailbox_transport_profiles WHERE mailbox_account_id='mail_alex_lanjing' ''')
                         .fetchone()[0],'http://127.0.0.1:4192')


if __name__=='__main__':unittest.main()
