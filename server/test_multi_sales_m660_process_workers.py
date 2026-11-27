"""M6-60 real OS process isolation, durable OFFLINE queues, three fake workers.

No production customer records, outbound transport, DNS, SMTP, IMAP, Keychain
reads or running service changes. Only synthetic example.test senders.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_supervisor_m660 as SUP
from test_multi_sales_m658_unified_mail_hub import Unified4193MailboxTests


class PerAccountProcessTests(unittest.TestCase):
    def setUp(self):
        fixture=Unified4193MailboxTests(
            "test_all_three_accounts_resolve_on_4193_without_touching_alex")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        self.conn=fixture.conn
        self.db=fixture.path
        self.root=Path(fixture.temp.name)/"runtime"
        self.accounts=[
            ("usr_alex","mail_alex_lanjing","alex@example.test"),
            ("usr_iris","mail_iris","iris@example.test"),
            ("usr_new","mail_new","new.employee@example.test")]
        for uid,aid,sender in self.accounts:
            self.conn.execute("""UPDATE channel_accounts
                SET address_normalized=? WHERE id=?""",(sender,aid))
            if uid=="usr_iris":
                self.conn.execute("""UPDATE crm_users SET username=?
                    WHERE id=?""",(sender,uid))
        self.conn.commit()
        self.env=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.env.start()
        self.addCleanup(self.env.stop)
        for uid,aid,_ in self.accounts:
            data=HUB.inspect_readonly(self.db,uid,aid)
            spec=RUNTIME.spec_for(data,self.root)
            self.assertEqual(RUNTIME.provision_for_synthetic_test(
                spec,test_mode=True),"provisioned_inactive")
        self.supervisor=SUP.SyntheticMailboxSupervisor(self.db,self.root)
        self.addCleanup(self.supervisor.close_all)

    def _start_all(self):
        return [self.supervisor.start(uid,aid) for uid,aid,_ in self.accounts]

    def _req(self,number,**payload):
        uid,aid,_=self.accounts[number]
        return self.supervisor.request(uid,aid,payload)

    def test_three_real_os_processes_have_distinct_pid_and_queue(self):
        started=self._start_all()
        self.assertEqual(len({p["pid"] for p in started}),3)
        self.assertEqual(len({p["slot"] for p in started}),3)
        for index,(_,_,sender) in enumerate(self.accounts):
            self.assertFalse(started[index]["send_enabled"])
            ping=self._req(index,action="ping")
            self.assertTrue(ping["ok"])
            self.assertEqual(ping["pid"],started[index]["pid"])
            self.assertEqual(ping["sender"],sender)
            self.assertFalse(ping["send_enabled"])
            self.assertFalse(ping["imap_enabled"])
        paths=list((self.root/"mail_hub_4193").glob(
            "*/isolated_outbox.sqlite3"))
        self.assertEqual(len(paths),3)
        self.assertEqual(len({str(p.resolve()) for p in paths}),3)

    def test_per_account_durable_queue_survives_worker_restart(self):
        self._start_all()
        before=self._req(2,action="enqueue_preview",
                         external_id="EML-FICT-02",
                         send_at="2026-11-06T09:00:00")
        self.assertEqual(before,{"ok":True,"state":"queued",
                                 "replay":False,"smtp_called":False})
        self.assertEqual(self._req(0,action="list_preview")["counts"],{})
        self.assertEqual(self._req(1,action="list_preview")["counts"],{})
        old_pid=self._req(2,action="ping")["pid"]
        uid,aid,_=self.accounts[2]
        self.supervisor.stop(uid,aid)
        after=self.supervisor.start(uid,aid)
        self.assertNotEqual(old_pid,after["pid"])
        self.assertEqual(self._req(2,action="list_preview")["counts"],
                         {"queued":1})
        replay=self._req(2,action="enqueue_preview",
                         external_id="EML-FICT-02",
                         send_at="2026-11-06T09:00:00")
        self.assertTrue(replay["replay"])
        self.assertEqual(self._req(2,action="list_preview")["counts"],
                         {"queued":1})

    def test_duplicate_idempotency_conflict_never_replaces_scheduled_time(self):
        self._start_all()
        self._req(1,action="enqueue_preview",external_id="EML-FICT-IC",
                  send_at="2026-11-06T09:00:00")
        modified=self._req(1,action="enqueue_preview",
                           external_id="EML-FICT-IC",
                           send_at="2026-11-07T09:00:00")
        self.assertFalse(modified["ok"])
        self.assertEqual(modified["status"],"forbidden_or_conflict")
        self.assertEqual(self._req(1,action="list_preview")["counts"],
                         {"queued":1})

    def test_due_claim_once_and_cancel_before_due_no_smtp(self):
        self._start_all()
        for i,when in [(1,"2026-11-05T08:00:00"),
                       (2,"2026-11-09T09:00:00")]:
            self._req(0,action="enqueue_preview",
                      external_id=f"EML-FICT-{i}",send_at=when)
        cancelled=self._req(0,action="cancel_preview",
                            external_id="EML-FICT-2")
        self.assertTrue(cancelled["cancelled"])
        first=self._req(0,action="observe_due",now="2026-11-06T10:00:00")
        self.assertEqual(first["observed"],1)
        self.assertEqual(first["sent"],0)
        self.assertFalse(first["smtp_called"])
        self.assertEqual(self._req(0,action="observe_due",
                                   now="2026-11-06T10:00:00")["observed"],0)
        self.assertEqual(self._req(0,action="list_preview")["counts"],
                         {"cancelled":1,"observed_no_smtp":1})

    def test_suspended_staff_cannot_call_existing_child_after_revocation(self):
        self._start_all()
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id='usr_new'")
        self.conn.commit()
        with self.assertRaises(HUB.MailHubRegistryError):
            self._req(2,action="enqueue_preview",
                      external_id="EML-FICT-X",send_at="2026-11-06T09:00:00")
        # If a caller bypasses the parent's account-bound lookup, the
        # subprocess independently rechecks current CRM ownership.
        child=self.supervisor.workers[
            HUB._slot("mail_new","new.employee@example.test")]
        blocked=child.call({"action":"enqueue_preview",
                            "external_id":"EML-FICT-X",
                            "send_at":"2026-11-06T09:00:00"})
        self.assertFalse(blocked["ok"])
        self.assertEqual(self._req(0,action="list_preview")["counts"],{})
        self.supervisor.stop("usr_new","mail_new")
        self.assertIsNotNone(child.process.poll())

    def test_wrong_employee_cannot_read_or_cancel_other_queue(self):
        self._start_all()
        self._req(1,action="enqueue_preview",external_id="EML-FICT-SECURE",
                  send_at="2026-11-06T09:00:00")
        with self.assertRaises(HUB.MailHubRegistryError):
            self.supervisor.request("usr_alex","mail_iris",
                                    {"action":"list_preview"})
        cancel_wrong=self._req(0,action="cancel_preview",
                               external_id="EML-FICT-SECURE")
        self.assertFalse(cancel_wrong["cancelled"])
        self.assertEqual(self._req(1,action="list_preview")["counts"],
                         {"queued":1})

    def test_worker_crash_no_automatic_resend_and_explicit_restart(self):
        self._start_all()
        self._req(2,action="enqueue_preview",external_id="EML-FICT-CRASH",
                  send_at="2026-11-06T09:00:00")
        slot=HUB._slot("mail_new","new.employee@example.test")
        self.supervisor.workers[slot].process.kill()
        self.supervisor.workers[slot].process.wait(timeout=4)
        with self.assertRaises(SUP.SupervisorError):
            self._req(2,action="observe_due",now="2026-11-06T10:00:00")
        restarted=self.supervisor.start("usr_new","mail_new")
        self.assertTrue(restarted["ok"])
        # Child may only inspect or simulate, never SMTP replay.
        self.assertEqual(self._req(2,action="list_preview")["counts"],
                         {"queued":1})

    def test_parallel_tenants_do_not_share_queue_or_os_process(self):
        self._start_all()
        def work(index):
            label=f"EML-FICT-PAR-{index}"
            self._req(index,action="enqueue_preview",external_id=label,
                      send_at="2026-11-06T09:00:00")
            return self._req(index,action="list_preview")
        with ThreadPoolExecutor(max_workers=3) as pool:
            results=list(pool.map(work,range(3)))
        self.assertEqual([x["counts"] for x in results],[{"queued":1}]*3)

    def test_real_mailbox_rejected_no_process_started(self):
        # A real Alex/Iris mailbox identity cannot enter synthetic workers.
        self.conn.execute("""UPDATE channel_accounts SET
            address_normalized='alex@lanjingchemical.com'
            WHERE id='mail_alex_lanjing'""")
        self.conn.commit()
        with self.assertRaises(SUP.SupervisorError):
            self.supervisor.start("usr_alex","mail_alex_lanjing")
        self.assertEqual(self.supervisor.workers,{})

    def test_without_test_mode_spawning_denied(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(SUP.SupervisorError):
                self.supervisor.start("usr_new","mail_new")

    def test_unknown_live_send_and_imap_commands_fail_closed(self):
        self._start_all()
        for action in ("send","smtp_send","imap_sync","approve","retry_send"):
            with self.assertRaises(SUP.SupervisorError):
                self._req(1,action=action,approved=True)
        child=self.supervisor.workers[
            HUB._slot("mail_iris","iris@example.test")]
        result=child.call({"action":"smtp_send","approved":True})
        self.assertFalse(result["ok"])
        self.assertEqual(self._req(1,action="list_preview")["counts"],{})


if __name__=="__main__":
    unittest.main()
