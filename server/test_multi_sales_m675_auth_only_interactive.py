"""M6-75 account-only authentication harness tests, NO live mail."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
spec=importlib.util.spec_from_file_location(
    "m675_auth_only_local",ROOT/"scripts/m675_iris_auth_only_interactive.py")
MODULE=importlib.util.module_from_spec(spec)
spec.loader.exec_module(MODULE)


class InteractiveAuthOnlyTests(unittest.TestCase):
    def setUp(self):
        self.spec=SimpleNamespace(sender="iris@lanjingchemical.com")
        self.mock_preflight=patch.object(MODULE.READY,"preflight",
            return_value=("fake_crm","fake_owner","fake_account",self.spec,{}))
        self.mock_preflight.start()
        self.addCleanup(self.mock_preflight.stop)

    def test_automation_no_tty_refuses_before_reading_keychain(self):
        with patch.object(MODULE.READY,"preflight") as pref:
            with self.assertRaises(MODULE.AuthOnlyRefused):
                MODULE.check_only(tty_check=lambda:False,
                    confirm=lambda _:self.fail("No prompt allowed"))
        pref.assert_not_called()

    def test_no_separate_keychain_item_skips_authentication(self):
        with (patch.object(MODULE.IDENTITY,"inspect_metadata",
                           return_value={"keychain_item_exists":False}),
              patch.object(MODULE.AUTH,"inspect_only") as auth):
            with self.assertRaises(MODULE.AuthOnlyRefused):
                MODULE.check_only(tty_check=lambda:True,
                    confirm=lambda _:"AUTH")
            auth.assert_not_called()

    def test_explicit_operator_confirmation_required(self):
        with (patch.object(MODULE.IDENTITY,"inspect_metadata",
                           return_value={"keychain_item_exists":True}),
              patch.object(MODULE.AUTH,"inspect_only") as auth):
            with self.assertRaises(MODULE.AuthOnlyRefused):
                MODULE.check_only(tty_check=lambda:True,
                    confirm=lambda _:"cancel")
            auth.assert_not_called()

    def test_mock_auth_does_not_mark_able_to_send_or_fetch(self):
        fake={"ok":True,"imap_authenticated":True,
              "smtp_authenticated":True,"failure_code":None,
              "outbound_enabled":False,"can_send":False,
              "smtp_messages_sent":0,"messages_fetched":0}
        with (patch.object(MODULE.IDENTITY,"inspect_metadata",
                           return_value={"keychain_item_exists":True}),
              patch.object(MODULE.IDENTITY,"prepared_spec",
                           return_value=self.spec),
              patch.object(MODULE.AUTH,"inspect_only",
                           return_value=fake) as probe):
            result=MODULE.check_only(tty_check=lambda:True,
                confirm=lambda _:"AUTH",secret_reader=object(),
                connections=object())
            self.assertTrue(result["ok"])
            self.assertFalse(result["can_send"])
            self.assertEqual(result["smtp_messages_sent"],0)
            self.assertEqual(result["messages_fetched"],0)
            self.assertFalse(result["outbound_enabled"])
            self.assertEqual(probe.call_count,1)

    def test_mock_failure_does_not_become_send_release(self):
        fake={"ok":False,"imap_authenticated":True,
              "smtp_authenticated":False,
              "failure_code":"smtp_auth_or_connection_failed",
              "outbound_enabled":False,"can_send":False,
              "smtp_messages_sent":0,"messages_fetched":0}
        with (patch.object(MODULE.IDENTITY,"inspect_metadata",
                           return_value={"keychain_item_exists":True}),
              patch.object(MODULE.IDENTITY,"prepared_spec",
                           return_value=self.spec),
              patch.object(MODULE.AUTH,"inspect_only",
                           return_value=fake)):
            result=MODULE.check_only(tty_check=lambda:True,
                confirm=lambda _:"AUTH",secret_reader=object(),
                connections=object())
            self.assertFalse(result["ok"])
            self.assertFalse(result["can_send"])
            self.assertEqual(result["smtp_messages_sent"],0)

    def test_bad_auth_adapter_claiming_send_rejected(self):
        fake={"ok":True,"imap_authenticated":True,
              "smtp_authenticated":True,"failure_code":None,
              "outbound_enabled":True,"can_send":True,
              "smtp_messages_sent":1,"messages_fetched":0}
        with (patch.object(MODULE.IDENTITY,"inspect_metadata",
                           return_value={"keychain_item_exists":True}),
              patch.object(MODULE.IDENTITY,"prepared_spec",
                           return_value=self.spec),
              patch.object(MODULE.AUTH,"inspect_only",
                           return_value=fake)):
            with self.assertRaises(MODULE.AuthOnlyRefused):
                MODULE.check_only(tty_check=lambda:True,
                    confirm=lambda _:"AUTH",secret_reader=object(),
                    connections=object())

    def test_crm_owner_changed_during_auth_refuses_success(self):
        fake={"ok":True,"imap_authenticated":True,
              "smtp_authenticated":True,"failure_code":None,
              "outbound_enabled":False,"can_send":False,
              "smtp_messages_sent":0,"messages_fetched":0}
        with (patch.object(MODULE.IDENTITY,"inspect_metadata",
                           return_value={"keychain_item_exists":True}),
              patch.object(MODULE.IDENTITY,"prepared_spec",
                           return_value=SimpleNamespace(sender="other@example.test")),
              patch.object(MODULE.AUTH,"inspect_only",
                           return_value=fake)):
            with self.assertRaises(MODULE.AuthOnlyRefused):
                MODULE.check_only(tty_check=lambda:True,
                    confirm=lambda _:"AUTH",secret_reader=object(),
                    connections=object())


if __name__=="__main__":
    unittest.main()
