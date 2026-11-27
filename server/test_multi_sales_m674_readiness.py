"""M6-74 fake-only per-account credential reference / metadata diagnostics."""
from __future__ import annotations

import json
import os
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock,patch

import multi_sales_mail_hub_readiness_m674 as AUTH
import multi_sales_mail_hub_sidecar_m672 as SIDECAR
from test_multi_sales_m673_queue_init import DormantStorageTests


class ReadinessIsolationTests(unittest.TestCase):
    def setUp(self):
        fixture=DormantStorageTests(
            "test_one_account_empty_privileged_files_but_never_send")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.root=fixture.fx.root
        self.db=fixture.fx.db
        self.spec=fixture.spec
        self.fx.enroll()
        self.fx.fx._start("usr_new","mail_new")

    def audit(self):
        return AUTH.inspect_readonly(self.db,self.root,
                                     "usr_new","mail_new")

    def test_owner_queue_bound_to_unique_credential_reference(self):
        result=self.audit()
        self.assertTrue(result["per_account_binding_valid"])
        self.assertEqual(result["credential_reference"]["account"],
                         self.spec.sender)
        self.assertEqual(result["credential_reference"]["service"],
                         self.spec.keychain_service)
        self.assertFalse(result["legacy_shared_credential_reused"])
        self.assertEqual(result["keychain_metadata"],"not_checked")
        self.assertEqual(result["credential_available"],"not_verified")
        self.assertEqual(result["imap_authentication"],"not_tested")
        self.assertEqual(result["smtp_authentication"],"not_tested")
        self.assertFalse(result["can_send"])
        self.assertFalse(result["credential_loaded"])
        self.assertEqual(result["smtp_messages_sent"],0)

    def test_wrong_owner_never_reaches_metadata_reader(self):
        with self.assertRaises(AUTH.ReadinessError):
            AUTH.inspect_readonly(self.db,self.root,"usr_iris","mail_new")

    def test_legacy_alex_cannot_get_new_credential_descriptor(self):
        alex=self.fx.fx.folder("usr_alex","mail_alex_lanjing")
        with self.assertRaises(AUTH.ReadinessError):
            AUTH.descriptor(alex)

    def test_forged_credential_namespace_or_account_rejected(self):
        for variant in (replace(self.spec,keychain_service="old.shared"),
                        replace(self.spec,keychain_account="someone@example.test"),
                        replace(self.spec,slot="0"*64)):
            with self.assertRaises(AUTH.ReadinessError):
                AUTH.descriptor(variant)

    def test_metadata_reader_defaults_deny_never_invokes_process(self):
        fake=Mock()
        reader=AUTH.MetadataOnlyReader(runner=fake,platform="darwin")
        with self.assertRaises(AUTH.ReadinessError):
            reader.exists(self.spec)
        with self.assertRaises(AUTH.ReadinessError):
            reader.exists(self.spec,confirmed=True)
        fake.assert_not_called()

    def test_mock_metadata_command_never_requests_password(self):
        runner=Mock(return_value=Mock(returncode=0,stdout=b"fake-secret",
                                      stderr=b"fake-secret"))
        reader=AUTH.MetadataOnlyReader(runner=runner,platform="darwin")
        with patch.dict(os.environ,{AUTH.METADATA_GATE:"1"}):
            self.assertTrue(reader.exists(self.spec,confirmed=True))
        args=runner.call_args.args[0]
        self.assertEqual(args[:2],["/usr/bin/security","find-generic-password"])
        self.assertNotIn("-w",args)
        self.assertNotIn("-g",args)
        self.assertEqual(args[args.index("-s")+1],self.spec.keychain_service)
        self.assertEqual(args[args.index("-a")+1],self.spec.sender)
        self.assertNotIn("fake-secret",str(args))

    def test_missing_metadata_is_not_auth_success(self):
        runner=Mock(return_value=Mock(returncode=44,stdout=b"",stderr=b""))
        with patch.dict(os.environ,{AUTH.METADATA_GATE:"1"}):
            self.assertFalse(AUTH.MetadataOnlyReader(
                runner=runner,platform="darwin").exists(
                    self.spec,confirmed=True))
        result=self.audit()
        self.assertEqual(result["credential_available"],"not_verified")
        self.assertFalse(result["can_send"])

    def test_metadata_lookup_error_hides_its_output(self):
        fake=Mock(return_value=Mock(returncode=7,
                    stdout=b"DO-NOT-PRINT",stderr=b"DO-NOT-PRINT"))
        with patch.dict(os.environ,{AUTH.METADATA_GATE:"1"}):
            with self.assertRaises(AUTH.ReadinessError) as error:
                AUTH.MetadataOnlyReader(
                    runner=fake,platform="darwin").exists(
                    self.spec,confirmed=True)
        self.assertNotIn("DO-NOT-PRINT",str(error.exception))

    def test_revoked_owner_fails_closed_even_when_old_status_is_fresh(self):
        self.fx.fx.fx.conn.execute("""UPDATE user_channel_bindings SET active=0
               WHERE user_id='usr_new' AND account_id='mail_new'""")
        self.fx.fx.fx.conn.commit()
        with self.assertRaises(AUTH.ReadinessError):
            self.audit()

    def test_corrupt_queue_fails_closed_not_auth_ready(self):
        self.spec.queue_path.write_bytes(b"not sqlite")
        with self.assertRaises(AUTH.ReadinessError):
            self.audit()

    def test_stale_sidecar_rejected(self):
        path=SIDECAR.status_path(self.spec)
        current=json.loads(path.read_text())
        current["last_checked_unix"]=int(time.time())-100
        path.write_text(json.dumps(current))
        with self.assertRaises(AUTH.ReadinessError):
            self.audit()

    def test_sidecar_claiming_secret_loaded_rejected(self):
        path=SIDECAR.status_path(self.spec)
        current=json.loads(path.read_text())
        current["credential_loaded"]=True
        path.write_text(json.dumps(current))
        with self.assertRaises(AUTH.ReadinessError):
            self.audit()


if __name__=="__main__":
    unittest.main()
