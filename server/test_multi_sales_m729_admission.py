"""M729 zero-SMTP admission proofs on fictional signed MIME and temp queues."""
from __future__ import annotations

import datetime as dt
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import multi_sales_mail_hub_admission_m729 as M729
from test_multi_sales_m667_submission_boundary import PhysicalBoundaryTests
from test_multi_sales_m728_smtp_contract import FutureSMTPIdentityTests

BJ=ZoneInfo("Asia/Shanghai")


class RealAccountReadinessTests(unittest.TestCase):
    def setUp(self):
        fx=FutureSMTPIdentityTests(
            "test_pair_contract_does_not_change_queues_or_formal_db")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx

    def read(self,index):
        actor,account=self.fx.accounts[index]
        return M729.inspect_account_readonly(
            self.fx.db,self.fx.root,actor,account,
            physical_map=self.fx.queue_map)

    def test_future_sender_is_blocked_even_with_two_valid_owner_accounts(self):
        for index in (0,1):
            r=self.read(index)
            self.assertTrue(r["ok"])
            self.assertFalse(r["can_send"])
            self.assertFalse(r["approved_for_migration"])
            self.assertFalse(r["ready_to_retire_4192"])
            self.assertFalse(r["mail_secrets_read"])
            self.assertFalse(r["message_bodies_read"])
            self.assertEqual(r["smtp_connections"],0)
            self.assertEqual(r["production_database_writes"],0)
            self.assertIn("independent_smtp_keychain_auth_not_certified",
                          r["migration_blockers"])
            self.assertIn("cross_ledger_atomic_submit_not_live_certified",
                          r["migration_blockers"])

    def test_old_4192_can_operate_but_formal_disabled_stays_blocked(self):
        self.fx.fixture.conn.execute(
            "UPDATE channel_accounts SET enabled=0 WHERE id='mail_alex_lanjing'")
        self.fx.fixture.conn.commit()
        alex=self.read(0)
        iris=self.read(1)
        self.assertIn("formal_mailbox_disabled_new_worker_denied",
                      alex["migration_blockers"])
        self.assertNotIn("formal_mailbox_disabled_new_worker_denied",
                         iris["migration_blockers"])
        self.assertFalse(alex["formal_mailbox_enabled"])
        self.assertEqual(alex["original_physical_port"],4192)

    def test_legacy_physical_pending_is_never_treated_as_drained(self):
        self.fx.fixture.fixture.add_physical(
            self.fx.fixture.queue_paths[0],
            [("EML-FICT-PENDING","pending",None,None)])
        result=self.read(0)
        self.assertEqual(result["legacy_active_jobs"],1)
        self.assertIn("legacy_queue_has_active_jobs",
                      result["migration_blockers"])
        self.assertFalse(result["ready_to_retire_4192"])

    def test_cross_owner_admission_fails_and_no_sqlite_write(self):
        with self.assertRaises(M729.AdmissionError):
            M729.inspect_account_readonly(
                self.fx.db,self.fx.root,
                self.fx.accounts[1][0],self.fx.accounts[0][1],
                physical_map=self.fx.queue_map)
        targets=(self.fx.db,*self.fx.fixture.queue_paths)
        before={p:p.stat().st_mtime_ns for p in targets}
        self.read(0);self.read(1)
        self.assertEqual(before,{p:p.stat().st_mtime_ns for p in targets})


class SyntheticLastInstantTests(unittest.TestCase):
    def setUp(self):
        fx=PhysicalBoundaryTests(
            "test_three_isolated_workers_commit_once_before_fake_smtp")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.spec=fx.spec(0)
        self.email_id=fx.email_id(0)
        self.root=Path(fx.g.db).parent
        self.legacy=self.root/"m729_old_mock_physical.sqlite3"
        with sqlite3.connect(self.legacy) as c:
            c.execute("CREATE TABLE outbox(external_id TEXT,status TEXT)")
        fx.k.submit_v2(0)
        self.signed,self.raw=fx.fake_payload(0)
        row=fx.g.conn.execute(
            "SELECT send_at_beijing FROM email_outbox WHERE id=?",
            (self.email_id,)).fetchone()
        self.due=dt.datetime.fromisoformat(row[0]).replace(tzinfo=BJ)

    def probe(self,*,assertion=None,encoded=None,at=None,
              from_addr=None,envelope=None,legacy=None):
        with patch.dict("os.environ",{"CRM_TEST_MODE":"1"}):
            return M729.inspect_fictional_mime_at_dispatch(
                self.spec,self.fx.g.db,
                self.signed if assertion is None else assertion,
                self.raw if encoded is None else encoded,
                self.spec.sender if from_addr is None else from_addr,
                [f"buyer0@example.test"] if envelope is None else envelope,
                legacy_queue=self.legacy if legacy is None else legacy,
                dispatch_at=self.due+dt.timedelta(minutes=5)
                    if at is None else at)

    def test_full_signed_mime_and_real_due_time_pass_only_as_evidence(self):
        proof=self.probe()
        self.assertTrue(proof["ok"])
        self.assertTrue(proof["evidence_only"])
        self.assertTrue(proof["current_owner_approval_verified"])
        self.assertTrue(proof["local_send_window_at_actual_time_verified"])
        self.assertTrue(proof["frozen_subject_recipients_and_thread_verified"])
        self.assertTrue(proof["attachment_binary_and_mime_verified"])
        self.assertFalse(proof["can_send"])
        self.assertFalse(proof["safe_to_auto_retry"])
        self.assertFalse(proof["two_ledger_atomic_reservation_committed"])
        self.assertEqual(proof["smtp_messages_sent"],0)
        self.assertEqual(proof["queue_writes"],0)
        with sqlite3.connect(self.spec.queue_path) as q:
            self.assertEqual(q.execute(
                "SELECT state FROM m664_offline_handoffs").fetchone()[0],
                "queued")

    def test_before_due_and_stale_late_execution_are_blocked(self):
        for at in (self.due-dt.timedelta(seconds=1),
                   self.due+dt.timedelta(minutes=61)):
            with self.subTest(at=at):
                with self.assertRaises(M729.AdmissionError):
                    self.probe(at=at)

    def test_actual_outside_local_working_hours_denied_even_if_plan_good(self):
        # Adversarial ref + previously valid scheduled time: not a current
        # local-hour proof, nor a due window.
        wrong=self.due.replace(hour=20)
        with self.assertRaises(M729.AdmissionError):
            self.probe(at=wrong)

    def test_different_timezone_representation_maps_same_instant(self):
        utc=self.due.astimezone(dt.timezone.utc)+dt.timedelta(minutes=5)
        self.assertTrue(self.probe(at=utc)["ok"])

    def test_replayed_old_queue_external_id_denied(self):
        with sqlite3.connect(self.legacy) as c:
            c.execute("INSERT INTO outbox VALUES(?,'delivery_unknown')",
                      (self.email_id,))
        with self.assertRaises(M729.AdmissionError):
            self.probe()

    def test_missing_old_queue_does_not_mean_duplicate_free(self):
        with self.assertRaises(M729.AdmissionError):
            self.probe(legacy=self.legacy.parent/"unknown_old.db")

    def test_mime_tamper_or_wrong_envelope_denied(self):
        alt=self.fx.k.msg(0)[0]
        alt.replace_header("Subject","changed subject")
        claim,altered=self.fx.fake_payload(0,message=alt)
        with self.assertRaises(M729.AdmissionError):
            self.probe(assertion=claim,encoded=altered)
        with self.assertRaises(M729.AdmissionError):
            self.probe(envelope=["wrong@example.test"])

    def test_revoked_approval_no_longer_proves_dispatch(self):
        self.fx.g.conn.execute(
            "UPDATE email_outbox SET approval_status='revoked' WHERE id=?",
            (self.email_id,))
        self.fx.g.conn.commit()
        with self.assertRaises(M729.AdmissionError):
            self.probe()

    def test_unknown_delivery_cannot_be_newly_reserved(self):
        # Existing M667 synthetic last boundary atomically records a
        # one-shot unknown outcome, but never sends a real SMTP message.
        completed=self.fx.worker_attempt(0)
        self.assertTrue(completed["ok"],completed)
        with self.assertRaises(M729.AdmissionError):
            self.probe()
        self.assertEqual(self.fx.status(0)["state"],"delivery_unknown")
        self.assertFalse(self.fx.status(0)["retry_allowed"])

    def test_other_mailbox_signature_not_accepted(self):
        self.fx.k.submit_v2(1)
        forged,raw=self.fx.fake_payload(1)
        with self.assertRaises(M729.AdmissionError):
            self.probe(assertion=forged,encoded=raw)

    def test_real_mailbox_never_runs_fictional_mime_admission(self):
        from dataclasses import replace
        genuine=replace(self.spec,sender="alex@lanjingchemical.com")
        with self.assertRaises(M729.AdmissionError):
            with patch.dict("os.environ",{"CRM_TEST_MODE":"1"}):
                M729.inspect_fictional_mime_at_dispatch(
                    genuine,self.fx.g.db,self.signed,self.raw,
                    genuine.sender,["buyer0@example.test"],
                    legacy_queue=self.legacy,dispatch_at=self.due)

    def test_unaware_clock_rejected(self):
        with self.assertRaises(M729.AdmissionError):
            self.probe(at=self.due.replace(tzinfo=None))


if __name__=="__main__":
    unittest.main()
