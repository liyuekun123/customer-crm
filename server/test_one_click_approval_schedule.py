"""One owner click, two durable databases, fake signed 4193 (no SMTP)."""
from __future__ import annotations
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch

from fastapi import HTTPException
import multi_sales_one_click_schedule as ONE
import multi_sales_original_draft_m632 as DRAFT
from test_multi_sales_m652_signed_enqueue import (
    RealRouteSeparateFictionalLedgers,RECEIPT_KEY,ENQUEUE_KEY)
from test_multi_sales_original_edits_m632 import (
    OriginalScopedEditTests,IRIS)


class OneClickScheduleTests(unittest.TestCase):
    def setUp(self):
        self.fixture=RealRouteSeparateFictionalLedgers(
            "test_success_one_remote_job_and_repeat_never_posts_again")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fx=self.fixture
        self.db=self.fx.db
        self.uid=self.fx.uid
        self.eid=self.fx.id
        self.hash=self.fx.hash

    def call(self,digest=None,uid=None):
        return ONE.submit(
            self.db,uid or self.uid,self.eid,
            DRAFT.ApprovalIn(expected_content_hash=digest or self.hash,
                             approved_by=uid or self.uid),
            transport=self.fx.transport,receipt_key=RECEIPT_KEY,
            enqueue_key=ENQUEUE_KEY)

    def row(self):
        return self.fx.base.row()

    def test_one_click_approved_and_scheduled_exactly_one_remote_queue(self):
        result=self.call()
        self.assertTrue(result["approved"])
        self.assertTrue(result["scheduled"])
        self.assertEqual(result["queue_state"],"accepted")
        self.assertEqual(self.row()["status"],"scheduled")
        self.assertEqual(self.fx.post_calls,1)
        self.assertEqual(self.fx.queue.conn.execute(
            "SELECT COUNT(*) FROM outgoing").fetchone()[0],1)
        again=self.call()
        self.assertTrue(again["already_queued"])
        self.assertEqual(self.fx.post_calls,1)

    def test_wrong_employee_or_hash_refused_without_approval(self):
        for uid,digest in (("usr_alex",self.hash),
                           (self.uid,"e"*64)):
            with self.assertRaises(HTTPException):
                self.call(uid=uid,digest=digest)
        self.assertEqual(self.row()["status"],"awaiting_approval")
        self.assertEqual(self.fx.post_calls,0)

    def test_missing_or_past_send_time_rejected_before_approval(self):
        for when in ("", "2020-01-01 10:00:00"):
            self.fx.base.conn.execute(
                "UPDATE email_outbox SET send_at_beijing=? WHERE id=?",
                (when,self.eid))
            altered=self.row()
            import email_outbox_service as EOS
            digest=EOS.compute_content_hash(altered)
            self.fx.base.conn.execute(
                "UPDATE email_outbox SET content_hash=? WHERE id=?",
                (digest,self.eid))
            self.fx.base.conn.commit()
            with self.assertRaises(HTTPException):
                self.call(digest=digest)
            self.assertEqual(self.row()["status"],"awaiting_approval")
        self.assertEqual(self.fx.post_calls,0)

    def test_4193_remote_commit_timeout_reconciles_without_duplicate_post(self):
        self.fx.queue.fail_after_write=True
        result=self.call()
        self.assertTrue(result["scheduled"])
        self.assertEqual(self.fx.post_calls,1)
        self.assertEqual(self.row()["status"],"scheduled")
        self.assertTrue(self.call()["already_queued"])
        self.assertEqual(self.fx.post_calls,1)

    def test_ambiguous_remote_attempt_never_auto_reposts(self):
        self.fx.queue.fail_before_write=True
        result=self.call()
        self.assertTrue(result["approved"])
        self.assertFalse(result["scheduled"])
        self.assertEqual(result["queue_state"],"needs_reconcile")
        self.assertEqual(self.row()["status"],"approved")
        self.assertEqual(self.fx.post_calls,1)
        self.fx.queue.fail_before_write=False
        second=self.call()
        self.assertFalse(second["scheduled"])
        self.assertEqual(self.fx.post_calls,1)

    def test_signed_get_unavailable_before_any_post_does_not_claim_scheduled(self):
        import httpx
        broken=httpx.MockTransport(lambda request: (_ for _ in ()).throw(
            httpx.ConnectTimeout("fictional 4193 transport outage")))
        result=ONE.submit(
            self.db,self.uid,self.eid,
            DRAFT.ApprovalIn(expected_content_hash=self.hash,approved_by=self.uid),
            transport=broken,receipt_key=RECEIPT_KEY,enqueue_key=ENQUEUE_KEY)
        self.assertTrue(result["approved"])
        self.assertFalse(result["scheduled"])
        self.assertEqual(result["queue_state"],"prepared")
        self.assertEqual(self.row()["status"],"approved")
        self.assertEqual(self.fx.post_calls,0)
        # A later explicit interaction can safely retry this PRE-POST state.
        fixed=self.call()
        self.assertTrue(fixed["scheduled"])
        self.assertEqual(self.fx.post_calls,1)

    def test_existing_approved_mailbox_safe_to_schedule_on_one_click(self):
        self.fx.base.approve()
        self.assertEqual(self.row()["status"],"approved")
        result=self.call()
        self.assertTrue(result["scheduled"])
        self.assertEqual(self.fx.post_calls,1)

    def test_signed_native_api_routes_one_click_to_current_owner(self):
        fx=OriginalScopedEditTests(
            "test_pause_generic_followup_starts_buyer_research_without_draft_or_send")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        import multi_sales_one_click_schedule as SERVICE
        from unittest.mock import patch
        with patch.object(SERVICE,"submit",return_value={
                "ok":True,"approved":True,"scheduled":True,
                "queue_state":"accepted","email_id":"EML-IRIS",
                "email_sent":False}) as submit:
            got=fx.request(
                "POST","/api/email-outbox/EML-IRIS/approve-and-schedule",
                {"expected_content_hash":"a"*64,"approved_by":IRIS})
        self.assertEqual(got.status_code,200,got.text)
        self.assertTrue(got.json()["scheduled"])
        args=submit.call_args.args
        self.assertEqual(args[1:3],(IRIS,"EML-IRIS"))

    def test_4193_reloading_recovers_during_pre_approve_wait_single_click_succeeds(self):
        states = iter([
            (False, "policy_reload_required"),
            (False, "ConnectError"),
            (True, "ready"),
        ])
        calls = {"n": 0}
        def fake_probe():
            calls["n"] += 1
            return next(states, (True, "ready"))
        with patch.object(ONE.time, "sleep", return_value=None):
            result = ONE.submit(
                self.db, self.uid, self.eid,
                DRAFT.ApprovalIn(expected_content_hash=self.hash, approved_by=self.uid),
                transport=self.fx.transport, receipt_key=RECEIPT_KEY,
                enqueue_key=ENQUEUE_KEY, hub_ready_fn=fake_probe,
            )
        self.assertEqual(calls["n"], 3)
        self.assertTrue(result["approved"])
        self.assertTrue(result["scheduled"])
        self.assertEqual(result["queue_state"], "accepted")
        self.assertEqual(self.row()["status"], "scheduled")
        self.assertEqual(self.fx.post_calls, 1)

    def test_4193_unavailable_refuses_before_approval_without_needs_reconcile(self):
        with patch.object(ONE, "_ensure_4193_ready", wraps=ONE._ensure_4193_ready):
            with patch.object(ONE.time, "sleep", return_value=None), \
                 patch.object(ONE.time, "monotonic", side_effect=[0.0, 0.5, 13.0]):
                with self.assertRaises(HTTPException) as ctx:
                    ONE.submit(
                        self.db, self.uid, self.eid,
                        DRAFT.ApprovalIn(expected_content_hash=self.hash, approved_by=self.uid),
                        transport=self.fx.transport, receipt_key=RECEIPT_KEY,
                        enqueue_key=ENQUEUE_KEY,
                        hub_ready_fn=lambda: (False, "policy_reload_required"),
                    )
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("未批准", str(ctx.exception.detail))
        self.assertEqual(self.row()["status"], "awaiting_approval")
        self.assertEqual(self.fx.post_calls, 0)
        intent = self.fx.base.conn.execute(
            "SELECT * FROM personal_email_handoff_intents WHERE email_id=?",
            (self.eid,),
        ).fetchone()
        self.assertIsNone(intent)


if __name__=="__main__":
    unittest.main()
