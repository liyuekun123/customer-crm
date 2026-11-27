"""M729 final fictional dispatch-clock + MIME + once-only evidence tests.

No physical mail client, Keychain, production DB or real company; all
employees, accounts and buyers use temporary example.test fixtures.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import unittest
from unittest.mock import patch

import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_mail_hub_dispatch_gate_m729 as GATE
from test_multi_sales_m667_submission_boundary import PhysicalBoundaryTests


class FinalDispatchSnapshotTests(unittest.TestCase):
    def setUp(self):
        mock=PhysicalBoundaryTests(
            "test_three_isolated_workers_commit_once_before_fake_smtp")
        mock.setUp()
        self.addCleanup(mock.doCleanups)
        self.fx=mock
        self.k=mock.k
        self.g=mock.g
        self.bj=GATE.BJ
        self.scheduled=dt.datetime.strptime(
            self.g.when,"%Y-%m-%d %H:%M:%S").replace(tzinfo=self.bj)

    def prepare(self,index=0):
        self.k.submit_v2(index)
        return self.fx.fake_payload(index)

    def check(self,index=0,*,assertion=None,encoded=None,now=None,
              from_addr=None,to_addr=None):
        if assertion is None or encoded is None:
            assertion,encoded=self.fx.fake_payload(index)
        return GATE.inspect_fictional_presend(
            self.g.db,self.fx.spec(index),assertion,encoded,
            from_addr or self.fx.spec(index).sender,
            to_addr if to_addr is not None else
                [f"buyer{index}@example.test"],
            now_beijing=now if now is not None else self.scheduled)

    def test_at_exact_scheduled_minute_proof_passes_but_no_smtp(self):
        self.prepare(0)
        result=self.check()
        self.assertTrue(result["ok"])
        self.assertTrue(result["recipient_schedule_is_due"])
        self.assertEqual(result["seconds_after_due"],0)
        self.assertTrue(result["frozen_human_approval_revalidated"])
        self.assertTrue(result["recipient_and_mime_exact"])
        self.assertTrue(result["customer_do_not_contact_and_thread_checked"])
        self.assertTrue(result["attachment_binary_receipts_verified"])
        self.assertTrue(result["current_local_business_hours_proven"])
        self.assertTrue(result["duplicate_attempt_absent_at_snapshot"])
        self.assertEqual(result["durable_queue_state"],"queued")
        self.assertFalse(result["cross_db_atomic_reservation_completed"])
        self.assertFalse(result["can_send"])
        self.assertFalse(result["safe_to_auto_retry"])
        self.assertEqual(result["smtp_messages_sent"],0)
        self.assertNotIn("buyer0@example.test",str(result))

    def test_three_employee_accounts_independent_valid_snapshots(self):
        accounts=set()
        for i in range(3):
            self.prepare(i)
            result=self.check(i)
            accounts.add(result["account_id"])
            self.assertTrue(result["ok"])
            self.assertFalse(result["can_send"])
        self.assertEqual(len(accounts),3)

    def test_future_early_and_stale_due_instants_are_blocked(self):
        self.prepare(0)
        for delta in (-3600,-1,2701,86400):
            with self.subTest(seconds=delta),self.assertRaises(GATE.DispatchGateError):
                self.check(now=self.scheduled+dt.timedelta(seconds=delta))
        # Due within the bounded window is allowed for *proof*, not send.
        self.assertTrue(
            self.check(now=self.scheduled+dt.timedelta(seconds=60))["ok"])

    def test_naive_or_malformed_clock_is_rejected(self):
        self.prepare(0)
        with self.assertRaises(GATE.DispatchGateError):
            self.check(now=self.scheduled.replace(tzinfo=None))
        with self.assertRaises(GATE.DispatchGateError):
            self.check(now="2026-11-04")

    def test_dispatch_policy_preserves_local_actual_working_hours(self):
        self.prepare(0)
        # Original 10:00 local plan still valid; advancing just 20 minutes
        # past a test-only 10:10 closing hour must reject dispatch.
        with patch.object(GATE.HOURS.SV,
                          "EMAIL_LATEST_LOCAL_HHMM",(10,10)):
            self.assertTrue(self.check()["ok"])
            with self.assertRaises(GATE.DispatchGateError):
                self.check(now=self.scheduled+dt.timedelta(minutes=20))

    def test_revoked_approval_blocked_even_after_old_mime_is_signed(self):
        assertion,encoded=self.prepare(1)
        self.g.conn.execute(
            "UPDATE email_outbox SET approval_status='revoked' WHERE id=?",
            (self.fx.email_id(1),))
        self.g.conn.commit()
        with self.assertRaises(GATE.DispatchGateError):
            self.check(1,assertion=assertion,encoded=encoded)

    def test_customer_do_not_contact_blocks_last_mile(self):
        self.prepare(0)
        self.g.conn.execute(
            "UPDATE customers SET excluded=1 WHERE id=?",
            ("CUS-FICT-M661-0",))
        self.g.conn.commit()
        with self.assertRaises(GATE.DispatchGateError):
            self.check()

    def test_cross_account_mime_signature_and_envelope_are_denied(self):
        self.prepare(0)
        alien,encoded=self.prepare(1)
        with self.assertRaises(GATE.DispatchGateError):
            self.check(0,assertion=alien,encoded=encoded)
        with self.assertRaises(GATE.DispatchGateError):
            self.check(0,to_addr=["stranger@example.test"])
        with self.assertRaises(GATE.DispatchGateError):
            self.check(0,from_addr="stranger@example.test")

    def test_body_and_cc_after_frozen_approval_are_denied(self):
        self.prepare(0)
        msg,_=self.k.msg(0)
        msg.get_body(preferencelist=("plain",)).set_content(
            "unapproved substitute product")
        forged,encoded=self.fx.fake_payload(0,message=msg)
        with self.assertRaises(GATE.DispatchGateError):
            self.check(0,assertion=forged,encoded=encoded)
        msg,_=self.k.msg(0)
        msg["Cc"]="other@example.test"
        forged,encoded=self.fx.fake_payload(0,message=msg)
        with self.assertRaises(GATE.DispatchGateError):
            self.check(0,assertion=forged,encoded=encoded)

    def test_cancelled_or_unknown_crm_handoff_denied(self):
        self.prepare(0)
        for state in ("cancel_requested","delivery_unknown","cancelled"):
            with self.subTest(state=state):
                self.g.conn.execute(
                    """UPDATE personal_email_handoff_intents
                       SET state=? WHERE email_id=?""",
                    (state,self.fx.email_id(0)))
                self.g.conn.commit()
                with self.assertRaises(GATE.DispatchGateError):
                    self.check()

    def test_original_one_shot_reservation_prevents_snapshot_replay(self):
        self.prepare(1)
        self.assertTrue(self.check(1)["ok"])
        attempted=self.fx.worker_attempt(1)
        self.assertTrue(attempted["ok"])
        self.assertEqual(attempted["state"],"delivery_unknown")
        self.assertFalse(attempted["can_send"])
        with self.assertRaises(GATE.DispatchGateError):
            self.check(1)

    def test_due_time_reserves_exactly_one_synthetic_unknown_without_smtp(self):
        claim,encoded=self.prepare(0)
        spec=self.fx.spec(0)
        reply=GATE.reserve_fictional_one_shot(
            self.g.db,spec,claim,encoded,spec.sender,
            ["buyer0@example.test"],now_beijing=self.scheduled)
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["state"],"delivery_unknown")
        self.assertTrue(reply["durable_synthetic_cas"])
        self.assertFalse(reply["retry_allowed"])
        self.assertFalse(reply["can_send"])
        self.assertEqual(reply["smtp_messages_sent"],0)
        with sqlite3.connect(spec.queue_path) as q:
            self.assertEqual(q.execute(
                "SELECT COUNT(*) FROM m667_submission_attempts"
            ).fetchone()[0],1)
        with self.assertRaises(GATE.DispatchGateError):
            GATE.reserve_fictional_one_shot(
                self.g.db,spec,claim,encoded,spec.sender,
                ["buyer0@example.test"],now_beijing=self.scheduled)

    def test_due_time_cancel_before_reservation_does_not_record_attempt(self):
        claim,encoded=self.prepare(0)
        spec=self.fx.spec(0)
        self.g.conn.execute(
            """UPDATE personal_email_handoff_intents
               SET state='cancel_requested' WHERE email_id=?""",
            (self.fx.email_id(0),))
        self.g.conn.commit()
        with self.assertRaises(GATE.DispatchGateError):
            GATE.reserve_fictional_one_shot(
                self.g.db,spec,claim,encoded,spec.sender,
                ["buyer0@example.test"],now_beijing=self.scheduled)
        with sqlite3.connect(spec.queue_path) as q:
            self.assertEqual(q.execute(
                "SELECT COUNT(*) FROM m667_submission_attempts"
            ).fetchone()[0],0)

    def test_crash_after_due_time_reservation_does_not_retry(self):
        claim,encoded=self.prepare(0)
        spec=self.fx.spec(0)
        def crash():
            raise SystemExit("fictional crash after durable unknown commit")
        with self.assertRaises(SystemExit):
            GATE.reserve_fictional_one_shot(
                self.g.db,spec,claim,encoded,spec.sender,
                ["buyer0@example.test"],now_beijing=self.scheduled,
                after_commit=crash)
        report=BOUNDARY.status_readonly(spec,self.fx.email_id(0))
        self.assertEqual(report["state"],"delivery_unknown")
        self.assertFalse(report["retry_allowed"])
        with self.assertRaises(GATE.DispatchGateError):
            GATE.reserve_fictional_one_shot(
                self.g.db,spec,claim,encoded,spec.sender,
                ["buyer0@example.test"],now_beijing=self.scheduled)

    def test_foreign_attempt_with_same_email_id_quarantines_snapshot(self):
        self.prepare(2)
        spec=self.fx.spec(2)
        self.assertTrue(self.check(2)["ok"])
        with sqlite3.connect(spec.queue_path) as q:
            q.execute(BOUNDARY.SCHEMA)
            q.execute(
                """INSERT INTO m667_submission_attempts
                   VALUES(?,?,?,?,?,?,?,?,'delivery_unknown')""",
                ("foreign_fake_slot",self.fx.email_id(2),
                 "mail_other","usr_other","a"*64,self.g.when,"b"*64,2))
        with self.assertRaises(GATE.DispatchGateError):
            self.check(2)

    def test_duplicated_queued_job_under_another_slot_denied(self):
        self.prepare(2)
        spec=self.fx.spec(2)
        with sqlite3.connect(spec.queue_path) as q:
            q.execute(
                """INSERT INTO m664_offline_handoffs
                   VALUES(?,?,?,?,?,?,?,'queued',1)""",
                ("another_slot",self.fx.email_id(2),
                 "mail_other","usr_other","other@example.test",
                 "c"*64,self.g.when))
        with self.assertRaises(GATE.DispatchGateError):
            self.check(2)

    def test_snapshot_does_not_change_formal_or_private_queue(self):
        self.prepare(0)
        spec=self.fx.spec(0)
        files=(self.g.db,spec.queue_path)
        before={path:path.stat().st_mtime_ns for path in files}
        formal_before=self.g.conn.total_changes
        first=self.check()
        second=self.check()
        self.assertEqual(first,second)
        self.assertEqual(
            before,{path:path.stat().st_mtime_ns for path in files})
        self.assertEqual(formal_before,self.g.conn.total_changes)

    def test_real_sender_always_rejected_even_with_fictional_signed_mime(self):
        self.prepare(0)
        from dataclasses import replace
        spec=replace(self.fx.spec(0),sender="alex@lanjingchemical.com")
        claim,encoded=self.fx.fake_payload(0)
        with self.assertRaises(GATE.DispatchGateError):
            GATE.inspect_fictional_presend(
                self.g.db,spec,claim,encoded,
                "alex@lanjingchemical.com",["buyer0@example.test"],
                now_beijing=self.scheduled)
        with self.assertRaises(GATE.DispatchGateError):
            GATE.reject_live_smtp()


if __name__=="__main__":
    unittest.main()
