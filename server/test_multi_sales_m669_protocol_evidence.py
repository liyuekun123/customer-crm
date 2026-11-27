"""M6-69 fake SMTP phase evidence, three isolated worker processes.

Not one test creates a real SMTP connection or updates production clients.
"""
from __future__ import annotations

import json
import sqlite3
import unittest
from dataclasses import replace

import multi_sales_mail_hub_boundary_m667 as BOUNDARY
import multi_sales_mail_hub_evidence_m669 as EVIDENCE
from test_multi_sales_m668_two_ledger_reconciliation import CrossLedgerReconciliationTests


class SmtpPhaseEvidenceTests(unittest.TestCase):
    def setUp(self):
        fixture=CrossLedgerReconciliationTests(
            "test_frozen_permits_are_non_sending_and_account_isolated")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.worker=fixture.fx.proc

    def spec(self,i):
        return self.fx.spec(i)

    def eid(self,i):
        return self.fx.eid(i)

    def setup_attempt(self,i):
        self.fx.prepared(i)
        self.fx.freeze(i)
        result=self.fx.boundary(i)
        self.assertEqual(result["state"],"delivery_unknown")

    def capture(self,i,scenario):
        return self.worker._req(i,action="evidence_capture_mock",
                                external_id=self.eid(i),scenario=scenario)

    def inspect_worker(self,i):
        return self.worker._req(i,action="evidence_status_mock",
                                external_id=self.eid(i))

    def test_three_separate_workers_signed_phase_evidence(self):
        for i,scenario in enumerate(("accepted","lost_after_body",
                                      "failed_before_connect")):
            self.setup_attempt(i)
            response=self.capture(i,scenario)
            self.assertFalse(response["can_send"])
            self.assertEqual(response["real_smtp_actions"],0)
            self.assertFalse(response["delivery_confirmed"])
            check=self.inspect_worker(i)
            self.assertEqual(check["account_id"],self.spec(i).account_id)
            self.assertFalse(check["is_real_smtp_evidence"])
            self.assertFalse(check["actual_smtp_accepted"])
            self.assertFalse(check["retry_allowed"])
            self.assertTrue(check["evidence_hash"])

    def test_final_250_requires_complete_mock_smtp_stage_sequence(self):
        self.setup_attempt(0)
        self.capture(0,"accepted")
        status=self.inspect_worker(0)
        self.assertEqual(status["classification"],"mock_server_accepted")
        self.assertEqual(status["stage_count"],6)
        review=EVIDENCE.reconcile_review(self.fx.db,self.spec(0),self.eid(0))
        self.assertFalse(review["crm_marked_sent"])
        self.assertTrue(review["manual_reconciliation_required"])
        self.assertEqual(review["classification"],"mock_server_accepted")
        self.assertEqual(self.fx.crm.execute(
             "SELECT status FROM email_outbox WHERE id=?",
             (self.eid(0),)).fetchone()[0],"approved")

    def test_phase_classification_distinguishes_pre_data_reject_from_unknown(self):
        for i,scenario,expected in (
            (0,"data_rejected","mock_pre_data_failure"),
            (1,"lost_after_body","mock_submission_unknown"),
            (2,"final_5xx","mock_server_rejected")):
            self.setup_attempt(i)
            self.capture(i,scenario)
            review=EVIDENCE.reconcile_review(self.fx.db,self.spec(i),self.eid(i))
            self.assertEqual(review["classification"],expected)
            self.assertFalse(review["retry_allowed"])
            self.assertFalse(review["delivery_confirmed"])

    def test_no_attempt_has_no_worker_smtp_evidence(self):
        self.fx.prepared(1)
        self.fx.freeze(1)
        self.assertFalse(self.capture(1,"accepted")["ok"])
        with self.assertRaises(EVIDENCE.EvidenceError):
            EVIDENCE.inspect_readonly(self.spec(1),self.fx.db,self.eid(1))

    def test_no_frozen_crm_permit_rejects_mock_250(self):
        self.fx.prepared(2)
        self.assertTrue(self.fx.fx.worker_attempt(2)["ok"])
        self.assertFalse(self.capture(2,"accepted")["ok"])

    def test_replayed_identical_event_stays_single_durable_row(self):
        self.setup_attempt(0)
        first=self.capture(0,"accepted")
        second=self.capture(0,"accepted")
        self.assertFalse(first["replay"])
        self.assertTrue(second["replay"])
        with sqlite3.connect(self.spec(0).queue_path) as queue:
            self.assertEqual(queue.execute(
                "SELECT count(*) FROM m669_phase_evidence").fetchone()[0],1)

    def test_conflicting_late_250_cannot_replace_unknown(self):
        self.setup_attempt(1)
        self.capture(1,"lost_after_body")
        self.assertFalse(self.capture(1,"accepted")["ok"])
        review=EVIDENCE.reconcile_review(self.fx.db,self.spec(1),self.eid(1))
        self.assertEqual(review["classification"],"mock_submission_unknown")
        self.assertFalse(review["retry_allowed"])

    def test_cross_account_worker_rejects_other_employee_email(self):
        for i in (0,1):
            self.setup_attempt(i)
        response=self.worker._req(
            0,action="evidence_capture_mock",external_id=self.eid(1),
            scenario="accepted")
        self.assertFalse(response["ok"])
        self.assertEqual(self.inspect_worker(0)["classification"],
                         "mock_outcome_unobserved")

    def test_tampered_signed_evidence_cannot_be_reviewed(self):
        self.setup_attempt(2)
        self.capture(2,"lost_after_body")
        with sqlite3.connect(self.spec(2).queue_path) as db:
            row=db.execute("""SELECT signed_record_json
                  FROM m669_phase_evidence""").fetchone()[0]
            changed=json.loads(row)
            changed["payload"]["script"]="accepted"
            changed["payload"]["stages"]=list(EVIDENCE.SCRIPTS["accepted"])
            changed["payload"]["classification"]="mock_server_accepted"
            db.execute("""UPDATE m669_phase_evidence
                  SET signed_record_json=?""",(json.dumps(changed),))
            db.commit()
        with self.assertRaises(EVIDENCE.EvidenceError):
            EVIDENCE.reconcile_review(self.fx.db,self.spec(2),self.eid(2))
        self.assertIsNone(self.fx.crm.execute(
            "SELECT name FROM sqlite_master WHERE name='m669_evidence_reviews'"
        ).fetchone())

    def test_reconcile_after_worker_crash_loses_response_not_evidence(self):
        self.setup_attempt(0)
        self.capture(0,"accepted")
        spec=self.spec(0)
        child=self.worker.supervisor.workers[spec.slot]
        child.process.kill()
        child.process.wait(timeout=5)
        self.worker.supervisor.start(spec.owner_user_id,spec.account_id)
        r=EVIDENCE.reconcile_review(self.fx.db,spec,self.eid(0))
        self.assertEqual(r["classification"],"mock_server_accepted")
        self.assertFalse(r["delivery_confirmed"])
        self.assertFalse(r["release_authorized"])

    def test_reconcile_unobserved_then_late_signed_evidence_is_monotonic(self):
        self.setup_attempt(1)
        first=EVIDENCE.reconcile_review(self.fx.db,self.spec(1),self.eid(1))
        self.assertEqual(first["classification"],"mock_outcome_unobserved")
        self.assertEqual(first["review_revision"],1)
        self.capture(1,"lost_after_body")
        second=EVIDENCE.reconcile_review(self.fx.db,self.spec(1),self.eid(1))
        self.assertEqual(second["classification"],"mock_submission_unknown")
        self.assertEqual(second["review_revision"],2)
        third=EVIDENCE.reconcile_review(self.fx.db,self.spec(1),self.eid(1))
        self.assertEqual(third["review_revision"],2)
        self.assertFalse(third["retry_allowed"])

    def test_post_attempt_approval_revocation_is_explicit_review(self):
        self.setup_attempt(0)
        self.capture(0,"accepted")
        self.fx.crm.execute("""UPDATE email_outbox SET approval_status='revoked'
                               WHERE id=?""",(self.eid(0),))
        self.fx.crm.commit()
        r=EVIDENCE.reconcile_review(self.fx.db,self.spec(0),self.eid(0))
        self.assertEqual(r["classification"],"post_attempt_revocation_review")
        self.assertFalse(r["crm_marked_sent"])

    def test_real_sender_and_unrecognized_scenario_cannot_enter_transport(self):
        self.setup_attempt(2)
        self.assertFalse(self.capture(2,"actual_network_send")["ok"])
        real=replace(self.spec(2),sender="iris@lanjingchemical.com")
        with self.assertRaises(BOUNDARY.BoundaryIsolationError):
            EVIDENCE.simulate_worker_capture(real,self.fx.db,self.eid(2),
                                             "accepted")
        with self.assertRaises(EVIDENCE.EvidenceError):
            EVIDENCE.forbid_real_transport()


if __name__=="__main__":
    unittest.main()
