"""M6-75 fake runner tests: human-only macOS Keychain enrollment safety.

No real Keychain reads/writes, passwords, mail accounts or network calls.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
spec=importlib.util.spec_from_file_location(
    "m675_local_enrollment",ROOT/"scripts/m675_enroll_iris_keychain_interactive.py")
ENROLL=importlib.util.module_from_spec(spec)
spec.loader.exec_module(ENROLL)


class KeychainLocalEnrollmentTests(unittest.TestCase):
    def setUp(self):
        self.owner="usr_fake"
        self.account="mail_fake"
        self.db=ROOT/"server/data/not_a_real_crm.db"
        self.spec=SimpleNamespace(
            sender="iris@lanjingchemical.com",
            keychain_account="iris@lanjingchemical.com",
            keychain_service="com.lanjing.crm.mailhub.4193.0123456789abcdef")
        self.patcher=patch.object(
            ENROLL,"_descriptor",return_value=(
                self.db,self.owner,self.account,self.spec))
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def metadata(self,present=False):
        return {"keychain_item_exists":present}

    def test_no_secret_is_ever_passed_to_security_cli(self):
        args=ENROLL.enrollment_command(self.spec)
        self.assertEqual(args[0:2],
                         ["/usr/bin/security","add-generic-password"])
        self.assertEqual(args[-1],"-w")
        self.assertNotIn("-U",args)
        self.assertNotIn("-A",args)
        self.assertNotIn("-p",args)
        self.assertNotIn("-X",args)
        self.assertEqual(args[args.index("-a")+1],"iris@lanjingchemical.com")
        self.assertEqual(args[args.index("-s")+1],
                         self.spec.keychain_service)
        self.assertEqual(args[args.index("-T")+1],"")
        self.assertEqual(args.count("-w"),1)

    def test_legacy_iris_keychain_service_is_never_allowed(self):
        self.spec.keychain_service="com.lanjing.crm.email.iris"
        with self.assertRaises(ENROLL.EnrollmentRefused):
            ENROLL.enrollment_command(self.spec)

    def test_noninteractive_runner_never_performs_keychain_write(self):
        with patch.object(ENROLL,"_descriptor") as descriptor:
            with self.assertRaises(ENROLL.EnrollmentRefused):
                ENROLL.enroll_interactive(
                    tty_check=lambda:False,
                    runner=lambda *a,**k:self.fail("runner used"))
        descriptor.assert_not_called()

    def test_preexisting_item_is_never_overwritten(self):
        with patch.object(ENROLL,"preflight",
                          return_value=self.metadata(True)):
            with self.assertRaises(ENROLL.EnrollmentRefused):
                ENROLL.enroll_interactive(
                    tty_check=lambda:True,
                    confirm=lambda prompt:self.fail("prompt should not run"),
                    runner=lambda *a,**k:self.fail("runner should not run"))

    def test_operator_confirmation_required_for_sensitive_action(self):
        with patch.object(ENROLL,"preflight",
                          return_value=self.metadata(False)):
            with self.assertRaises(ENROLL.EnrollmentRefused):
                ENROLL.enroll_interactive(
                    tty_check=lambda:True,
                    confirm=lambda prompt:"no",
                    runner=lambda *a,**k:self.fail("runner should not run"))

    def test_success_enters_password_in_native_keychain_prompt_only(self):
        invocations=[]
        def runner(args,**kwargs):
            invocations.append((args,kwargs))
            return subprocess.CompletedProcess(args,0)
        with (patch.object(ENROLL,"preflight",
                           return_value=self.metadata(False)),
              patch.object(ENROLL.AUTH,"inspect_metadata",
                           return_value=self.metadata(True)),
              patch.object(ENROLL.AUTH,"prepared_spec",
                           return_value=self.spec)):
            result=ENROLL.enroll_interactive(
                tty_check=lambda:True,
                confirm=lambda prompt:"ENROLL",
                runner=runner)
        self.assertEqual(len(invocations),1)
        args,kwargs=invocations[0]
        self.assertEqual(args,ENROLL.enrollment_command(self.spec))
        self.assertIsNone(kwargs["stdin"])
        self.assertIsNone(kwargs["stderr"])
        self.assertIs(kwargs["stdout"],subprocess.DEVNULL)
        self.assertFalse(kwargs["check"])
        self.assertNotIn("input",kwargs)
        self.assertFalse(result["can_send"])
        self.assertFalse(result["credential_auth_verified"])
        self.assertFalse(result["password_ever_read_by_python"])
        self.assertEqual(result["messages_sent"],0)
        self.assertEqual(result["mail_services_restarted"],0)

    def test_cancelled_native_keychain_prompt_never_claims_success(self):
        with patch.object(ENROLL,"preflight",
                          return_value=self.metadata(False)):
            with self.assertRaises(ENROLL.EnrollmentRefused):
                ENROLL.enroll_interactive(
                    tty_check=lambda:True,confirm=lambda prompt:"ENROLL",
                    runner=lambda args,**kwargs:subprocess.CompletedProcess(args,1))

    def test_missing_keychain_metadata_after_runner_refuses_success(self):
        with (patch.object(ENROLL,"preflight",
                           return_value=self.metadata(False)),
              patch.object(ENROLL.AUTH,"inspect_metadata",
                           return_value=self.metadata(False))):
            with self.assertRaises(ENROLL.EnrollmentRefused):
                ENROLL.enroll_interactive(
                    tty_check=lambda:True,
                    confirm=lambda prompt:"ENROLL",
                    runner=lambda args,**kwargs:subprocess.CompletedProcess(args,0))

    def test_crm_owner_change_during_prompt_refuses_success(self):
        with (patch.object(ENROLL,"preflight",
                           return_value=self.metadata(False)),
              patch.object(ENROLL.AUTH,"inspect_metadata",
                           return_value=self.metadata(True)),
              patch.object(ENROLL.AUTH,"prepared_spec",
                           return_value=SimpleNamespace(sender="other@example.test"))):
            with self.assertRaises(ENROLL.EnrollmentRefused):
                ENROLL.enroll_interactive(
                    tty_check=lambda:True,
                    confirm=lambda prompt:"ENROLL",
                    runner=lambda args,**kwargs:subprocess.CompletedProcess(args,0))


if __name__=="__main__":
    unittest.main()
