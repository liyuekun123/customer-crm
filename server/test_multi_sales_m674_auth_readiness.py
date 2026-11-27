"""M6-74 mock-only credential attribution and non-sending auth probes."""
from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import multi_sales_mail_hub_auth_readiness_m674 as AUTH
import multi_sales_mail_hub_credential_m662 as M662
import multi_sales_mail_hub_queue_init_m673 as INIT
import multi_sales_mail_hub_runtime_m659 as RUNTIME
from test_multi_sales_m673_queue_init import DormantStorageTests


class TestCredentialAttribution(unittest.TestCase):
    def setUp(self):
        fx=DormantStorageTests(
            "test_one_account_empty_privileged_files_but_never_send")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.db=fx.fx.db
        self.root=fx.fx.root
        self.spec=fx.spec
        self.fx.enroll()

    def _spec(self,owner="usr_new",account="mail_new"):
        return AUTH.prepared_spec(self.db,owner,account,self.root)

    def test_valid_disabled_queue_binds_exact_account_service(self):
        spec=self._spec()
        self.assertEqual(spec,self.spec)
        self.assertEqual(spec.keychain_account,spec.sender)
        self.assertEqual(spec.keychain_service,
            "com.lanjing.crm.mailhub.4193."+spec.slot[:32])
        self.assertNotEqual(spec.keychain_service,"com.lanjing.crm.email.iris")
        self.assertEqual(M662.validate_spec(spec),None)

    def test_metadata_lookup_does_not_request_password_or_capture_output(self):
        seen=[]
        def runner(args,**kwargs):
            seen.append((args,kwargs))
            return SimpleNamespace(returncode=0)
        result=AUTH.inspect_metadata(
            self.db,"usr_new","mail_new",self.root,
            reader=AUTH.KeychainMetadataReader(runner=runner,
                                                platform="darwin"))
        self.assertTrue(result["keychain_item_exists"])
        self.assertFalse(result["credential_auth_verified"])
        self.assertFalse(result["keychain_password_read"])
        self.assertFalse(result["can_send"])
        self.assertEqual(result["smtp_messages_sent"],0)
        self.assertEqual(len(seen),1)
        args,kwargs=seen[0]
        self.assertEqual(args[0:2],
                         ["/usr/bin/security","find-generic-password"])
        self.assertEqual(args[-4:],
                         ["-s",self.spec.keychain_service,
                          "-a",self.spec.sender])
        self.assertNotIn("-w",args)
        self.assertNotIn("-g",args)
        self.assertIs(kwargs["stdout"],subprocess.DEVNULL)
        self.assertIs(kwargs["stderr"],subprocess.DEVNULL)
        self.assertFalse(kwargs["check"])

    def test_missing_keychain_item_never_falls_back_to_legacy_iris(self):
        reader=AUTH.KeychainMetadataReader(
            runner=lambda *args,**kwargs:SimpleNamespace(returncode=44),
            platform="darwin")
        result=AUTH.inspect_metadata(self.db,"usr_new","mail_new",
                                     self.root,reader=reader)
        self.assertFalse(result["keychain_item_exists"])
        self.assertFalse(result["legacy_iris_credential_fallback"])
        self.assertFalse(result["smtp_auth_tested"])
        self.assertFalse(result["imap_auth_tested"])

    def test_unknown_keychain_result_fails_closed(self):
        reader=AUTH.KeychainMetadataReader(
            runner=lambda *args,**kwargs:SimpleNamespace(returncode=1),
            platform="darwin")
        with self.assertRaises(AUTH.CredentialReadinessError):
            AUTH.inspect_metadata(self.db,"usr_new","mail_new",
                                  self.root,reader=reader)

    def test_keychain_metadata_probe_never_works_on_unsupported_platform(self):
        reader=AUTH.KeychainMetadataReader(platform="linux")
        with self.assertRaises(AUTH.CredentialReadinessError):
            reader.exists(self.spec)

    def test_cross_employee_owner_rejected_before_metadata_probe(self):
        touched=[]
        reader=AUTH.KeychainMetadataReader(
            runner=lambda *a,**k:touched.append(True),platform="darwin")
        with self.assertRaises(AUTH.CredentialReadinessError):
            AUTH.inspect_metadata(self.db,"usr_iris","mail_new",
                                  self.root,reader=reader)
        self.assertEqual(touched,[])

    def test_legacy_alex_cannot_enter_new_worker_credential_namespace(self):
        with self.assertRaises(AUTH.CredentialReadinessError):
            self._spec("usr_alex","mail_alex_lanjing")

    def test_missing_queue_or_control_refuses_keychain_metadata(self):
        self.spec.queue_path.unlink()
        with self.assertRaises(AUTH.CredentialReadinessError):
            self._spec()

    def test_wrong_queue_owner_refuses_keychain_metadata(self):
        with __import__("sqlite3").connect(self.spec.queue_path) as conn:
            conn.execute("""UPDATE m673_queue_identity
                SET owner_user_id='usr_other'""")
        with self.assertRaises(AUTH.CredentialReadinessError):
            self._spec()

    def test_owner_suspended_during_keychain_metadata_probe(self):
        def revoke(args,**kwargs):
            self.fx.fx.fx.conn.execute(
                "UPDATE crm_users SET status='suspended' WHERE id='usr_new'")
            self.fx.fx.fx.conn.commit()
            return SimpleNamespace(returncode=0)
        reader=AUTH.KeychainMetadataReader(runner=revoke,platform="darwin")
        with self.assertRaises(AUTH.CredentialReadinessError):
            AUTH.inspect_metadata(self.db,"usr_new","mail_new",
                                  self.root,reader=reader)

    def test_mock_only_auth_runs_no_network_or_send(self):
        class FakeReader:
            called=0
            def read(self,spec):
                self.called+=1
                return "fictional-only-test-value"
        class FakeConnections:
            called=0
            def probe(self,spec,secret):
                self.called+=1
                self._seen=(spec,secret)
                return {"ok":True,"imap_authenticated":True,
                  "smtp_authenticated":True,"failure_code":None,
                  "outbound_enabled":False,"can_send":False,
                  "smtp_messages_sent":0,"messages_fetched":0}
        reader=FakeReader()
        conn=FakeConnections()
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            result=AUTH.mock_auth_only(
                self.db,"usr_new","mail_new",self.root,
                reader=reader,connections=conn)
        self.assertTrue(result["test_only"])
        self.assertEqual(reader.called,1)
        self.assertEqual(conn.called,1)
        self.assertFalse(result["can_send"])
        self.assertFalse(result["queue_dispatch_enabled"])
        self.assertFalse(result["credential_cached"])
        self.assertEqual(result["real_smtp_actions"],0)

    def test_mock_auth_requires_fake_mailbox_and_synthetic_mode(self):
        class NoReader:
            def read(self,*_):
                raise AssertionError("Never read Keychain outside fake tests")
        class NoConnections:
            def probe(self,*_):
                raise AssertionError("Never connect mail outside fake tests")
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(AUTH.CredentialReadinessError):
                AUTH.mock_auth_only(self.db,"usr_new","mail_new",self.root,
                    reader=NoReader(),connections=NoConnections())

    def test_bad_mock_auth_transport_result_is_rejected(self):
        class DummyReader:
            def read(self,spec):
                return "fictional"
        class BadProbe:
            def probe(self,spec,secret):
                return {"ok":True,"can_send":True,"outbound_enabled":True,
                        "smtp_messages_sent":1,"messages_fetched":0}
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            with self.assertRaises(AUTH.CredentialReadinessError):
                AUTH.mock_auth_only(self.db,"usr_new","mail_new",self.root,
                    reader=DummyReader(),connections=BadProbe())

    def test_synthetic_mode_cannot_enable_real_keychain_or_network_clients(self):
        class NeverCalled:
            def read(self,*_):
                raise AssertionError("Must reject real auth transport first")
        with patch.dict(os.environ,{"CRM_TEST_MODE":"1"}):
            with self.assertRaises(AUTH.CredentialReadinessError):
                AUTH.mock_auth_only(self.db,"usr_new","mail_new",self.root,
                    reader=M662.KeychainReader(),connections=object())
            with self.assertRaises(AUTH.CredentialReadinessError):
                AUTH.mock_auth_only(self.db,"usr_new","mail_new",self.root,
                    reader=NeverCalled(),connections=M662.AuthOnlyConnections())

    def test_outbound_is_never_exposed(self):
        with self.assertRaises(AUTH.CredentialReadinessError):
            AUTH.forbid_outbound()


if __name__=="__main__":
    unittest.main()
