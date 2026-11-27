"""M727 CLI safety and true-subprocess rehearsal against fictional accounts.

No actual CRM or 4192/4193 mailboxes are read by these tests. The exact
production rehearsal code is bound to temporary fake mailboxes in this suite.
"""
from __future__ import annotations

import json
import sys
import unittest
from unittest.mock import patch

import scripts.m727_rehearse_live_readonly_supervisor as REHEARSAL
import multi_sales_mail_hub_supervisor_m726 as SUP
from test_multi_sales_m726_supervisor import Supervisor4193Tests,ACTORS


class M727RehearsalTests(unittest.TestCase):
    def setUp(self):
        source=Supervisor4193Tests(
            "test_no_worker_is_spawned_when_feature_disabled")
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.source=source

    def test_real_rehearsal_logic_uses_two_fictional_processes_only(self):
        fixture=self.source.pool
        original=SUP.AuditSupervisor
        # The production CLI is instantiated normally but its dedicated
        # pool instance is rebound to the synthetic class in this test.
        with patch.object(REHEARSAL.SUP,"AuditSupervisor",
                          return_value=fixture),patch.object(
                          REHEARSAL,"ACCOUNTS",
                          tuple(aid for aid,_,_,_ in ACTORS)):
            owners={aid:uid for aid,uid,_,_ in ACTORS}
            report=REHEARSAL._live_rehearsal(owners)
        self.assertTrue(report["ok"])
        self.assertEqual(report["distinct_os_processes"],2)
        self.assertTrue(report["one_worker_crashed_intentionally"])
        self.assertTrue(report["crashed_worker_quarantined_without_restart"])
        self.assertTrue(report["other_mailbox_remained_healthy"])
        self.assertTrue(report["children_reaped"])
        self.assertFalse(report["physical_mail_services_restarted"])
        self.assertEqual(report["smtp_calls"],0)
        self.assertEqual(report["imap_calls"],0)
        self.assertEqual(fixture.workers,{})

    def test_check_mode_never_starts_a_child(self):
        fake_owners={"fake_mail":"usr_fictional"}
        fake_queues={"fake@example.test":{"physical_port":4192}}
        with patch.object(REHEARSAL,"_formal_preflight",
                          return_value=fake_owners),patch.object(
                          REHEARSAL,"_physical_preflight",
                          return_value=fake_queues),patch.object(
                          REHEARSAL,"_live_rehearsal",
                          side_effect=AssertionError("unexpected worker")),patch.object(
                          sys,"argv",["m727_rehearse_live_readonly_supervisor.py"]):
            result=REHEARSAL.main()
        self.assertEqual(result["mode"],"preflight_only")
        self.assertFalse(result["supervisor_child_spawned"])
        self.assertEqual(result["smtp_calls"],0)

    def test_rehearsal_refuses_missing_explicit_confirmation(self):
        with patch.object(sys,"argv",[
            "m727_rehearse_live_readonly_supervisor.py","--rehearse"]):
            with self.assertRaisesRegex(RuntimeError,"authorization"):
                REHEARSAL.main()

    def test_one_shot_approval_is_not_persistent_gateway_flag(self):
        fake_owners={"fake_mail":"usr_fictional"}
        fake_queues={"fake@example.test":{"physical_port":4192}}
        safe_report={"ok":True,"rehearsed_real_accounts":2,
                     "smtp_calls":0,"imap_calls":0}
        with patch.object(REHEARSAL,"_formal_preflight",
                          return_value=fake_owners),patch.object(
                          REHEARSAL,"_physical_preflight",
                          return_value=fake_queues),patch.object(
                          REHEARSAL,"_live_rehearsal",
                          return_value=safe_report) as simulated,patch.object(
                          sys,"argv",[
                            "m727_rehearse_live_readonly_supervisor.py",
                            "--rehearse","--confirmation",REHEARSAL.CONFIRM]):
            result=REHEARSAL.main()
        simulated.assert_called_once_with(fake_owners)
        self.assertEqual(result["post_queue_state"],fake_queues)
        self.assertTrue(result["post_formal_owner_preserved"])
        self.assertEqual(result["smtp_calls"],0)
        self.assertEqual(result["imap_calls"],0)

    def test_cli_does_not_accept_confirmation_on_check_only(self):
        with patch.object(sys,"argv",[
            "m727_rehearse_live_readonly_supervisor.py",
            "--confirmation",REHEARSAL.CONFIRM]):
            with self.assertRaises(RuntimeError):
                REHEARSAL.main()


if __name__=="__main__":
    unittest.main()
