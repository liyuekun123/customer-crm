"""M6-70: existing Iris 4193 physical send release & real-source audit.

Unit tests use fictional CRM databases, no live Keychain/SMTP/IMAP, and
never change the running Iris or Alex Email MCP service processes.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock,patch

import iris_email_bridge as IRIS
import multi_sales_mail_hub_commission_m670 as M670
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests
from test_multi_sales_m660_process_workers import PerAccountProcessTests


PROJECT=Path(__file__).resolve().parents[1]
LOCKED={"IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"0",
        IRIS.SMTP_RELEASE_ENV:"0"}


class IrisPhysicalReleaseTests(unittest.TestCase):
    def setUp(self):
        fixture=IrisEmailIsolationTests(
            "test_bridge_never_uses_alex_and_needs_exact_current_owner_grant")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.fx.authorize()

    def test_old_scheduled_job_cannot_send_with_either_gate_off(self):
        _,message=self.fx.seed_approved()
        underlying=MagicMock(return_value="fictional smtp")
        final=IRIS._guarded_smtp(underlying)
        for value in (
            {"IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"0",IRIS.SMTP_RELEASE_ENV:"0"},
            {"IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",IRIS.SMTP_RELEASE_ENV:"0"},
            {"IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"0",IRIS.SMTP_RELEASE_ENV:"1"},
        ):
            with patch.dict(os.environ,value):
                self.assertFalse(IRIS._send_release_ready())
                with self.assertRaises(RuntimeError):
                    final(message)
        underlying.assert_not_called()
        with patch.dict(os.environ,{
            "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
            IRIS.SMTP_RELEASE_ENV:"1"}):
            self.assertEqual(final(message),"fictional smtp")
        underlying.assert_called_once()

    def test_health_reports_actual_combined_outbound_gate_not_crm_only(self):
        stub=SimpleNamespace(SVC=SimpleNamespace(
            sched=SimpleNamespace(running=False)))
        with patch.object(IRIS,"SOURCE",stub):
            with patch.dict(os.environ,{
                "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
                IRIS.SMTP_RELEASE_ENV:"0"}):
                response=asyncio.run(IRIS.health(self.fx.fake_request()))
                actual=json.loads(response.body)
                self.assertTrue(IRIS._crm_state())
                self.assertTrue(actual["read_only"])
                self.assertFalse(actual["outbound_enabled"])
                self.assertFalse(actual["m670_smtp_release_enabled"])
                self.assertEqual(actual["mail_gate_version"],
                                 IRIS.MAIL_GATE_VERSION)
                self.assertTrue(actual["m671_enqueue_release_enabled"])
            with patch.dict(os.environ,{
                "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
                IRIS.SMTP_RELEASE_ENV:"1"}):
                response=asyncio.run(IRIS.health(self.fx.fake_request()))
                actual=json.loads(response.body)
                self.assertFalse(actual["read_only"])
                self.assertTrue(actual["outbound_enabled"])
                self.assertTrue(actual["m670_smtp_release_enabled"])

    def test_unsigned_enqueue_is_still_denied_even_when_both_flags_open(self):
        with patch.dict(os.environ,{
            "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
            IRIS.SMTP_RELEASE_ENV:"1"}):
            result=asyncio.run(IRIS.outbound(
                self.fx.fake_request("/email/send",{"approved":True})))
        self.assertEqual(result.status_code,403)

    def test_disabled_private_enqueue_does_not_create_job(self):
        with patch.dict(os.environ,{
            "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
            IRIS.SMTP_RELEASE_ENV:"0"}):
            result=asyncio.run(IRIS.private_enqueue(
                self.fx.fake_request("/_internal/iris/jobs/EML-FICT",
                                     {"email_id":"EML-FICT"})))
        self.assertEqual(result.status_code,423)

    def test_revoked_formal_owner_blocks_even_if_flags_set(self):
        _,message=self.fx.seed_approved()
        final=IRIS._guarded_smtp(MagicMock())
        with patch.dict(os.environ,{
            "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
            IRIS.SMTP_RELEASE_ENV:"1"}):
            self.fx.conn.execute(
                "UPDATE crm_users SET status='suspended' WHERE id=?",
                (self.fx.uid,))
            self.fx.conn.commit()
            self.assertFalse(IRIS._send_release_ready())
            with self.assertRaises(RuntimeError):
                final(message)


class RealSourceCommissionAuditTests(unittest.TestCase):
    def setUp(self):
        fixture=PerAccountProcessTests(
            "test_three_real_os_processes_have_distinct_pid_and_queue")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture

    @staticmethod
    def fake_health(_port):
        return {"ok":True,"mailbox_id":M670.IRIS,"port":4193,
                "outbound_enabled":False,"read_only":True}

    def test_real_launchd_source_contract_explicitly_sets_both_gates(self):
        contract=M670._file_contract(PROJECT)
        self.assertEqual(contract["source_service"],M670.IRIS_SERVICE)
        self.assertTrue(contract["source_release_flags_explicitly_on"])
        self.assertFalse(contract["source_release_flags_explicitly_off"])
        self.assertTrue(contract["source_physical_send_gate_defined"])
        self.assertTrue(contract["source_iris_specific"])
        self.assertFalse(contract["source_multiplexes_independent_workers"])

    def test_three_fake_accounts_audited_without_leaking_private_data(self):
        seen=[]
        for uid,aid,sender in self.fx.accounts:
            report=M670.audit_account(self.fx.db,self.fx.root,PROJECT,
                        uid,aid,health_reader=self.fake_health)
            seen.append(report["account_id"])
            self.assertEqual(report["account_id"],aid)
            self.assertEqual(report["mailbox_id"],sender)
            self.assertFalse(report["can_release_real_send"])
            self.assertEqual(report["keychain_reads"],0)
            self.assertEqual(report["real_mail_actions"],0)
            self.assertEqual(report["crm_business_mutations"],0)
            self.assertIn("running_4193_is_iris_only",
                          report["release_blockers"])
        self.assertEqual(len(set(seen)),3)

    def test_wrong_owner_and_live_wrong_mailbox_fail_closed(self):
        uid,aid,_=self.fx.accounts[1]
        with self.assertRaises(M670.CommissionAuditError):
            M670.audit_account(self.fx.db,self.fx.root,PROJECT,
                 "usr_new",aid,health_reader=self.fake_health)
        report=M670.audit_account(self.fx.db,self.fx.root,PROJECT,
            uid,aid,health_reader=lambda _:{"ok":True,
              "mailbox_id":"alex@lanjingchemical.com","port":4193,
              "outbound_enabled":True,"read_only":False})
        self.assertIn("live_4193_identity_mismatch",report["release_blockers"])
        self.assertIn("live_4193_not_locked",report["release_blockers"])
        self.assertFalse(report["can_release_real_send"])

    def test_readonly_crm_registry_unchanged(self):
        uid,aid,_=self.fx.accounts[1]
        health={"ok":True,"mailbox_id":M670.IRIS,"port":4193,
                "outbound_enabled":False,"read_only":True,
                "mail_gate_version":"m671-iris-dual-release-locked-v1",
                "m671_enqueue_release_enabled":False,
                "m670_smtp_release_enabled":False}
        attested=M670.audit_account(self.fx.db,self.fx.root,PROJECT,
                          uid,aid,health_reader=lambda _:health)
        self.assertTrue(attested["m671_runtime_dual_lock_attested"])
        self.assertFalse(attested["source_not_yet_restarted_or_attested"])
        self.assertFalse(attested["can_release_real_send"])
        before=self.fx.conn.execute("PRAGMA data_version").fetchone()[0]
        uid,aid,_=self.fx.accounts[2]
        self.assertTrue(M670.audit_account(
            self.fx.db,self.fx.root,PROJECT,uid,aid,
            health_reader=self.fake_health)["release_blockers"])
        after=self.fx.conn.execute("PRAGMA data_version").fetchone()[0]
        self.assertEqual(before,after)

    def test_unknown_identity_is_never_enrolled_or_probed(self):
        with self.assertRaises(M670.CommissionAuditError):
            M670.exact_owner_account(self.fx.db,"random@example.test")
        with self.assertRaises(M670.CommissionAuditError):
            M670.audit_account(self.fx.db,self.fx.root,PROJECT,
                *self.fx.accounts[1][:2],health_reader=lambda _:None)


if __name__=="__main__":
    unittest.main()
