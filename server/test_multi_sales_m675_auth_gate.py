"""M6-75 strict AUTH admission, only fictional mailboxes and fake sockets."""
from __future__ import annotations

import os
import unittest
from unittest.mock import Mock,patch

import multi_sales_mail_hub_auth_gate_m675 as GATE
import multi_sales_mail_hub_queue_init_m673 as INIT
from test_multi_sales_m672_readonly_worker import EmployeeSidecarTests


class IsolatedAuthenticationAdmissionTests(unittest.TestCase):
    def setUp(self):
        fixture=EmployeeSidecarTests(
            "test_two_independent_real_os_processes_private_status_no_queue")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        # A wholly fictional mailbox on the company's domain is needed for
        # M6-62's strict AUTH-only domain guard; nothing real is contacted.
        fixture.fx.conn.execute("""UPDATE channel_accounts SET
              address_normalized='fictional.employee@lanjingchemical.com'
              WHERE id='mail_new'""")
        fixture.fx.conn.commit()
        self.spec=fixture.folder("usr_new","mail_new")
        INIT.enroll_disabled(fixture.db,fixture.root,"usr_new","mail_new")
        fixture._start("usr_new","mail_new")
        self.db=fixture.db
        self.root=fixture.root
        self.owner="usr_new"
        self.account="mail_new"

    def metadata(self,reader,confirmed=True):
        return GATE.inspect_metadata_only(
            self.db,self.root,self.owner,self.account,
            metadata_reader=reader,confirmed=confirmed)

    def auth(self,metadata,password_reader,factory,confirmed=True):
        return GATE.verify_auth_only_in_short_lived_process(
            self.db,self.root,self.owner,self.account,
            confirmed=confirmed,metadata_reader=metadata,
            password_reader=password_reader,auth_factory=factory)

    def test_missing_metadata_no_auth_and_no_password_read(self):
        item=Mock()
        item.exists.return_value=False
        secret=Mock()
        factory=Mock()
        with patch.dict(os.environ,{GATE.AUTH_ONLY_GATE:"1"}):
            with self.assertRaisesRegex(GATE.AdmissionRefused,
                                        "not provisioned"):
                self.auth(item,secret,factory)
        item.exists.assert_called_once()
        secret.load.assert_not_called()
        factory.imap.assert_not_called()
        factory.smtp.assert_not_called()

    def test_auth_only_requires_separate_gate_and_confirmation(self):
        item,secret,factory=Mock(),Mock(),Mock()
        with patch.dict(os.environ,{GATE.AUTH_ONLY_GATE:"0"}):
            with self.assertRaises(GATE.AdmissionRefused):
                self.auth(item,secret,factory)
        with patch.dict(os.environ,{GATE.AUTH_ONLY_GATE:"1"}):
            with self.assertRaises(GATE.AdmissionRefused):
                self.auth(item,secret,factory,confirmed=False)
        item.exists.assert_not_called()
        secret.load.assert_not_called()

    def test_metadata_presence_not_a_login_or_send_grant(self):
        item=Mock()
        item.exists.return_value=True
        report=self.metadata(item)
        self.assertEqual(report["keychain_metadata"],"present")
        self.assertFalse(report["imap_authenticated"])
        self.assertFalse(report["smtp_authenticated"])
        self.assertFalse(report["auth_attempted"])
        self.assertFalse(report["can_send"])
        self.assertFalse(report["password_read"])

    def test_missing_metadata_honestly_reported(self):
        item=Mock()
        item.exists.return_value=False
        report=self.metadata(item)
        self.assertEqual(report["keychain_metadata"],"missing")
        self.assertEqual(report["credential_available"],"missing")
        self.assertFalse(report["can_send"])

    def test_refuse_wrong_owner_before_checking_keychain(self):
        probe=Mock()
        with self.assertRaises(GATE.AdmissionRefused):
            GATE.inspect_metadata_only(
                self.db,self.root,"usr_iris","mail_new",
                metadata_reader=probe,confirmed=True)
        probe.exists.assert_not_called()

    def test_revoked_owner_during_metadata_fails_closed(self):
        def revoke(*_args,**_kwargs):
            self.fx.fx.conn.execute("""UPDATE user_channel_bindings SET
                active=0 WHERE user_id='usr_new' AND account_id='mail_new'""")
            self.fx.fx.conn.commit()
            return True
        probe=Mock()
        probe.exists.side_effect=revoke
        with self.assertRaises(GATE.AdmissionRefused):
            self.metadata(probe)

    def test_wrong_metadata_type_is_never_treated_as_presence(self):
        probe=Mock()
        probe.exists.return_value="true"
        with self.assertRaises(GATE.AdmissionRefused):
            self.metadata(probe)

    def test_metadata_reader_failure_never_exposes_secret(self):
        import multi_sales_mail_hub_readiness_m674 as R
        probe=Mock()
        probe.exists.side_effect=R.ReadinessError("fake password private")
        with self.assertRaises(GATE.AdmissionRefused) as ctx:
            self.metadata(probe)
        self.assertNotIn("fake password private",str(ctx.exception))

    def test_mocked_auth_only_login_list_and_noop_never_send(self):
        item=Mock()
        item.exists.return_value=True
        reader=Mock()
        reader.load.return_value="fictional-test-secret"
        imap=Mock()
        imap.list.return_value=("OK",[b"INBOX"])
        smtp=Mock()
        smtp.noop.return_value=(250,b"OK")
        factory=Mock()
        factory.imap.return_value=imap
        factory.smtp.return_value=smtp
        with patch.dict(os.environ,{GATE.AUTH_ONLY_GATE:"1"}):
            result=self.auth(item,reader,factory)
        self.assertTrue(result["imap_authenticated"])
        self.assertTrue(result["smtp_authenticated"])
        self.assertTrue(result["auth_attempted"])
        self.assertFalse(result["send_authorized"])
        self.assertFalse(result["can_send"])
        self.assertFalse(result["mail_sent"])
        self.assertEqual(result["queue_jobs"],0)
        imap.login.assert_called_once_with(self.spec.sender,
                                           "fictional-test-secret")
        smtp.login.assert_called_once_with(self.spec.sender,
                                           "fictional-test-secret")
        imap.list.assert_called_once()
        smtp.noop.assert_called_once()
        imap.logout.assert_called_once()
        smtp.quit.assert_called_once()
        smtp.sendmail.assert_not_called()
        imap.fetch.assert_not_called()
        self.assertNotIn("fictional-test-secret",str(result))

    def test_wrong_credential_blocks_provider_connections(self):
        item=Mock()
        item.exists.return_value=True
        reader=Mock()
        reader.load.side_effect=ValueError("fictional-secret-DONT-LOG")
        factory=Mock()
        with patch.dict(os.environ,{GATE.AUTH_ONLY_GATE:"1"}):
            with self.assertRaises(GATE.AdmissionRefused) as ctx:
                self.auth(item,reader,factory)
        self.assertNotIn("fictional-secret-DONT-LOG",str(ctx.exception))
        factory.imap.assert_not_called()
        factory.smtp.assert_not_called()

    def test_account_revocation_during_auth_prevents_smtp(self):
        item=Mock()
        item.exists.return_value=True
        reader=Mock()
        reader.load.return_value="fictional-only"
        imap=Mock()
        def revoked_folder_list():
            self.fx.fx.conn.execute("""UPDATE user_channel_bindings
                  SET active=0 WHERE user_id='usr_new'
                  AND account_id='mail_new'""")
            self.fx.fx.conn.commit()
            return ("OK",[b"INBOX"])
        imap.list.side_effect=revoked_folder_list
        factory=Mock()
        factory.imap.return_value=imap
        with patch.dict(os.environ,{GATE.AUTH_ONLY_GATE:"1"}):
            with self.assertRaises(GATE.AdmissionRefused):
                self.auth(item,reader,factory)
        factory.smtp.assert_not_called()
        imap.logout.assert_called_once()


if __name__=="__main__":
    unittest.main()
