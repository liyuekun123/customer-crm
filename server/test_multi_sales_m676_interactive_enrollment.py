"""M6-76 secure local Keychain enrollment, entirely mocked and no passwords."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock,patch

import multi_sales_mail_hub_readiness_m674 as READINESS
from test_multi_sales_m673_queue_init import DormantStorageTests

ROOT=Path(__file__).resolve().parents[1]
SCRIPT=ROOT/"scripts/m676_enroll_iris_keychain_interactive.py"
sys.path.insert(0,str(SCRIPT.parent))
spec=importlib.util.spec_from_file_location("m676_enroll_interactive_test",SCRIPT)
MODULE=importlib.util.module_from_spec(spec)
spec.loader.exec_module(MODULE)


class LocalKeychainEnrollmentTests(unittest.TestCase):
    def setUp(self):
        fixture=DormantStorageTests(
            "test_one_account_empty_privileged_files_but_never_send")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.spec=fixture.spec
        self.state={"ok":True,"queue_state":"disabled_empty","queue_jobs":0,
                    "credential_loaded":False,"can_send":False}
        self.account=patch.object(MODULE,"account_and_state",
                                  return_value=(self.spec,self.state))
        self.account.start()
        self.addCleanup(self.account.stop)

    def test_readonly_preflight_reports_missing_without_creating(self):
        metadata=Mock()
        metadata.exists.return_value=False
        with patch.dict(os.environ,{READINESS.METADATA_GATE:"0"}):
            result=MODULE.plan(metadata_reader=metadata)
        self.assertEqual(result["keychain_metadata"],"missing")
        self.assertFalse(result["enrollment_performed"])
        self.assertFalse(result["auth_attempted"])
        self.assertFalse(result["can_send"])
        self.assertNotIn("password",str(result["keychain_service"]))

    def test_noninteractive_agent_cannot_open_enrollment(self):
        metadata=Mock()
        runner=Mock()
        with patch.object(MODULE.sys,"platform","darwin"):
            with self.assertRaises(MODULE.InteractiveEnrollmentRefused):
                MODULE.enroll_interactive(
                    metadata_reader=metadata,runner=runner,
                    tty_check=lambda _fd:False)
        metadata.exists.assert_not_called()
        runner.assert_not_called()

    def test_wrong_platform_cannot_write_credential(self):
        runner=Mock()
        with patch.object(MODULE.sys,"platform","linux"):
            with self.assertRaises(MODULE.InteractiveEnrollmentRefused):
                MODULE.add_keychain_item(
                    self.spec,runner=runner,tty_check=lambda _:True)
        runner.assert_not_called()

    def test_prompt_is_used_as_last_flag_without_password_value(self):
        args_seen=[]
        def fake_run(args,**kwargs):
            args_seen.append((args,kwargs))
            return subprocess.CompletedProcess(args,0,stdout=b"",
                                               stderr=b"")
        with patch.object(MODULE.sys,"platform","darwin"):
            MODULE.add_keychain_item(
                self.spec,runner=fake_run,tty_check=lambda _:True)
        self.assertEqual(len(args_seen),1)
        args,kw=args_seen[0]
        self.assertEqual(args[:2],["/usr/bin/security",
                                   "add-generic-password"])
        self.assertEqual(args[-1],"-w")
        self.assertEqual(args[args.index("-a")+1],self.spec.sender)
        self.assertEqual(args[args.index("-s")+1],
                         self.spec.keychain_service)
        self.assertNotIn("-U",args)
        self.assertNotIn("-A",args)
        self.assertEqual(args[args.index("-T")+1],"")
        self.assertEqual(kw["stdin"],None)
        self.assertEqual(kw["stdout"],subprocess.DEVNULL)
        self.assertEqual(kw["stderr"],subprocess.DEVNULL)
        self.assertNotIn("fictional-password",str(args))

    def test_existing_credential_is_not_automatically_overwritten(self):
        metadata=Mock()
        metadata.exists.return_value=True
        runner=Mock()
        with patch.object(MODULE.sys,"platform","darwin"):
            with self.assertRaisesRegex(MODULE.InteractiveEnrollmentRefused,
                                         "already exists"):
                MODULE.enroll_interactive(
                    metadata_reader=metadata,runner=runner,
                    tty_check=lambda _:True)
        runner.assert_not_called()

    def test_operator_must_type_exact_intent_phrase(self):
        metadata=Mock()
        metadata.exists.return_value=False
        runner=Mock()
        with patch.object(MODULE.sys,"platform","darwin"):
            with self.assertRaises(MODULE.InteractiveEnrollmentRefused):
                MODULE.enroll_interactive(
                    metadata_reader=metadata,runner=runner,
                    tty_check=lambda _:True,prompt=lambda _: "yes")
        runner.assert_not_called()

    def test_valid_confirmation_uses_native_prompt_and_stays_disabled(self):
        metadata=Mock()
        metadata.exists.side_effect=[False,False,True]
        runner=Mock(return_value=subprocess.CompletedProcess(
            ["security"],0,stdout=b"",stderr=b""))
        with patch.object(MODULE.sys,"platform","darwin"):
            result=MODULE.enroll_interactive(
                metadata_reader=metadata,runner=runner,
                tty_check=lambda _:True,
                prompt=lambda _: "ENROLL "+self.spec.sender)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[0][-1],"-w")
        self.assertTrue(result["enrollment_performed"])
        self.assertEqual(result["keychain_metadata"],"present")
        self.assertFalse(result["credential_authenticated"])
        self.assertFalse(result["outbound_enabled"])
        self.assertFalse(result["can_send"])

    def test_changed_identity_after_confirmation_aborts_before_write(self):
        metadata=Mock()
        metadata.exists.return_value=False
        runner=Mock()
        modified=Mock()
        with patch.object(MODULE,"account_and_state",
                          side_effect=[(self.spec,self.state),
                                       (modified,self.state)]),\
             patch.object(MODULE.sys,"platform","darwin"):
            with self.assertRaises(MODULE.InteractiveEnrollmentRefused):
                MODULE.enroll_interactive(
                    metadata_reader=metadata,runner=runner,
                    tty_check=lambda _:True,
                    prompt=lambda _: "ENROLL "+self.spec.sender)
        runner.assert_not_called()

    def test_keychain_process_failure_redacts_output(self):
        def fail(args,**kwargs):
            return subprocess.CompletedProcess(
                args,1,stdout=b"secret-in-stdout",
                stderr=b"secret-in-stderr")
        with patch.object(MODULE.sys,"platform","darwin"):
            with self.assertRaises(MODULE.InteractiveEnrollmentRefused) as ctx:
                MODULE.add_keychain_item(
                    self.spec,runner=fail,tty_check=lambda _:True)
        self.assertNotIn("secret-in",str(ctx.exception))

    def test_postwrite_metadata_inconclusive_does_not_claim_success(self):
        metadata=Mock()
        metadata.exists.side_effect=[False,False,False]
        runner=Mock(return_value=subprocess.CompletedProcess(
            ["security"],0))
        with patch.object(MODULE.sys,"platform","darwin"):
            with self.assertRaises(MODULE.InteractiveEnrollmentRefused):
                MODULE.enroll_interactive(
                    metadata_reader=metadata,runner=runner,
                    tty_check=lambda _:True,
                    prompt=lambda _: "ENROLL "+self.spec.sender)
        self.assertEqual(runner.call_count,1)


if __name__=="__main__":
    unittest.main()
