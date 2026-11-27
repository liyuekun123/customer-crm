"""M728 independent future SMTP secret refs + fully offline fake auth NOOP.

All data are disposable fictional accounts. No real SMTP, no macOS
Keychain, no outgoing customer email or production queue read/write.
"""
from __future__ import annotations

import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_transport_m661 as FAKE
import multi_sales_mail_hub_smtp_contract_m728 as CONTRACT
from test_multi_sales_m725_real_worker import IsolatedAccountAuditWorkerTests,ACTORS


class FutureSMTPIdentityTests(unittest.TestCase):
    def setUp(self):
        fixture=IsolatedAccountAuditWorkerTests(
            "test_mutating_send_enqueue_cancel_or_retry_commands_all_denied")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.db=fixture.db
        self.root=fixture.root
        self.queue_map={
            sender:(port,fixture.queue_paths[i])
            for i,(_a,_u,sender,port) in enumerate(ACTORS)}
        self.accounts=tuple((uid,account) for account,uid,_sender,_port in ACTORS)

    def spec(self,index):
        aid,uid,_,_=ACTORS[index]
        reg=HUB.inspect_readonly(self.db,uid,aid)
        return RUNTIME.spec_for(reg,self.root)

    def report(self):
        return CONTRACT.inspect_pair_readonly(
            self.db,self.root,self.accounts,physical_map=self.queue_map)

    def test_double_owner_distinct_credentials_queue_and_sender(self):
        report=self.report()
        self.assertTrue(report["ok"])
        self.assertTrue(report["strict_account_isolation"])
        self.assertTrue(report["unique_credential_references"])
        self.assertTrue(report["per_mailbox_private_queue_unique"])
        self.assertEqual(report["mailboxes_checked"],2)
        self.assertFalse(report["can_send"])
        self.assertEqual(report["smtp_connections_opened"],0)
        self.assertEqual(report["queue_writes"],0)
        alex,iris=(report["accounts"][ACTORS[i][0]] for i in range(2))
        self.assertEqual(alex["original_physical_port"],4192)
        self.assertEqual(iris["original_physical_port"],4193)
        self.assertNotEqual(alex["credential_reference_fingerprint"],
                            iris["credential_reference_fingerprint"])
        for x in (alex,iris):
            self.assertEqual(x["isolated_queue_state"],"absent")
            self.assertFalse(x["credential_loaded"])
            self.assertFalse(x["smtp_authenticated"])
            self.assertFalse(x["can_send"])

    def test_mock_smtp_authentication_is_distinct_and_no_data_command(self):
        s0,s1=self.spec(0),self.spec(1)
        reply=CONTRACT.simulate_fake_smtp_auth_only(
            (s0,s1),test_mode=True)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["authenticated_accounts"],2)
        self.assertTrue(reply["smtp_auth_mocked"])
        self.assertFalse(reply["smtp_data_attempted"])
        self.assertEqual(reply["smtp_messages_sent"],0)
        self.assertFalse(reply["can_send"])
        creds=FAKE.FakeCredentialProvider({
            s.slot:FAKE.synthetic_record(s) for s in (s0,s1)})
        conn=FAKE.FakeConnectionFactory({
            s.slot:FAKE.synthetic_record(s) for s in (s0,s1)})
        wrong=creds.get(s1)
        with self.assertRaises(FAKE.TransportIsolationError):
            conn.smtp(s0,wrong)

    def test_fake_auth_requires_two_distinct_fictional_accounts(self):
        s0=self.spec(0)
        with self.assertRaises(CONTRACT.SMTPContractError):
            CONTRACT.simulate_fake_smtp_auth_only((s0,s0),test_mode=True)
        with self.assertRaises(CONTRACT.SMTPContractError):
            CONTRACT.simulate_fake_smtp_auth_only((s0,),test_mode=True)
        with self.assertRaises(CONTRACT.SMTPContractError):
            CONTRACT.simulate_fake_smtp_auth_only((s0,s0),test_mode=False)

    def test_cross_account_owner_denied(self):
        uid,aid=self.accounts[0]
        self.assertRaises(CONTRACT.SMTPContractError,
                          CONTRACT.inspect_one_readonly,
                          self.db,self.root,self.accounts[1][0],aid,
                          physical_map=self.queue_map)

    def test_duplicate_owner_account_tuple_denied(self):
        duplicated=(self.accounts[0],self.accounts[0])
        with self.assertRaises(CONTRACT.SMTPContractError):
            CONTRACT.inspect_pair_readonly(
                self.db,self.root,duplicated,physical_map=self.queue_map)

    def test_revoked_employee_wont_receive_future_credential_ref(self):
        self.fixture.conn.execute(
            "UPDATE crm_users SET status='suspended' WHERE id='usr_iris'")
        self.fixture.conn.commit()
        with self.assertRaises(CONTRACT.SMTPContractError):
            self.report()

    def test_wrong_physical_mail_sender_port_never_drafts_future_auth(self):
        self.fixture.conn.execute(
            """UPDATE mailbox_transport_profiles
               SET transport_key='http://127.0.0.1:4192'
               WHERE mailbox_account_id='mail_iris'""")
        self.fixture.conn.commit()
        with self.assertRaises(CONTRACT.SMTPContractError):
            self.report()

    def test_unverified_mailbox_cannot_get_future_worker_contract(self):
        self.fixture.conn.execute(
            "UPDATE channel_accounts SET verification_status='pending' WHERE id='mail_iris'")
        self.fixture.conn.commit()
        with self.assertRaises(CONTRACT.SMTPContractError):
            self.report()

    def test_formal_mailbox_disabled_is_explicit_blocker_never_enabled(self):
        self.fixture.conn.execute(
            "UPDATE channel_accounts SET enabled=0 WHERE id='mail_alex_lanjing'")
        self.fixture.conn.commit()
        proof=self.report()
        alex=proof["accounts"]["mail_alex_lanjing"]
        iris=proof["accounts"]["mail_iris"]
        self.assertFalse(alex["formal_mailbox_enabled"])
        self.assertIn("formal_mailbox_disabled",
                      alex["real_sender_release_blockers"])
        self.assertTrue(iris["formal_mailbox_enabled"])
        self.assertFalse(alex["can_send"])
        self.assertEqual(self.fixture.conn.execute(
            "SELECT enabled FROM channel_accounts WHERE id='mail_alex_lanjing'"
        ).fetchone()[0],0)

    def test_conflicting_future_queue_symlink_rejected(self):
        spec=self.spec(0)
        spec.queue_path.parent.mkdir(parents=True,exist_ok=True)
        spec.queue_path.symlink_to(self.fixture.queue_paths[0])
        with self.assertRaises(CONTRACT.SMTPContractError):
            self.report()

    def test_pair_contract_does_not_change_queues_or_formal_db(self):
        tracked=(self.db,*self.fixture.queue_paths)
        mtime={f:f.stat().st_mtime_ns for f in tracked}
        before=self.fixture.conn.total_changes
        a=self.report()
        b=self.report()
        self.assertEqual(a,b)
        self.assertEqual(mtime,{f:f.stat().st_mtime_ns for f in tracked})
        self.assertEqual(before,self.fixture.conn.total_changes)


if __name__=="__main__":
    unittest.main()
