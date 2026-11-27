"""Step5 independent new trust pins, never weakening old IMAP policy."""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import multi_sales_step5_imap_pins as PINS
import multi_sales_step5_writer_stop as STOP
from test_multi_sales_step5_profile_switch import Step5SwitchTempOnlyTests,KEY


class Stage5IMAPTrustTests(unittest.TestCase):
    def setUp(self):
        original=Step5SwitchTempOnlyTests(
            'test_stop_proof_and_atomic_profile_switch_never_imports_old_jobs')
        original.setUp();self.addCleanup(original.doCleanups)
        self.fx=original

    def _install(self):
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0'}), \
             patch.object(STOP.VAULT,'master_key',return_value=KEY):
            return PINS.install(self.fx.db,self.fx.runtime,
                  backup_decision='no',operator_authorized=True)

    def test_two_distinct_account_keys_are_pinned_separately(self):
        result=self._install()
        self.assertTrue(result['old_pin_policy_unchanged'])
        with patch.object(STOP.VAULT,'master_key',return_value=KEY):
            self.assertTrue(PINS.verify(self.fx.db,self.fx.runtime))
        data=json.loads((self.fx.runtime/PINS.FILENAME).read_text())
        self.assertEqual(len(data['accounts']),2)
        self.assertEqual(len(set(data['accounts'].values())),2)
        self.assertEqual(set(data['required_accounts']),set(data['accounts']))

    def test_wrong_root_key_or_tampered_pin_refuses_signed_cutover(self):
        self._install()
        with patch.object(STOP.VAULT,'master_key',return_value=b'X'*32):
            self.assertFalse(PINS.verify(self.fx.db,self.fx.runtime))
        path=self.fx.runtime/PINS.FILENAME
        data=json.loads(path.read_text())
        data['required_accounts']=[]
        path.write_text(json.dumps(data))
        with patch.object(STOP.VAULT,'master_key',return_value=KEY):
            self.assertFalse(PINS.verify(self.fx.db,self.fx.runtime))

    def test_existing_pin_file_never_silently_overwritten(self):
        self._install()
        with patch.dict(os.environ,{'CRM_TEST_MODE':'0'}), \
             patch.object(STOP.VAULT,'master_key',return_value=KEY):
            with self.assertRaisesRegex(PINS.Stage5PinDenied,'cannot be overwritten'):
                PINS.install(self.fx.db,self.fx.runtime,
                  backup_decision='no',operator_authorized=True)

    def test_production_pin_install_rejects_implicit_backup_decision(self):
        with self.assertRaisesRegex(PINS.Stage5PinDenied,'backup decision'):
            PINS.install(self.fx.db,self.fx.runtime,
                  backup_decision='',operator_authorized=True)


if __name__=='__main__':unittest.main()
