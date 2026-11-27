"""M6-62 no-network, synthetic-only Keychain/IMAP/SMTP auth-only verification."""
from __future__ import annotations

import subprocess
import unittest
from dataclasses import replace

import multi_sales_mail_hub_credential_m662 as AUTH
from test_multi_sales_m661_transport_preflight import AccountIsolatedTransportTests


class FakeIMAP:
    calls=[]
    def __init__(self,host,port,*,ssl_context,timeout):
        self.calls.append(("connect",host,port,timeout))
        self.closed=False
    def login(self,sender,password):
        self.calls.append(("login",sender))
        if not password.startswith("fictional-"):
            raise ValueError("mock_credentials_rejected")
    def list(self):
        self.calls.append(("list",))
        return ("OK",[b"INBOX"])
    def logout(self):
        self.closed=True
        self.calls.append(("logout",))


class FakeSMTP:
    calls=[]
    def __init__(self,host,port,*,context,timeout):
        self.calls.append(("connect",host,port,timeout))
        self.closed=False
    def login(self,sender,password):
        self.calls.append(("login",sender))
        if not password.startswith("fictional-"):
            raise ValueError("mock_credentials_rejected")
    def noop(self):
        self.calls.append(("noop",))
        return (250,b"OK")
    def quit(self):
        self.closed=True
        self.calls.append(("quit",))
    def close(self):
        self.closed=True


class KeychainAuthOnlyTests(unittest.TestCase):
    def setUp(self):
        fixture=AccountIsolatedTransportTests(
            "test_three_real_os_workers_mock_imap_smtp_isolated_no_send")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        # This module exercises a future 4193-only fictional cutover.
        # The actual Alex 4192 route is never updated.
        fixture.conn.execute(
            "UPDATE mailbox_transport_profiles SET transport_key=? "
            "WHERE mailbox_account_id='mail_alex_lanjing'",
            ("http://127.0.0.1:4193",))
        fixture.conn.commit()
        FakeIMAP.calls=[]
        FakeSMTP.calls=[]

    def spec(self,i):
        return self.fx.spec(i)

    def reader(self):
        calls=[]
        def fake_security(args,**kwargs):
            calls.append((args,kwargs))
            return subprocess.CompletedProcess(args,0,
                 stdout=b"fictional-only-password\n",stderr=b"")
        return AUTH.KeychainReader(runner=fake_security,platform="darwin"),calls

    def connections(self,*,imap_cls=FakeIMAP,smtp_cls=FakeSMTP):
        return AUTH.AuthOnlyConnections(
            imap_cls=imap_cls,smtp_cls=smtp_cls,tls_factory=lambda: object())

    def test_three_accounts_use_distinct_keychain_references(self):
        reader,calls=self.reader()
        secrets=[]
        for index in range(3):
            spec=self.spec(index)
            secrets.append(reader.read(spec))
            self.assertEqual(calls[-1][0],[
                "/usr/bin/security","find-generic-password",
                "-s",spec.keychain_service,"-a",spec.keychain_account,"-w"])
            self.assertTrue(calls[-1][1]["capture_output"])
            self.assertEqual(calls[-1][1]["timeout"],10)
            self.assertNotIn("fictional-only-password"," ".join(calls[-1][0]))
        self.assertEqual(len({x[0][3] for x in calls}),3)
        self.assertEqual(len({x[0][5] for x in calls}),3)
        self.assertEqual(secrets,["fictional-only-password"]*3)

    def test_mock_connections_use_correct_mailbox_login_no_smtp_send(self):
        for i in range(3):
            spec=self.spec(i)
            result=self.connections().probe(spec,"fictional-only-password")
            self.assertTrue(result["ok"],result)
            self.assertFalse(result["can_send"])
            self.assertFalse(result["outbound_enabled"])
            self.assertEqual(result["smtp_messages_sent"],0)
            self.assertEqual(result["messages_fetched"],0)
            self.assertNotIn("fictional-only-password",str(result))
            self.assertIn(("login",spec.sender),FakeIMAP.calls)
            self.assertIn(("login",spec.sender),FakeSMTP.calls)
        self.assertEqual(sum(x[0]=="noop" for x in FakeSMTP.calls),3)
        self.assertFalse(any(x[0]=="sendmail" for x in FakeSMTP.calls))

    def test_bad_keychain_identity_rejected_before_access(self):
        original=self.spec(1)
        reader,calls=self.reader()
        for spec in (
            replace(original,keychain_service="com.lanjing.crm.email.iris"),
            replace(original,keychain_account="alex@example.test"),
            replace(original,slot="0"*64),
            replace(original,queue_path=original.control_path)):
            with self.assertRaises(AUTH.CredentialAuthError):
                reader.read(spec)
        self.assertEqual(calls,[])

    def test_secret_not_reported_in_errors(self):
        spec=self.spec(0)
        sentinel="fictional-super-private-credential"
        def bad(args,**kwargs):
            raise subprocess.TimeoutExpired(args,10,output=sentinel.encode())
        reader=AUTH.KeychainReader(runner=bad,platform="darwin")
        with self.assertRaises(AUTH.CredentialAuthError) as caught:
            reader.read(spec)
        self.assertNotIn(sentinel,str(caught.exception))
        self.assertEqual(str(caught.exception),"keychain_unavailable")

    def test_missing_credential_fails_closed(self):
        spec=self.spec(0)
        def missing(args,**kwargs):
            return subprocess.CompletedProcess(args,44,stdout=b"",stderr=b"test")
        reader=AUTH.KeychainReader(runner=missing,platform="darwin")
        with self.assertRaises(AUTH.CredentialAuthError):
            reader.read(spec)

    def test_imap_exception_stops_before_smtp(self):
        class OfflineIMAP(FakeIMAP):
            def login(self,sender,password):
                raise OSError("synthetic_timeout")
        spec=self.spec(1)
        result=self.connections(imap_cls=OfflineIMAP).probe(
            spec,"fictional-only-password")
        self.assertFalse(result["ok"])
        self.assertFalse(result["smtp_authenticated"])
        self.assertEqual(result["failure_code"],"imap_auth_or_connection_failed")
        self.assertEqual(FakeSMTP.calls,[])

    def test_smtp_exception_closes_and_never_sends(self):
        class OfflineSMTP(FakeSMTP):
            def noop(self):
                raise TimeoutError("fictional_network_failure")
        result=self.connections(smtp_cls=OfflineSMTP).probe(
            self.spec(2),"fictional-only-password")
        self.assertFalse(result["ok"])
        self.assertTrue(result["imap_authenticated"])
        self.assertFalse(result["smtp_authenticated"])
        self.assertEqual(result["failure_code"],"smtp_auth_or_connection_failed")
        self.assertNotIn("fictional_network_failure",str(result))

    def test_revoked_owner_cannot_read_keychain(self):
        self.fx.conn.execute("UPDATE crm_users SET status='suspended' WHERE id='usr_new'")
        self.fx.conn.commit()
        reader,calls=self.reader()
        with self.assertRaises(AUTH.CredentialAuthError):
            AUTH.inspect_only(self.fx.db,"usr_new","mail_new",
                self.fx.fx.root,reader=reader,connections=self.connections())
        self.assertEqual(calls,[])

    def test_legacy_alex_route_is_not_implicitly_migrated(self):
        reader,calls=self.reader()
        self.fx.conn.execute(
            "UPDATE mailbox_transport_profiles SET transport_key=? "
            "WHERE mailbox_account_id='mail_alex_lanjing'",
            ("http://127.0.0.1:4192",))
        self.fx.conn.commit()
        with self.assertRaisesRegex(AUTH.CredentialAuthError,
                                    "mailbox_unauthorized"):
            AUTH.inspect_only(self.fx.db,"usr_alex","mail_alex_lanjing",
                self.fx.fx.root,reader=reader,connections=self.connections())
        self.assertEqual(calls,[])

    def test_runtime_must_be_provisioned_and_mock_auth_fails_to_send(self):
        reader,calls=self.reader()
        spec=self.spec(0)
        result=AUTH.inspect_only(
            self.fx.db,spec.owner_user_id,spec.account_id,self.fx.fx.root,
            reader=reader,connections=self.connections())
        self.assertTrue(result["ok"])
        self.assertFalse(result["credential_cached"])
        self.assertFalse(result["can_send"])
        self.assertEqual(len(calls),1)

    def test_revocation_during_auth_refuses_ready_result(self):
        spec=self.spec(2)
        reader,calls=self.reader()
        class RevokingConnections:
            def probe(_unused,identity,password):
                self.fx.conn.execute(
                    "UPDATE crm_users SET status='suspended' WHERE id='usr_new'")
                self.fx.conn.commit()
                return {"ok":True,"can_send":False}
        with self.assertRaisesRegex(AUTH.CredentialAuthError,"mailbox_unauthorized"):
            AUTH.inspect_only(self.fx.db,spec.owner_user_id,spec.account_id,
                self.fx.fx.root,reader=reader,
                connections=RevokingConnections())
        self.assertEqual(len(calls),1)


if __name__=="__main__":
    unittest.main()
