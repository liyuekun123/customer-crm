"""M6-68 signed fake SMTP evidence and cross-DB permit/recovery tests.

No production emails, no SMTP network, no actual Keychain access. Three
independent fictional employees, temporary CRM and isolated worker SQLite.
"""
from __future__ import annotations

import hashlib
import sqlite3
import unittest
from dataclasses import replace

import multi_sales_mail_hub_keys_m665 as KEYS
import multi_sales_mail_hub_reconcile_m668 as RECON
import multi_sales_mail_hub_boundary_m667 as BOUNDARY
from test_multi_sales_m667_submission_boundary import PhysicalBoundaryTests


class CrossLedgerReconciliationTests(unittest.TestCase):
    def setUp(self):
        fixture=PhysicalBoundaryTests(
            "test_three_isolated_workers_commit_once_before_fake_smtp")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.db=fixture.g.db
        self.crm=fixture.g.conn
        self.frozen_mime={}

    def spec(self,index):
        return self.fx.spec(index)

    def eid(self,index):
        return self.fx.email_id(index)

    def prepared(self,index):
        self.fx.k.submit_v2(index)
        payload=self.fx.fake_payload(index)
        self.frozen_mime[index]=payload
        return payload

    def freeze(self,index,assertion=None,encoded=None):
        if assertion is None or encoded is None:
            assertion,encoded=self.frozen_mime[index]
        return RECON.freeze(
            self.db,self.spec(index),assertion,encoded,
            self.spec(index).sender,[f"buyer{index}@example.test"])

    def boundary(self,index,assertion=None,encoded=None,**kwargs):
        if assertion is None or encoded is None:
            assertion,encoded=self.frozen_mime[index]
        return RECON.checked_boundary(
            self.db,self.spec(index),assertion,encoded,
            self.spec(index).sender,[f"buyer{index}@example.test"],**kwargs)

    def fake_smtp_fact(self,index,mock_result="smtp_250"):
        status=BOUNDARY.status_readonly(self.spec(index),self.eid(index))
        self.assertEqual(status["state"],"delivery_unknown")
        fact={"email_id":self.eid(index),
              "approved_hash":status["approved_hash"],
              "mime_sha256":status["mime_sha256"],
              "attempt_revision":status["revision"],
              "mock_result":mock_result}
        return KEYS.fixture_keyring(self.spec(index)).sign("receipt",fact)

    def test_frozen_permits_are_non_sending_and_account_isolated(self):
        for i in range(3):
            self.prepared(i)
            frozen=self.freeze(i)
            self.assertEqual(frozen["state"],"frozen")
            self.assertEqual(frozen["account_id"],self.spec(i).account_id)
            self.assertFalse(frozen["can_send"])
            self.assertFalse(frozen["retry_allowed"])
            with sqlite3.connect(self.db) as crm:
                row=crm.execute("""SELECT state,owner_user_id,account_id
                   FROM m668_frozen_permits WHERE slot=? AND email_id=?""",
                   (self.spec(i).slot,self.eid(i))).fetchone()
            self.assertEqual(row,("frozen",self.spec(i).owner_user_id,
                                  self.spec(i).account_id))

    def test_cannot_submit_before_crm_frozen_permit(self):
        self.prepared(1)
        with self.assertRaises(RECON.ReconciliationError):
            self.boundary(1)
        self.assertEqual(self.fx.status(1)["state"],"no_attempt_recorded")

    def test_after_freeze_one_durable_worker_attempt_and_no_send(self):
        self.prepared(0)
        self.freeze(0)
        result=self.boundary(0)
        self.assertEqual(result["state"],"delivery_unknown")
        self.assertFalse(result["smtp_called"])
        self.assertFalse(result["delivery_confirmed"])
        self.assertFalse(result["retry_allowed"])
        reconciled=RECON.reconcile(self.db,self.spec(0),self.eid(0))
        self.assertTrue(reconciled["worker_attempt_recorded"])
        self.assertEqual(reconciled["state"],"submission_unknown")
        self.assertFalse(reconciled["crm_marked_sent"])
        self.assertEqual(self.crm.execute(
            "SELECT status FROM email_outbox WHERE id=?",
            (self.eid(0),)).fetchone()[0],"approved")

    def test_worker_receipt_lost_after_commit_reconciles_from_database(self):
        self.prepared(1)
        self.freeze(1)
        def lost_ack():
            raise SystemExit("fictional crash after durable commit")
        with self.assertRaises(SystemExit):
            self.boundary(1,after_commit=lost_ack)
        r=RECON.reconcile(self.db,self.spec(1),self.eid(1))
        self.assertEqual(r["state"],"submission_unknown")
        self.assertTrue(r["worker_attempt_recorded"])
        self.assertFalse(r["retry_allowed"])
        with self.assertRaises(RECON.ReconciliationError):
            self.boundary(1)

    def test_missing_worker_attempt_stays_pending_manual_reconcile(self):
        self.prepared(2)
        self.freeze(2)
        r=RECON.reconcile(self.db,self.spec(2),self.eid(2))
        self.assertEqual(r["state"],"submission_unknown")
        self.assertFalse(r["worker_attempt_recorded"])
        self.assertFalse(r["retry_allowed"])
        # A future dispatcher cannot take a reconciled frozen permit as
        # renewed sending authority.
        with self.assertRaises(RECON.ReconciliationError):
            self.boundary(2)

    def test_mock_250_is_only_test_evidence_not_real_sent(self):
        self.prepared(0)
        self.freeze(0)
        self.boundary(0)
        assertion=self.fake_smtp_fact(0,"smtp_250")
        fact=RECON.mock_smtp_event(self.spec(0),self.db,self.eid(0),assertion)
        self.assertFalse(fact["actual_smtp_accepted"])
        r=RECON.reconcile(self.db,self.spec(0),self.eid(0))
        self.assertEqual(r["state"],"mock_acceptance_observed")
        self.assertTrue(r["mock_smtp_250_observed"])
        self.assertFalse(r["delivery_confirmed"])
        self.assertFalse(r["crm_marked_sent"])
        self.assertFalse(r["retry_allowed"])
        self.assertEqual(self.crm.execute(
            "SELECT status FROM email_outbox WHERE id=?",
            (self.eid(0),)).fetchone()[0],"approved")

    def test_timeout_and_connection_failure_remain_unknown(self):
        for i,outcome in [(0,"timeout"),(1,"connection_failed")]:
            self.prepared(i)
            self.freeze(i)
            self.boundary(i)
            RECON.mock_smtp_event(
                self.spec(i),self.db,self.eid(i),
                self.fake_smtp_fact(i,outcome))
            recon=RECON.reconcile(self.db,self.spec(i),self.eid(i))
            self.assertEqual(recon["state"],"submission_unknown")
            self.assertFalse(recon["retry_allowed"])
            self.assertFalse(recon["mock_smtp_250_observed"])

    def test_duplicate_same_mock_receipt_is_idempotent(self):
        self.prepared(1);self.freeze(1);self.boundary(1)
        signed=self.fake_smtp_fact(1)
        first=RECON.mock_smtp_event(self.spec(1),self.db,self.eid(1),signed)
        second=RECON.mock_smtp_event(self.spec(1),self.db,self.eid(1),signed)
        self.assertFalse(first["replay"])
        self.assertTrue(second["replay"])
        self.assertEqual(RECON.reconcile(
            self.db,self.spec(1),self.eid(1))["state"],"mock_acceptance_observed")
        with sqlite3.connect(self.spec(1).queue_path) as worker:
            self.assertEqual(worker.execute(
                "SELECT count(*) FROM m668_smtp_mock_events").fetchone()[0],1)

    def test_worker_fact_persists_after_child_crash_before_crm_reconciliation(self):
        self.prepared(0);self.freeze(0);self.boundary(0)
        RECON.mock_smtp_event(self.spec(0),self.db,self.eid(0),
                              self.fake_smtp_fact(0,"smtp_250"))
        # The independent worker process may die before CRM has copied the
        # evidence. The immutable worker ledger, not its lost response, wins.
        spec=self.spec(0)
        child=self.fx.proc.supervisor.workers[spec.slot]
        child.process.kill()
        child.process.wait(timeout=5)
        self.fx.proc.supervisor.start(spec.owner_user_id,spec.account_id)
        status=RECON.reconcile(self.db,spec,self.eid(0))
        self.assertEqual(status["state"],"mock_acceptance_observed")
        self.assertFalse(status["delivery_confirmed"])
        self.assertFalse(status["retry_allowed"])
        self.assertFalse(status["crm_marked_sent"])

    def test_tampered_mock_smtp_fact_is_never_promoted(self):
        self.prepared(1);self.freeze(1);self.boundary(1)
        RECON.mock_smtp_event(self.spec(1),self.db,self.eid(1),
                              self.fake_smtp_fact(1,"timeout"))
        with sqlite3.connect(self.spec(1).queue_path) as worker:
            worker.execute("""UPDATE m668_smtp_mock_events
                       SET mock_result='smtp_250' WHERE email_id=?""",
                       (self.eid(1),))
            worker.commit()
        with self.assertRaises(RECON.ReconciliationError):
            RECON.reconcile(self.db,self.spec(1),self.eid(1))
        self.assertEqual(self.crm.execute(
            "SELECT state FROM m668_frozen_permits WHERE email_id=?",
            (self.eid(1),)).fetchone()[0],"frozen")

    def test_conflicting_mock_receipt_is_not_overwritten(self):
        self.prepared(2);self.freeze(2);self.boundary(2)
        RECON.mock_smtp_event(self.spec(2),self.db,self.eid(2),
                              self.fake_smtp_fact(2,"timeout"))
        with self.assertRaises(RECON.ReconciliationError):
            RECON.mock_smtp_event(self.spec(2),self.db,self.eid(2),
                                  self.fake_smtp_fact(2,"smtp_250"))
        r=RECON.reconcile(self.db,self.spec(2),self.eid(2))
        self.assertEqual(r["state"],"submission_unknown")
        self.assertFalse(r["delivery_confirmed"])

    def test_cross_account_fact_cannot_be_used_as_other_mailbox(self):
        for i in (0,1):
            self.prepared(i);self.freeze(i);self.boundary(i)
        foreign=self.fake_smtp_fact(1)
        with self.assertRaises(RECON.ReconciliationError):
            RECON.mock_smtp_event(self.spec(0),self.db,self.eid(0),foreign)
        self.assertEqual(RECON.reconcile(
            self.db,self.spec(0),self.eid(0))["state"],"submission_unknown")

    def test_revoke_after_freeze_blocks_worker_and_hides_no_delivery(self):
        self.prepared(0);self.freeze(0)
        self.crm.execute("UPDATE email_outbox SET approval_status='revoked' WHERE id=?",
                         (self.eid(0),))
        self.crm.commit()
        with self.assertRaises(BOUNDARY.BoundaryIsolationError):
            self.boundary(0)
        result=RECON.reconcile(self.db,self.spec(0),self.eid(0))
        self.assertEqual(result["state"],"submission_unknown")
        self.assertFalse(result["delivery_confirmed"])

    def test_cancel_after_freeze_prevents_worker_attempt(self):
        self.prepared(1);self.freeze(1)
        self.crm.execute("""UPDATE personal_email_handoff_intents
             SET state='cancel_requested' WHERE email_id=?""",(self.eid(1),))
        self.crm.commit()
        with self.assertRaises(BOUNDARY.BoundaryIsolationError):
            self.boundary(1)
        self.assertEqual(self.fx.status(1)["state"],"no_attempt_recorded")

    def test_immutable_mime_and_hash_mismatch_blocks_freeze(self):
        self.prepared(2)
        msg,_=self.fx.k.msg(2)
        msg["Bcc"]="leak@example.test"
        forged,encoded=self.fx.fake_payload(2,message=msg)
        with self.assertRaises(RECON.ReconciliationError):
            self.freeze(2,forged,encoded)
        assert self.crm.execute("SELECT name FROM sqlite_master WHERE name='m668_frozen_permits'").fetchone() is None

    def test_conflicting_frozen_approval_cannot_replace_original(self):
        self.prepared(0);self.freeze(0)
        with self.assertRaises(RECON.ReconciliationError):
            self.freeze(0)
        self.assertEqual(self.crm.execute(
            "SELECT count(*) FROM m668_frozen_permits WHERE email_id=?",
            (self.eid(0),)).fetchone()[0],1)

    def test_fake_250_requires_real_worker_attempt_evidence(self):
        self.prepared(0);self.freeze(0)
        signed=KEYS.fixture_keyring(self.spec(0)).sign("receipt",{
            "email_id":self.eid(0),
            "approved_hash":self.fx.g.hashes[self.eid(0)],
            "mime_sha256":"0"*64,"attempt_revision":2,
            "mock_result":"smtp_250"})
        with self.assertRaises(RECON.ReconciliationError):
            RECON.mock_smtp_event(self.spec(0),self.db,self.eid(0),signed)
        self.assertEqual(RECON.reconcile(
            self.db,self.spec(0),self.eid(0))["state"],"submission_unknown")

    def test_real_account_and_production_dispatch_rejected(self):
        spec=replace(self.spec(0),sender="iris@lanjingchemical.com")
        with self.assertRaises(BOUNDARY.BoundaryIsolationError):
            RECON.reconcile(self.db,spec,self.eid(0))
        with self.assertRaises(RECON.ReconciliationError):
            RECON.forbid_production_dispatch()

    def test_reconciliation_repeated_does_not_create_extra_attempt(self):
        self.prepared(1);self.freeze(1);self.boundary(1)
        first=RECON.reconcile(self.db,self.spec(1),self.eid(1))
        second=RECON.reconcile(self.db,self.spec(1),self.eid(1))
        self.assertEqual(first,second)
        with sqlite3.connect(self.spec(1).queue_path) as q:
            self.assertEqual(q.execute(
                "SELECT count(*) FROM m667_submission_attempts").fetchone()[0],1)


if __name__=="__main__":
    unittest.main()
