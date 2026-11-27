"""M6-64 signed durable two-ledger rehearsal across 3 real OS processes.

ALL senders are fictional example.test; never any Keychain, network or SMTP.
"""
from __future__ import annotations

import sqlite3
import time
import unittest
from unittest.mock import patch

import multi_sales_mail_hub_protocol_m664 as PROTOCOL
import multi_sales_mail_hub_ledger_m664 as LEDGER
import multi_sales_mail_hub_handoff_m663 as HANDOFF
from test_multi_sales_m663_handoff_receipts import GenericPersonalHandoffTests


class SignedTwoLedgerTests(unittest.TestCase):
    def setUp(self):
        fixture=GenericPersonalHandoffTests(
            "test_three_distinct_os_workers_validate_current_handoff_without_sending")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fx=fixture
        self.supervisor=fixture.fx.fx.supervisor
        self.supervisor_starts=fixture.fx.fx._start_all()
        self.db=fixture.conn

    def request(self,i,operation="enqueue",**kwargs):
        spec=self.fx.fx.spec(i)
        return PROTOCOL.sign(spec,operation,self.fx.eid(i),
            self.fx.hashes[self.fx.eid(i)],self.fx.when,**kwargs)

    def send(self,i,signed):
        return self.fx.fx.fx._req(i,action="signed_handoff",signed=signed)

    def signed_ok(self,i,operation="enqueue",**kwargs):
        result=self.send(i,self.request(i,operation,**kwargs))
        self.assertTrue(result.get("mac"),result)
        return PROTOCOL.verify_receipt(self.fx.fx.spec(i),result)

    def test_three_accounts_independent_signed_receipts_and_no_smtp(self):
        pids={x["pid"] for x in self.supervisor_starts}
        self.assertEqual(len(pids),3)
        seen=set()
        for i in range(3):
            result=self.signed_ok(i)
            self.assertEqual(result["state"],"queued")
            self.assertEqual(result["revision"],1)
            self.assertFalse(result["replay"])
            self.assertFalse(result["can_send"])
            self.assertFalse(result["delivery_confirmed"])
            self.assertEqual(result["smtp_messages_sent"],0)
            seen.add(result["slot"])
        self.assertEqual(len(seen),3)

    def test_lost_enqueue_ack_retry_returns_one_existing_job(self):
        first=self.signed_ok(1)
        self.assertFalse(first["replay"])
        second=self.signed_ok(1,nonce="reconciliation_retry_0001")
        self.assertEqual(second["state"],"queued")
        self.assertTrue(second["replay"])
        self.assertEqual(second["revision"],1)
        with sqlite3.connect(self.fx.fx.spec(1).queue_path) as queue:
            self.assertEqual(queue.execute(
                "SELECT count(*) FROM m664_offline_handoffs").fetchone()[0],1)

    def test_restart_after_ack_loss_requires_status_not_new_send(self):
        self.signed_ok(2)
        spec=self.fx.fx.spec(2)
        worker=self.supervisor.workers[spec.slot]
        worker.process.kill()
        worker.process.wait(timeout=4)
        restarted=self.supervisor.start(spec.owner_user_id,spec.account_id)
        self.assertNotEqual(restarted["pid"],worker.process.pid)
        status=self.signed_ok(2,"status")
        self.assertEqual(status["state"],"queued")
        self.assertEqual(status["revision"],1)
        self.assertTrue(status["replay"])
        self.assertFalse(status["delivery_confirmed"])
        self.assertFalse(status["can_send"])

    def test_cross_user_signed_request_and_mac_tamper_denied(self):
        signed=self.request(1)
        self.assertFalse(self.send(0,signed)["ok"])
        modified={**self.request(0),"approved_hash":"f"*64}
        self.assertFalse(self.send(0,modified)["ok"])
        altered={**self.request(0),"sender":"iris@example.test"}
        self.assertFalse(self.send(0,altered)["ok"])
        self.assertEqual(self.signed_ok(0)["state"],"queued")

    def test_expired_signed_request_and_wrong_signed_action_denied(self):
        expired=self.request(0,issued_at=int(time.time())-90)
        self.assertFalse(self.send(0,expired)["ok"])
        invalid={**self.request(0),"op":"status"}
        self.assertFalse(self.send(0,invalid)["ok"])

    def test_revoked_crm_approval_disallows_queue_even_with_valid_mac(self):
        signed=self.request(2)
        self.db.execute("""UPDATE email_outbox
             SET approval_status='revoked' WHERE id=?""",(self.fx.eid(2),))
        self.db.commit()
        self.assertFalse(self.send(2,signed)["ok"])
        with sqlite3.connect(self.fx.fx.spec(2).queue_path) as queue:
            self.assertEqual(queue.execute(
                "SELECT count(*) FROM m664_offline_handoffs").fetchone()[0],0)

    def test_cancel_requires_crm_cancel_intent_and_is_idempotent(self):
        self.signed_ok(0)
        self.assertFalse(self.send(0,self.request(0,"cancel"))["ok"])
        self.db.execute("""UPDATE personal_email_handoff_intents
            SET state='cancel_requested' WHERE email_id=?""",(self.fx.eid(0),))
        self.db.commit()
        cancelled=self.signed_ok(0,"cancel")
        self.assertEqual(cancelled["state"],"cancelled")
        self.assertEqual(cancelled["revision"],2)
        self.assertFalse(cancelled["replay"])
        second=self.signed_ok(0,"cancel",nonce="cancel_retry_00001")
        self.assertTrue(second["replay"])
        self.assertEqual(second["revision"],2)
        status=self.signed_ok(0,"status")
        self.assertEqual(status["state"],"cancelled")
        self.assertFalse(status["delivery_confirmed"])

    def test_unknown_delivery_reconciliation_never_requeues(self):
        self.signed_ok(1)
        self.db.execute("""UPDATE personal_email_handoff_intents
            SET state='delivery_unknown' WHERE email_id=?""",(self.fx.eid(1),))
        self.db.commit()
        unknown=self.signed_ok(1,"uncertain")
        self.assertEqual(unknown["state"],"delivery_unknown")
        self.assertEqual(unknown["revision"],2)
        again=self.signed_ok(1,"status")
        self.assertEqual(again["state"],"delivery_unknown")
        self.assertFalse(again["delivery_confirmed"])
        self.assertFalse(self.send(1,self.request(1,"enqueue"))["ok"])
        self.assertFalse(self.send(1,self.request(1,"cancel"))["ok"])

    def test_fake_receipt_cannot_claim_sent_or_cross_mailbox(self):
        self.signed_ok(2)
        receipt=self.send(2,self.request(2,"status"))
        spec=self.fx.fx.spec(2)
        fake={**receipt,"delivery_confirmed":True}
        with self.assertRaises(PROTOCOL.ProtocolError):
            PROTOCOL.verify_receipt(spec,fake)
        copied={**receipt,"slot":self.fx.fx.spec(1).slot}
        with self.assertRaises(PROTOCOL.ProtocolError):
            PROTOCOL.verify_receipt(spec,copied)
        corrupt={**receipt,"mac":"0"*64}
        with self.assertRaises(PROTOCOL.ProtocolError):
            PROTOCOL.verify_receipt(spec,corrupt)
        self.assertFalse(PROTOCOL.verify_receipt(spec,receipt)["can_send"])

    def test_change_crm_handoff_after_signed_request_refused(self):
        signed=self.request(1)
        self.db.execute("""UPDATE personal_email_handoff_intents
             SET approved_content_hash=? WHERE email_id=?""",
             ("f"*64,self.fx.eid(1)))
        self.db.commit()
        self.assertFalse(self.send(1,signed)["ok"])

    def test_revocation_race_after_private_commit_quarantines_queued_job(self):
        spec=self.fx.fx.spec(0)
        signed=self.request(0)
        with sqlite3.connect(spec.queue_path,isolation_level=None) as queue:
            with patch.object(LEDGER.HANDOFF,"verify_readonly",side_effect=[
                    {"ok":True},HANDOFF.HandoffProofError("synthetic late revoke")]):
                with self.assertRaises(LEDGER.HandoffLedgerError):
                    LEDGER.handle(queue,spec,self.fx.fx.db,signed)
            state=queue.execute("""SELECT state,revision FROM
                m664_offline_handoffs WHERE email_id=?""",
                (self.fx.eid(0),)).fetchone()
            self.assertEqual(state,("cancelled",2))
        status=self.signed_ok(0,"status")
        self.assertEqual(status["state"],"cancelled")
        self.assertFalse(status["delivery_confirmed"])

    def test_no_fallback_to_physical_smtp_or_real_account(self):
        for action in ("smtp_send","sendmail","real_enroll","send_now"):
            with self.assertRaisesRegex(Exception,"prohibited"):
                self.fx.fx.fx._req(0,action=action)


if __name__=="__main__":
    unittest.main()
