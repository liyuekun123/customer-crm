"""Keychain descriptor / real protocol contract, fully mocked, no network.

Never accesses production Keychain or actual Hostinger. Three synthetic
employees, synthetic CRM SQLite. No SMTP.sendmail method exists in mocks.
"""
from __future__ import annotations

import subprocess
import unittest
from dataclasses import replace
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_auth_probe_m662 as AUTH
from test_multi_sales_m660_process_workers import PerAccountProcessTests


class FakeRead:
    def __init__(self,identities):
        self.identities=dict(identities)
        self.calls=[]

    def read(self,ref):
        self.calls.append(ref)
        if ref not in self.identities:
            raise AUTH.MailAuthProbeError("No credential")
        return self.identities[ref]


class FakeIMAP:
    opened=[]
    def __init__(self,host,port,timeout):
        assert (host,port,timeout)==(
            AUTH.HOST_IMAP,AUTH.PORT_IMAP,AUTH.TIMEOUT_SECONDS)
        self.closed=False
        self.acct=None
        FakeIMAP.opened.append(self)

    def login(self,account,secret):
        if not secret.startswith("sample-pass-"):
            raise ValueError("IMAP password invalid (sensitive error details)")
        self.acct=account

    def list(self):
        if self.acct is None:raise RuntimeError("not logged in")
        return ("OK",[b"INBOX"])

    def logout(self):self.closed=True


class FakeSMTP:
    opened=[]
    def __init__(self,host,port,timeout):
        assert (host,port,timeout)==(
            AUTH.HOST_SMTP,AUTH.PORT_SMTP,AUTH.TIMEOUT_SECONDS)
        self.closed=False
        self.acct=None
        FakeSMTP.opened.append(self)

    def login(self,account,secret):
        if not secret.startswith("sample-pass-"):
            raise ValueError("SMTP password invalid (sensitive error details)")
        self.acct=account

    def noop(self):
        if self.acct is None:raise RuntimeError("not logged in")
        return (250,b"OK")

    def quit(self):self.closed=True
    def close(self):self.closed=True


class RealProtocolOfflineTests(unittest.TestCase):
    def setUp(self):
        fx=PerAccountProcessTests(
            "test_three_real_os_processes_have_distinct_pid_and_queue")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.db=fx.db
        self.accounts=fx.accounts
        FakeIMAP.opened.clear()
        FakeSMTP.opened.clear()

    def spec(self,index):
        user,aid,_=self.accounts[index]
        return RUNTIME.spec_for(HUB.inspect_readonly(
            self.db,user,aid),self.fx.root)

    def fake_read(self,specs):
        return FakeRead({AUTH.keychain_ref(s):
                         "sample-pass-"+s.slot for s in specs})

    def test_three_account_credentials_and_connections_independent(self):
        specs=[self.spec(i) for i in range(3)]
        reader=self.fake_read(specs)
        for spec in specs:
            report=AUTH.verify_one_shot(spec,secret_reader=reader,
                imap_cls=FakeIMAP,smtp_cls=FakeSMTP,
                account_check=lambda candidate,spec=spec:self.assertEqual(
                    candidate,spec))
            self.assertTrue(report["ok"])
            self.assertTrue(report["imap_authenticated"])
            self.assertTrue(report["smtp_authenticated"])
            self.assertFalse(report["send_enabled"])
            self.assertFalse(report["outbound_enabled"])
            self.assertEqual(report["emails_sent"],0)
            self.assertFalse(report["mail_read"])
        self.assertEqual(len(set(reader.calls)),3)
        self.assertEqual(len(FakeIMAP.opened),3)
        self.assertEqual(len(FakeSMTP.opened),3)
        self.assertTrue(all(s.closed for s in FakeSMTP.opened))
        self.assertTrue(all(i.closed for i in FakeIMAP.opened))
        self.assertEqual(
            [s.acct for s in FakeSMTP.opened],[s.sender for s in specs])
        self.assertEqual(
            [i.acct for i in FakeIMAP.opened],[s.sender for s in specs])

    def test_wrong_account_keychain_service_never_reuses_another_secret(self):
        first,second=self.spec(0),self.spec(1)
        reader=self.fake_read([second])
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.verify_one_shot(first,secret_reader=reader,
                imap_cls=FakeIMAP,smtp_cls=FakeSMTP,
                account_check=lambda _:None)
        self.assertEqual(len(FakeIMAP.opened),0)
        self.assertEqual(len(FakeSMTP.opened),0)

    def test_4192_alex_real_mailbox_cannot_be_probed(self):
        spec=replace(self.spec(0),sender=HUB.LEGACY_ALEX)
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.keychain_ref(spec)
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.keychain_ref(spec,iris_compatibility=True)

    def test_iris_legacy_item_only_iris_can_select(self):
        iris=replace(self.spec(1),sender=HUB.IRIS)
        ref=AUTH.keychain_ref(iris,iris_compatibility=True)
        self.assertEqual(ref.service,"com.lanjing.crm.email.iris")
        self.assertEqual(ref.account,HUB.IRIS)
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.keychain_ref(self.spec(2),iris_compatibility=True)

    def test_keychain_command_exact_account_no_shell_and_no_leak(self):
        spy=[]
        class Result:
            returncode=0
            stdout="sample-pass-private\n"
            stderr="private error never shown"
        def runner(argv,**kwargs):
            spy.append((argv,kwargs))
            return Result()
        ref=AUTH.keychain_ref(self.spec(2))
        secret=AUTH.MacKeychainReader(platform="darwin",runner=runner).read(ref)
        self.assertEqual(secret,"sample-pass-private")
        self.assertEqual(spy[0][0],[
            "/usr/bin/security","find-generic-password",
            "-s",ref.service,"-a",ref.account,"-w"])
        self.assertEqual(spy[0][1]["timeout"],10)
        self.assertTrue(spy[0][1]["capture_output"])
        self.assertFalse(spy[0][1]["check"])
        self.assertNotIn("sample-pass",str(spy))

    def test_missing_keychain_macos_or_timeout_fails_closed(self):
        ref=AUTH.keychain_ref(self.spec(1))
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.MacKeychainReader(platform="linux").read(ref)
        class Missing:
            returncode=44
            stdout="secret should be ignored"
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.MacKeychainReader(platform="darwin",
                runner=lambda *a,**k:Missing()).read(ref)
        def timeout(*args,**kwargs):
            raise subprocess.TimeoutExpired("/usr/bin/security",10)
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.MacKeychainReader(platform="darwin",runner=timeout).read(ref)

    def test_imap_failure_never_starts_smtp_nor_leaks_password(self):
        spec=self.spec(1)
        class RejectIMAP(FakeIMAP):
            def list(self):
                raise RuntimeError("private admin@example.test SECRET_VALUE")
        result=AUTH.verify_one_shot(spec,secret_reader=self.fake_read([spec]),
            imap_cls=RejectIMAP,smtp_cls=FakeSMTP,
            account_check=lambda _:None)
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"],"imap")
        self.assertEqual(FakeSMTP.opened,[])
        self.assertNotIn("SECRET_VALUE",str(result))
        self.assertTrue(FakeIMAP.opened[0].closed)

    def test_smtp_failure_does_not_grant_delivery_or_leak(self):
        spec=self.spec(2)
        class RejectSMTP(FakeSMTP):
            def noop(self):
                raise RuntimeError("secret must not appear")
        result=AUTH.verify_one_shot(spec,secret_reader=self.fake_read([spec]),
            imap_cls=FakeIMAP,smtp_cls=RejectSMTP,
            account_check=lambda _:None)
        self.assertTrue(result["imap_authenticated"])
        self.assertFalse(result["smtp_authenticated"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"],"smtp")
        self.assertTrue(FakeSMTP.opened[0].closed)
        self.assertNotIn("secret must",str(result))

    def test_recheck_owner_revoked_between_imap_and_smtp(self):
        spec=self.spec(2)
        count=[0]
        def recheck(_):
            count[0]+=1
            if count[0]==2:
                raise AUTH.MailAuthProbeError("Revoked account")
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.verify_one_shot(spec,secret_reader=self.fake_read([spec]),
                imap_cls=FakeIMAP,smtp_cls=FakeSMTP,account_check=recheck)
        self.assertEqual(count[0],2)
        self.assertEqual(FakeSMTP.opened,[])
        self.assertTrue(FakeIMAP.opened[0].closed)

    def test_last_identity_check_happens_after_noop(self):
        spec=self.spec(2)
        count=[0]
        def current(_):
            count[0]+=1
            if count[0]==3:
                raise AUTH.MailAuthProbeError("Account no longer active")
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.verify_one_shot(spec,secret_reader=self.fake_read([spec]),
                imap_cls=FakeIMAP,smtp_cls=FakeSMTP,account_check=current)
        self.assertEqual(count[0],3)
        self.assertTrue(FakeIMAP.opened[0].closed)
        self.assertTrue(FakeSMTP.opened[0].closed)

    def test_current_crm_route_required_before_keychain_access(self):
        owner,account,_=self.accounts[0]
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.checked_registration(self.db,owner,account,self.fx.root)
        self.assertEqual(FakeIMAP.opened,[])
        self.assertEqual(FakeSMTP.opened,[])
        owner,account,_=self.accounts[2]
        spec,check=AUTH.checked_registration(self.db,owner,account,self.fx.root)
        check(spec)
        self.fx.conn.execute(
            "UPDATE crm_users SET status='suspended' WHERE id=?",(owner,))
        self.fx.conn.commit()
        with self.assertRaises(HUB.MailHubRegistryError):
            check(spec)

    def test_unsupported_keychain_descriptor_rejected(self):
        spec=self.spec(1)
        bad=replace(spec,keychain_service="com.external.wrong")
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.keychain_ref(bad)
        bad2=replace(spec,keychain_account="another@example.test")
        with self.assertRaises(AUTH.MailAuthProbeError):
            AUTH.keychain_ref(bad2)


if __name__=="__main__":
    unittest.main()
