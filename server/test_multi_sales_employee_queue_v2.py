"""Fake employee v2 durable queue contract; no SMTP, internet or live DB."""
from __future__ import annotations
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_employee_queue_v2 as Q
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
from test_multi_sales_generic_dispatch_proof_m699 import GenericEmployeeProofTests


class EmployeePrivateQueueV2Tests(unittest.TestCase):
    def setUp(self):
        fx=GenericEmployeeProofTests(
            "test_real_approval_proof_accepts_two_employee_identities_same_policy")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        self.fx=fx
        self.c=fx.c
        self.identity=CONTROL.Identity(fx.owner,fx.mailbox,fx.sender,fx.endpoint)
        self.tmp=tempfile.TemporaryDirectory(prefix="synthetic_lanjing_employee_v2_")
        self.addCleanup(self.tmp.cleanup)
        slot=HUB._slot(fx.mailbox,fx.sender)
        root=Path(self.tmp.name)/RUNTIME.ROOT_NAME
        root.mkdir(mode=0o700)
        folder=root/slot
        folder.mkdir(mode=0o700)
        self.queue=folder/RUNTIME.QUEUE_FILE
        self.patch=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.assertEqual(Q.initialize_empty_v2(self.identity,self.queue,synthetic=True)
                         ["queue_schema_version"],2)
        self.payload=fx.request
        self.id=fx.data["id"]

    def approved(self,*,with_intent=True):
        if with_intent:
            self.c.execute("""INSERT OR IGNORE INTO personal_email_handoff_intents(
                email_id,sales_owner_user_id,mailbox_account_id,
                approved_content_hash,send_at_beijing,state,created_at,changed_at)
                VALUES(?,?,?,?,?,'in_flight','2035-11-14 09:00:00','2035-11-14 09:00:00')""",
                (self.id,self.identity.owner_user_id,self.identity.mailbox_account_id,
                 self.payload["request_hash"],self.payload["send_at_beijing"]))
            self.c.commit()
        data=CONTROL.envelope(self.identity,"enqueue",self.id,self.payload)
        body=CONTROL.canonical(data,self.identity)
        route=CONTROL.target(self.identity,"enqueue",self.id)
        root=b"synthetic-unique-control-signing-root-key-12345678"
        headers=CONTROL.signed_headers(self.identity,"POST",route,
                   self.identity.owner_user_id,body,root,timestamp=1800000000)
        verified=CONTROL.verify(self.identity,"POST",route,headers,body,
                                root,now=1800000000)
        if with_intent:
            self.assertFalse(CONTROL.authorize_current(self.c,self.identity,verified)
                             ["allowed_to_send"])
        return verified

    def test_queue_initializes_private_and_no_legacy_replacement(self):
        self.assertEqual(Q.inspect(self.identity,self.queue)["queue_counts"],{})
        with self.assertRaisesRegex(Q.QueueRefused,"Existing account"):
            Q.initialize_empty_v2(self.identity,self.queue,synthetic=True)
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaisesRegex(Q.QueueRefused,"commissioning"):
                Q.initialize_empty_v2(self.identity,self.queue,synthetic=True)

    def test_once_enqueued_durable_schedule_and_exact_idempotency(self):
        verified=self.approved()
        a=Q.enqueue(self.identity,self.queue,verified)
        self.assertEqual(a["status"],"scheduled")
        self.assertEqual(a["mode"],"scheduled")
        self.assertFalse(a["durable_replay"])
        b=Q.enqueue(self.identity,self.queue,verified)
        self.assertTrue(b["durable_replay"])
        self.assertEqual(a["msgid"],b["msgid"])
        self.assertEqual(Q.receipt(self.identity,self.queue,self.id)["request_hash"],
                         self.payload["request_hash"])
        with sqlite3.connect(self.queue) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM outbox").fetchone()[0],1)
            self.assertEqual(c.execute("SELECT attempt_count FROM outbox").fetchone()[0],0)

    def test_claim_once_and_smtp_timeout_never_auto_retry(self):
        Q.enqueue(self.identity,self.queue,self.approved())
        self.assertIsNone(Q.claim_due(self.identity,self.queue,now="2035-11-14 09:00:00"))
        claim=Q.claim_due(self.identity,self.queue,now="2035-11-15 10:00:00")
        self.assertEqual(claim["status"],"sending")
        self.assertEqual(claim["attempt_count"],1)
        self.assertEqual(claim["smtp_message_id"],claim["msgid"])
        self.assertIsNone(Q.claim_due(self.identity,self.queue,now="2035-11-15 10:00:00"))
        uncertain=Q.finalize(self.identity,self.queue,self.id,accepted=False)
        self.assertEqual(uncertain["status"],"delivery_unknown")
        self.assertFalse(uncertain["safe_to_auto_retry"])
        self.assertEqual(Q.quarantine_interrupted(self.identity,self.queue)["quarantined"],0)
        self.assertIsNone(Q.claim_due(self.identity,self.queue,now="2035-11-17 10:00:00"))
        with self.assertRaisesRegex(Q.QueueRefused,"Immutable"):
            wrong=dict(self.payload,subject="tampered later")
            Q.enqueue(self.identity,self.queue,dict(self.approved(),payload=wrong))

    def test_scheduler_never_claims_immediate_and_only_signed_target_may_claim(self):
        # Independent SMTP's periodic task and synchronous immediate route
        # must not race for one immediate job even when both are awake.
        verified=self.approved(with_intent=False)
        immediate={**verified,"operation":"immediate",
                   "payload":{**verified["payload"],"send_at_beijing":""}}
        queued=Q.enqueue(self.identity,self.queue,immediate)
        self.assertEqual(queued["mode"],"immediate")
        self.assertIsNone(Q.claim_due(self.identity,self.queue,
                                    now="2040-01-01 10:00:00"))
        self.assertIsNone(Q.claim_due(self.identity,self.queue,
                                    now="2040-01-01 10:00:00",
                                    email_id=self.id))
        with self.assertRaisesRegex(Q.QueueRefused,"specific external ID"):
            Q.claim_due(self.identity,self.queue,mode="immediate",
                        now="2040-01-01 10:00:00")
        claimed=Q.claim_due(self.identity,self.queue,
                            now="2040-01-01 10:00:00",
                            email_id=self.id,mode="immediate")
        self.assertEqual(claimed["status"],"sending")
        self.assertEqual(claimed["mode"],"immediate")
        self.assertEqual(claimed["attempt_count"],1)
        self.assertIsNone(Q.claim_due(self.identity,self.queue,
                                    now="2040-01-01 10:00:00",
                                    email_id=self.id,mode="immediate"))

    def test_positive_fake_smtp_acceptance_receipt(self):
        Q.enqueue(self.identity,self.queue,self.approved())
        Q.claim_due(self.identity,self.queue,now="2035-11-15 09:05:00")
        result=Q.finalize(self.identity,self.queue,self.id,accepted=True)
        self.assertEqual(result["status"],"sent")
        self.assertTrue(result["sent_at"])
        self.assertEqual(result["smtp_message_id"],result["msgid"])
        self.assertIsNone(Q.claim_due(self.identity,self.queue,now="2035-11-17 10:00:00"))
        with self.assertRaises(Q.QueueRefused):
            Q.finalize(self.identity,self.queue,self.id,accepted=True)

    def test_crash_after_claim_marks_delivery_unknown_without_resending(self):
        Q.enqueue(self.identity,self.queue,self.approved())
        Q.claim_due(self.identity,self.queue,now="2035-11-15 09:05:00")
        out=Q.quarantine_interrupted(self.identity,self.queue)
        self.assertEqual(out,{"quarantined":1,"safe_to_auto_retry":False})
        self.assertEqual(Q.receipt(self.identity,self.queue,self.id)["status"],
                         "delivery_unknown")
        self.assertIsNone(Q.claim_due(self.identity,self.queue,now="2036-01-01 00:00:00"))

    def test_signed_cancel_before_claim_and_wrong_id_rejected(self):
        Q.enqueue(self.identity,self.queue,self.approved())
        prior=Q.receipt(self.identity,self.queue,self.id)
        payload={"external_id":self.id,"request_hash":prior["request_hash"],
                 "remote_msgid":prior["msgid"]}
        data={"operation":"cancel","email_id":self.id,
              "actor":self.identity.owner_user_id,
              "identity":self.identity,"payload":payload}
        with self.assertRaises(Q.QueueRefused):
            Q.cancel(self.identity,self.queue,dict(data,payload=dict(payload,remote_msgid="fake")))
        done=Q.cancel(self.identity,self.queue,data)
        self.assertEqual(done["status"],"cancelled")
        self.assertTrue(Q.cancel(self.identity,self.queue,data)["idempotent_cancel"])
        self.assertIsNone(Q.claim_due(self.identity,self.queue,now="2036-01-01 00:00:00"))

    def test_cancel_after_sending_is_not_reported_cancelled(self):
        Q.enqueue(self.identity,self.queue,self.approved())
        prior=Q.receipt(self.identity,self.queue,self.id)
        Q.claim_due(self.identity,self.queue,now="2035-11-15 09:05:00")
        data={"operation":"cancel","email_id":self.id,
              "actor":self.identity.owner_user_id,
              "identity":self.identity,
              "payload":{"external_id":self.id,
                         "request_hash":prior["request_hash"],
                         "remote_msgid":prior["msgid"]}}
        with self.assertRaisesRegex(Q.QueueRefused,"Cannot cancel"):
            Q.cancel(self.identity,self.queue,data)
        self.assertEqual(Q.receipt(self.identity,self.queue,self.id)["status"],
                         "sending")

    def test_other_employee_cannot_open_private_queue(self):
        foreign=CONTROL.Identity("usr_other","mail_other",
                                 "other@lanjingchemical.com",
                                 "http://127.0.0.1:4201")
        with self.assertRaises(Q.QueueRefused):
            Q.inspect(foreign,self.queue)

    def test_concurrent_due_claims_allow_exactly_one_smtp_attempt(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        Q.enqueue(self.identity,self.queue,self.approved())
        barrier=Barrier(2)
        def claim(_):
            barrier.wait(timeout=4)
            return Q.claim_due(self.identity,self.queue,
                               now="2035-11-15 09:02:00")
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims=list(pool.map(claim,[1,2]))
        self.assertEqual(sum(v is not None for v in claims),1)
        self.assertEqual(Q.receipt(self.identity,self.queue,self.id)["status"],
                         "sending")
        with sqlite3.connect(self.queue) as c:
            self.assertEqual(c.execute(
                "SELECT attempt_count FROM outbox WHERE external_id=?",
                (self.id,)).fetchone()[0],1)

    def test_schema_v1_disabled_queue_rejected(self):
        # Version 2 CHECK constraints forbid changing back to v1; rebuild
        # a synthetic old-style metadata table to test read-side rejection.
        with sqlite3.connect(self.queue) as c:
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("""UPDATE m673_queue_identity
                    SET dispatch_enabled=0,schema_version=1""")
            c.rollback()
            c.execute("DROP TABLE m673_queue_identity")
            c.execute("""CREATE TABLE m673_queue_identity(
                slot TEXT,account_id TEXT,owner_user_id TEXT,sender TEXT,
                dispatch_enabled INTEGER CHECK(dispatch_enabled=0),
                schema_version INTEGER CHECK(schema_version=1))""")
            c.execute("INSERT INTO m673_queue_identity VALUES(?,?,?,?,0,1)",
                (HUB._slot(self.identity.mailbox_account_id,self.identity.sender),
                 self.identity.mailbox_account_id,
                 self.identity.owner_user_id,self.identity.sender))
        with self.assertRaisesRegex(Q.QueueRefused,"not commissioned"):
            Q.inspect(self.identity,self.queue)


if __name__=="__main__":
    unittest.main()
