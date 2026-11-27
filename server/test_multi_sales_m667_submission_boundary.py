"""M6-67 real child processes, fake last-mile SMTP attempt. NO email delivery."""
from __future__ import annotations

import base64
import hashlib
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_mail_hub_keys_m665 as KEYS
import multi_sales_mail_hub_pilot_m666 as PILOT
from test_multi_sales_m665_keys_mime import KeyEpochAndMimeTests


class PhysicalBoundaryTests(unittest.TestCase):
    def setUp(self):
        fixture=KeyEpochAndMimeTests(
            "test_valid_frozen_mime_after_signed_enqueue_is_only_preflight")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.k=fixture
        self.s=fixture.fx
        self.g=fixture.fx.fx
        self.proc=fixture.fx.fx.fx.fx

    def spec(self,index):
        return self.k.spec(index)

    def email_id(self,index):
        return self.g.eid(index)

    def fake_payload(self,index,*,message=None,raw=None):
        spec=self.spec(index)
        if raw is None:
            msg=message if message is not None else self.k.msg(index)[0]
            raw=msg.as_bytes()
        claim={"email_id":self.email_id(index),
               "approved_hash":self.g.hashes[self.email_id(index)],
               "send_at_beijing":self.g.when,
               "mime_sha256":hashlib.sha256(raw).hexdigest()}
        return (KEYS.fixture_keyring(spec).sign("mime_proof",claim),
                base64.b64encode(raw).decode("ascii"))

    def worker_attempt(self,index,*,assertion=None,encoded=None):
        if assertion is None or encoded is None:
            assertion,encoded=self.fake_payload(index)
        return self.proc._req(index,action="boundary_attempt",
            assertion=assertion,encoded_mime=encoded,
            envelope_from=self.spec(index).sender,
            envelope_to=[f"buyer{index}@example.test"])

    def status(self,index):
        return self.proc._req(index,action="boundary_status",
                              external_id=self.email_id(index))

    def test_three_isolated_workers_commit_once_before_fake_smtp(self):
        for index in range(3):
            self.k.submit_v2(index)
            result=self.worker_attempt(index)
            self.assertTrue(result["ok"],result)
            self.assertEqual(result["state"],"delivery_unknown")
            self.assertEqual(result["revision"],2)
            self.assertFalse(result["can_send"])
            self.assertFalse(result["retry_allowed"])
            self.assertFalse(result["delivery_confirmed"])
            self.assertFalse(result["smtp_called"])
            persisted=self.status(index)
            self.assertEqual(persisted["state"],"delivery_unknown")
            self.assertEqual(persisted["revision"],2)
            self.assertEqual(persisted["account_id"],self.spec(index).account_id)
        self.assertEqual(len({self.spec(i).slot for i in range(3)}),3)

    def test_signature_from_other_employee_is_rejected_without_queue_claim(self):
        for index in (0,1):
            self.k.submit_v2(index)
        forged,encoded=self.fake_payload(1)
        attempt=self.worker_attempt(0,assertion=forged,encoded=encoded)
        self.assertFalse(attempt["ok"])
        self.assertEqual(self.status(0)["state"],"no_attempt_recorded")
        self.assertEqual(self.status(1)["state"],"no_attempt_recorded")

    def test_tampered_mime_after_signed_claim_fails_without_state_transition(self):
        self.k.submit_v2(1)
        claim,encoded=self.fake_payload(1)
        forged=encoded[:-4]+"AAAA"
        result=self.worker_attempt(1,assertion=claim,encoded=forged)
        self.assertFalse(result["ok"])
        self.assertEqual(self.status(1)["state"],"no_attempt_recorded")

    def test_valid_mac_cannot_authorize_extra_bcc_or_modified_body(self):
        self.k.submit_v2(2)
        for alteration in ("bcc","body","subject"):
            msg,_=self.k.msg(2)
            if alteration=="bcc":
                msg["Bcc"]="private@example.test"
            elif alteration=="body":
                msg.get_body(preferencelist=("plain",)).set_content(
                    "changed unapproved offer")
            else:
                msg.replace_header("Subject","changed subject")
            signed,encoded=self.fake_payload(2,message=msg)
            result=self.worker_attempt(2,assertion=signed,encoded=encoded)
            self.assertFalse(result["ok"])
            self.assertEqual(self.status(2)["state"],"no_attempt_recorded")

    def test_approval_revoke_before_last_step_does_not_reserve_attempt(self):
        self.k.submit_v2(0)
        self.g.conn.execute("""UPDATE email_outbox SET approval_status='revoked'
             WHERE id=?""",(self.email_id(0),))
        self.g.conn.commit()
        self.assertFalse(self.worker_attempt(0)["ok"])
        self.assertEqual(self.status(0)["state"],"no_attempt_recorded")

    def test_cancelled_queued_job_denies_submission(self):
        self.k.submit_v2(1)
        self.g.conn.execute("""UPDATE personal_email_handoff_intents
             SET state='cancel_requested' WHERE email_id=?""",
             (self.email_id(1),))
        self.g.conn.commit()
        self.s.signed_ok(1,"cancel")
        self.assertFalse(self.worker_attempt(1)["ok"])
        self.assertEqual(self.status(1)["state"],"no_attempt_recorded")

    def test_exactly_one_attempt_even_if_request_replayed(self):
        self.k.submit_v2(2)
        self.assertTrue(self.worker_attempt(2)["ok"])
        self.assertFalse(self.worker_attempt(2)["ok"])
        with sqlite3.connect(self.spec(2).queue_path) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM m667_submission_attempts").fetchone()[0],1)
            self.assertEqual(conn.execute(
                "SELECT state,revision FROM m664_offline_handoffs").fetchone(),
                ("delivery_unknown",2))

    def test_concurrent_claims_compete_for_one_immutable_attempt(self):
        self.k.submit_v2(1)
        spec=self.spec(1)
        assertion,encoded=self.fake_payload(1)
        def claim():
            try:
                return BOUNDARY.simulate_boundary(
                    spec,self.g.db,assertion,encoded,spec.sender,
                    ["buyer1@example.test"])
            except BOUNDARY.BoundaryIsolationError:
                return {"ok":False}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _index:claim(),(0,1)))
        self.assertEqual(sum(result.get("ok") is True for result in results),1)
        with sqlite3.connect(spec.queue_path) as queue:
            self.assertEqual(queue.execute(
                "SELECT count(*) FROM m667_submission_attempts").fetchone()[0],1)
        self.assertEqual(self.status(1)["state"],"delivery_unknown")

    def test_post_commit_approval_change_cannot_resurrect_one_shot(self):
        self.k.submit_v2(0)
        self.assertTrue(self.worker_attempt(0)["ok"])
        self.g.conn.execute("""UPDATE email_outbox SET approval_status='revoked'
             WHERE id=?""",(self.email_id(0),))
        self.g.conn.commit()
        self.assertFalse(self.worker_attempt(0)["ok"])
        self.assertEqual(self.status(0)["state"],"delivery_unknown")
        self.assertFalse(self.status(0)["retry_allowed"])

    def test_crash_after_commit_persists_unknown_and_never_retries(self):
        self.k.submit_v2(0)
        spec=self.spec(0)
        signed,encoded=self.fake_payload(0)
        def fake_crash():
            raise SystemExit("synthetic crash after durable COMMIT")
        with self.assertRaises(SystemExit):
            BOUNDARY.simulate_boundary(
                spec,self.g.db,signed,encoded,spec.sender,
                ["buyer0@example.test"],after_commit=fake_crash)
        old=self.proc.supervisor.workers[spec.slot]
        old.process.kill()
        old.process.wait(timeout=5)
        self.proc.supervisor.start(spec.owner_user_id,spec.account_id)
        persisted=self.status(0)
        self.assertEqual(persisted["state"],"delivery_unknown")
        self.assertFalse(persisted["retry_allowed"])
        self.assertFalse(self.worker_attempt(0)["ok"])

    def test_crash_before_reservation_has_zero_attempts(self):
        self.k.submit_v2(1)
        spec=self.spec(1)
        signed,encoded=self.fake_payload(1)
        with patch.object(BOUNDARY.HANDOFF,"verify_readonly",
                          side_effect=SystemExit("synthetic before COMMIT")):
            with self.assertRaises(SystemExit):
                BOUNDARY.simulate_boundary(
                    spec,self.g.db,signed,encoded,spec.sender,
                    ["buyer1@example.test"])
        self.assertEqual(self.status(1)["state"],"no_attempt_recorded")
        with sqlite3.connect(spec.queue_path) as queue:
            self.assertEqual(queue.execute(
                "SELECT state FROM m664_offline_handoffs").fetchone()[0],"queued")

    def test_cancel_race_after_presend_fails_closed(self):
        self.k.submit_v2(0)
        spec=self.spec(0)
        signed,encoded=self.fake_payload(0)
        original=BOUNDARY.PRESEND.check_physical_message
        def cancel_after_preflight(*args,**kwargs):
            verified=original(*args,**kwargs)
            self.g.conn.execute("""UPDATE personal_email_handoff_intents
                SET state='cancel_requested' WHERE email_id=?""",
                (self.email_id(0),))
            self.g.conn.commit()
            return verified
        with patch.object(BOUNDARY.PRESEND,"check_physical_message",
                          side_effect=cancel_after_preflight):
            with self.assertRaises(BOUNDARY.BoundaryIsolationError):
                BOUNDARY.simulate_boundary(
                    spec,self.g.db,signed,encoded,spec.sender,
                    ["buyer0@example.test"])
        self.assertEqual(self.status(0)["state"],"no_attempt_recorded")

    def test_rollback_after_unknown_preserves_evidence(self):
        self.k.submit_v2(2)
        self.assertTrue(self.worker_attempt(2)["ok"])
        report=PILOT.simulate_rollback(self.spec(2),test_mode=True)
        self.assertEqual(report["unresolved_delivery"],1)
        self.assertEqual(report["quarantined_jobs"],0)
        self.assertEqual(report["next_action"],"manual_reconcile_no_retry")
        self.assertEqual(self.status(2)["state"],"delivery_unknown")

    def test_real_mailbox_cannot_enter_test_smtp_boundary(self):
        self.k.submit_v2(1)
        spec=replace(self.spec(1),sender="iris@lanjingchemical.com")
        signed,encoded=self.fake_payload(1)
        with self.assertRaises(BOUNDARY.BoundaryIsolationError):
            BOUNDARY.simulate_boundary(
                spec,self.g.db,signed,encoded,spec.sender,
                ["buyer1@example.test"])
        with self.assertRaises(BOUNDARY.BoundaryIsolationError):
            BOUNDARY.forbid_real_send(spec)

    def test_invalid_body_cannot_escape_fake_parser_or_access_mail_service(self):
        self.k.submit_v2(0)
        valid,encoded=self.fake_payload(0)
        self.assertFalse(self.worker_attempt(
            0,assertion=valid,encoded="not-base64???")["ok"])
        self.assertEqual(self.status(0)["state"],"no_attempt_recorded")
        with self.assertRaises(BOUNDARY.BoundaryIsolationError):
            BOUNDARY.parse_fictional_mime(
                "A"*(BOUNDARY.MAX_MIME*2+2))
        self.assertEqual(self.status(0)["state"],"no_attempt_recorded")


if __name__=="__main__":
    unittest.main()
