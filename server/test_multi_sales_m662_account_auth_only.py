"""M6-62 per-employee Keychain and TLS AUTH-only readiness, mock-only tests."""
from __future__ import annotations

import io
import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock,patch

import multi_sales_mail_hub_auth_m662 as AUTH
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
from test_multi_sales_m660_process_workers import PerAccountProcessTests


class FakeIMAP:
    def __init__(self,host,port,ssl_context,timeout):
        self.host=host
        self.port=port
        self.commands=[]
        self.closed=False
    def login(self,account,secret):
        self.commands.append(("login",account,secret))
        if secret=="reject":
            raise ValueError("contains-PRIVATE-DONT-LOG")
    def list(self):
        self.commands.append(("list",))
        return "OK",[b"INBOX"]
    def logout(self):
        self.commands.append(("logout",))
        self.closed=True


class FakeSMTP:
    def __init__(self,host,port,context,timeout):
        self.host=host
        self.port=port
        self.commands=[]
        self.closed=False
    def login(self,account,secret):
        self.commands.append(("login",account,secret))
        if secret=="reject":
            raise ValueError("contains-PRIVATE-DONT-LOG")
    def noop(self):
        self.commands.append(("noop",))
        return 250,b"OK"
    def quit(self):
        self.commands.append(("quit",))
        self.closed=True


class AuthOnlyDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        fixture=PerAccountProcessTests("test_three_real_os_processes_have_distinct_pid_and_queue")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.db=fixture.db
        self.conn=fixture.conn
        self.root=fixture.root
        self.accounts=fixture.accounts
        for uid,aid,_ in self.accounts:
            sender="trial-"+uid+"@lanjingchemical.com"
            self.conn.execute("UPDATE channel_accounts SET address_normalized=? WHERE id=?",
                              (sender,aid))
            self.conn.execute("""UPDATE mailbox_transport_profiles
              SET transport_key=? WHERE mailbox_account_id=?""",
              (AUTH.ENDPOINT,aid))
        self.conn.commit()

    def spec(self,index):
        uid,aid,_=self.accounts[index]
        return AUTH.bound_auth_spec(self.db,uid,aid,self.root)

    def factory(self):
        calls={"imap":[],"smtp":[]}
        def imap(host,port,ssl_context,timeout):
            item=FakeIMAP(host,port,ssl_context,timeout)
            calls["imap"].append(item)
            return item
        def smtp(host,port,context,timeout):
            item=FakeSMTP(host,port,context,timeout)
            calls["smtp"].append(item)
            return item
        return AUTH.HostingerAuthOnlyFactory(
            imap_cls=imap,smtp_cls=smtp,ssl_context_factory=lambda:object()),calls

    def test_distinct_mailboxes_have_distinct_new_keychain_services(self):
        specs=[self.spec(i) for i in range(3)]
        self.assertEqual(len({s.slot for s in specs}),3)
        self.assertEqual(len({AUTH.descriptor(s).service for s in specs}),3)
        self.assertTrue(all("4193" in AUTH.descriptor(s).service for s in specs))
        self.assertFalse(any(s.keychain_service=="com.lanjing.crm.email.iris"
                             for s in specs))

    def test_explicit_confirmation_required_before_credential_access(self):
        spec=self.spec(1)
        class NeverRead:
            def load(self,*args):raise AssertionError("Keychain unexpectedly accessed")
        with self.assertRaises(AUTH.AuthDiagnosticError):
            AUTH.verify_auth_only(spec,NeverRead(),None,confirmed=False)

    def test_mac_keychain_reader_passes_only_bound_service_and_account(self):
        spec=self.spec(1)
        fake_result=Mock(returncode=0,stdout="secret-from-test-only\n")
        runner=Mock(return_value=fake_result)
        secret=AUTH.MacKeychainReader(runner=runner,platform="darwin").load(spec)
        self.assertEqual(secret,"secret-from-test-only")
        call=runner.call_args
        self.assertEqual(call.args[0][:2],["/usr/bin/security","find-generic-password"])
        self.assertEqual(call.args[0][call.args[0].index("-s")+1],spec.keychain_service)
        self.assertEqual(call.args[0][call.args[0].index("-a")+1],spec.sender)
        self.assertNotIn("secret-from-test-only",str(call))

    def test_keychain_missing_or_wrong_os_does_not_return_secret(self):
        spec=self.spec(0)
        with self.assertRaises(AUTH.AuthDiagnosticError):
            AUTH.MacKeychainReader(runner=Mock(),platform="linux").load(spec)
        with self.assertRaises(AUTH.AuthDiagnosticError):
            AUTH.MacKeychainReader(runner=Mock(return_value=Mock(
                returncode=44,stdout="not-to-show")),platform="darwin").load(spec)

    def test_three_individual_auth_only_probes_use_unique_connections_no_send(self):
        specs=[self.spec(i) for i in range(3)]
        factory,calls=self.factory()
        for i,spec in enumerate(specs):
            fake=Mock()
            fake.load=Mock(return_value="synthetic-test-password-"+str(i))
            result=AUTH.verify_auth_only(spec,fake,factory,confirmed=True)
            self.assertTrue(result["ok"])
            self.assertTrue(result["imap_authenticated"])
            self.assertTrue(result["smtp_authenticated"])
            self.assertFalse(result["mail_read"])
            self.assertFalse(result["mail_sent"])
            self.assertFalse(result["outbound_enabled"])
            self.assertFalse(result["send_authorized"])
            self.assertNotIn("synthetic-test-password",str(result))
        self.assertEqual(len(calls["smtp"]),3)
        self.assertEqual(len(calls["imap"]),3)
        for i,spec in enumerate(specs):
            imap=calls["imap"][i]
            smtp=calls["smtp"][i]
            self.assertEqual((imap.host,imap.port),(AUTH.HOST_IMAP,993))
            self.assertEqual((smtp.host,smtp.port),(AUTH.HOST_SMTP,465))
            self.assertEqual([x[0] for x in imap.commands],
                             ["login","list","logout"])
            self.assertEqual([x[0] for x in smtp.commands],
                             ["login","noop","quit"])
            self.assertEqual(imap.commands[0][1],spec.sender)
            self.assertEqual(smtp.commands[0][1],spec.sender)
            self.assertTrue(imap.closed)
            self.assertTrue(smtp.closed)

    def test_wrong_account_binding_cannot_probe_other_owner(self):
        with self.assertRaises(HUB.MailHubRegistryError):
            AUTH.bound_auth_spec(self.db,"usr_alex","mail_iris",self.root)

    def test_legacy_alex_forbidden_even_if_transport_is_4193(self):
        self.conn.execute("""UPDATE channel_accounts SET
          address_normalized='alex@lanjingchemical.com'
          WHERE id='mail_alex_lanjing'""")
        self.conn.commit()
        with self.assertRaises(AUTH.AuthDiagnosticError):
            self.spec(0)

    def test_4192_endpoint_never_accepted_for_4193_probe(self):
        self.conn.execute("""UPDATE mailbox_transport_profiles SET
           transport_key='http://127.0.0.1:4192'
           WHERE mailbox_account_id='mail_iris'""")
        self.conn.commit()
        with self.assertRaises(AUTH.AuthDiagnosticError):
            self.spec(1)

    def test_revoke_owner_binding_prevents_credential_lookup(self):
        self.conn.execute("""UPDATE user_channel_bindings
          SET active=0 WHERE user_id='usr_new' AND account_id='mail_new'""")
        self.conn.commit()
        with self.assertRaises(HUB.MailHubRegistryError):
            self.spec(2)

    def test_keychain_service_tamper_rejected_without_probe(self):
        spec=self.spec(1)
        for wrong in ("com.lanjing.crm.email.iris",
                      "com.lanjing.crm.mailhub.4193."+spec.slot[:32]+"fake"):
            with self.assertRaises(AUTH.AuthDiagnosticError):
                AUTH.descriptor(replace(spec,keychain_service=wrong))
        with self.assertRaises(AUTH.AuthDiagnosticError):
            AUTH.descriptor(replace(spec,slot="0"*64))

    def test_imap_failure_closes_session_and_no_smtp_connection(self):
        spec=self.spec(1)
        factory,calls=self.factory()
        with self.assertRaises(AUTH.AuthDiagnosticError):
            AUTH.verify_auth_only(spec,Mock(load=Mock(return_value="reject")),
                                  factory,confirmed=True)
        self.assertEqual(len(calls["imap"]),1)
        self.assertEqual(len(calls["smtp"]),0)
        self.assertTrue(calls["imap"][0].closed)

    def test_smtp_failure_closes_both_sessions(self):
        spec=self.spec(1)
        factory,calls=self.factory()
        class RejectSMTP(FakeSMTP):
            def login(self,account,secret):
                raise ValueError("contains-PRIVATE-DONT-LOG")
        def failing_smtp(host,port,context,timeout):
            item=RejectSMTP(host,port,context,timeout)
            calls["smtp"].append(item)
            return item
        factory.smtp_cls=failing_smtp
        with self.assertRaises(AUTH.AuthDiagnosticError) as caught:
            AUTH.verify_auth_only(spec,Mock(load=Mock(return_value="test-pass")),
                                  factory,confirmed=True)
        self.assertNotIn("contains-PRIVATE-DONT-LOG",str(caught.exception))
        self.assertTrue(all(x.closed for x in calls["imap"]))
        self.assertEqual(len(calls["smtp"]),1)
        self.assertTrue(calls["smtp"][0].closed)

    def test_owner_revoked_between_imap_list_and_smtp_login(self):
        spec=self.spec(1)
        factory,calls=self.factory()
        checks=[]
        def recheck(candidate):
            checks.append(candidate.account_id)
            if len(checks)==2:
                raise AUTH.AuthDiagnosticError("Revoked after IMAP")
        with self.assertRaises(AUTH.AuthDiagnosticError):
            AUTH.verify_auth_only(
                spec,Mock(load=Mock(return_value="mock-secret")),
                factory,confirmed=True,account_check=recheck)
        self.assertEqual(len(checks),2)
        self.assertEqual(len(calls["imap"]),1)
        self.assertEqual(len(calls["smtp"]),0)
        self.assertTrue(calls["imap"][0].closed)

    def test_owner_revoked_after_smtp_noop_prevents_success(self):
        spec=self.spec(2)
        factory,calls=self.factory()
        checks=[]
        def recheck(candidate):
            checks.append(candidate.account_id)
            if len(checks)==3:
                raise AUTH.AuthDiagnosticError("Revoked after SMTP")
        with self.assertRaises(AUTH.AuthDiagnosticError):
            AUTH.verify_auth_only(
                spec,Mock(load=Mock(return_value="mock-secret")),
                factory,confirmed=True,account_check=recheck)
        self.assertEqual(len(checks),3)
        self.assertEqual(len(calls["imap"]),1)
        self.assertEqual(len(calls["smtp"]),1)
        self.assertTrue(calls["imap"][0].closed)
        self.assertTrue(calls["smtp"][0].closed)

    def test_diagnose_rechecks_current_binding_during_both_steps(self):
        uid,account,_=self.accounts[1]
        factory,calls=self.factory()
        class RevokingIMAP(FakeIMAP):
            def list(inner):
                # Simulate admin suspension while IMAP is already logged in.
                self.conn.execute(
                    "UPDATE crm_users SET status='suspended' WHERE id=?",(uid,))
                self.conn.commit()
                return ("OK",[b"INBOX"])
        def factory_imap(host,port,ssl_context,timeout):
            value=RevokingIMAP(host,port,ssl_context,timeout)
            calls["imap"].append(value)
            return value
        factory.imap_cls=factory_imap
        with self.assertRaises(HUB.MailHubRegistryError):
            AUTH.diagnose(self.db,uid,account,self.root,
                reader=Mock(load=Mock(return_value="mock-secret")),
                factory=factory,confirmed=True)
        self.assertEqual(len(calls["smtp"]),0)
        self.assertTrue(calls["imap"][0].closed)

    def test_private_smtp_exception_not_chained_to_public_error(self):
        spec=self.spec(1)
        factory,calls=self.factory()
        class SecretReject(FakeSMTP):
            def noop(self):
                raise RuntimeError("SENSITIVE_TEST_SECRET")
        def fake_smtp(host,port,context,timeout):
            conn=SecretReject(host,port,context,timeout)
            calls["smtp"].append(conn)
            return conn
        factory.smtp_cls=fake_smtp
        with self.assertRaises(AUTH.AuthDiagnosticError) as caught:
            AUTH.verify_auth_only(
                spec,Mock(load=Mock(return_value="mock-secret")),
                factory,confirmed=True)
        self.assertNotIn("SENSITIVE_TEST_SECRET",str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(all(x.closed for x in calls["smtp"]))

    def test_diagnostic_does_not_change_synthetic_crm_or_queue(self):
        spec=self.spec(2)
        before=self.conn.total_changes
        files={x.name for x in Path(self.fx.fixture.temp.name).iterdir()}
        factory,_=self.factory()
        result=AUTH.verify_auth_only(spec,Mock(load=Mock(return_value="mock-secret")),
                                     factory,confirmed=True)
        self.assertTrue(result["ok"])
        self.assertEqual(before,self.conn.total_changes)
        self.assertEqual(files,{x.name for x in Path(self.fx.fixture.temp.name).iterdir()})


if __name__=="__main__":unittest.main()
