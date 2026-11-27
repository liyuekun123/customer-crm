"""Synthetic signed-quarantine replay; no live mail, provider or production DB."""
from __future__ import annotations

import json
import os
import sqlite3
import unittest
from unittest.mock import patch

import multi_sales_signed_review_recovery as RECOVER
import multi_sales_first_arrival_audit_m717 as AUDIT
import multi_sales_legacy_ai_guard_m706 as AI_GUARD
import test_multi_sales_m716_signed_legacy_business_e2e as BASE
from fastapi import HTTPException


class SignedReviewRecoveryTests(unittest.TestCase):
    def setUp(self):
        source=BASE.SignedLegacyInboundBusinessTests(
            "test_verified_legacy_reply_is_signed_applied_once_without_outbox_backfill")
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.f=source
        # Make the first signed IMAP arrival unresolvable by its independent
        # physical queue. Restoring the exact queue proves replay can recover
        # an *already* quarantined UID without a second IMAP fetch.
        with sqlite3.connect(self.f.physical) as queue:
            queue.execute("UPDATE outbox SET request_hash='temporarily-wrong'")
        outcome=self.f.run_scan([
            self.f.data.source.reply("b",uid="11",message="fixture-reply")
        ])
        with sqlite3.connect(self.f.physical) as queue:
            queue.execute("UPDATE outbox SET request_hash='legacy-request-hash'")
        self.assertEqual(outcome["quarantined"],1,outcome)
        self.assertEqual(outcome["applied"],0,outcome)
        with self.f.data.conn() as conn:
            conn.execute(
                """UPDATE mailbox_transport_profiles
                   SET transport_key='http://127.0.0.1:4193'
                   WHERE mailbox_account_id='mail_b'""")
            conn.commit()
        retirement=patch.dict(os.environ,{"CRM_4192_RETIRED":"1"})
        retirement.start()
        self.addCleanup(retirement.stop)

    def recover(self,**kwargs):
        options=dict(account_id="mail_b",owner_user_id="usr_b",
                     folder="INBOX",uidvalidity="gen-b",uid=11,
                     expected_customer_id="C-b",expected_outbox_id="E-b",
                     expected_sender="bbuyer@example.test")
        options.update(kwargs)
        with self.f.data.conn() as conn:
            return RECOVER.recover(conn,**options)

    def test_signed_quarantine_replays_canonical_reply_once_and_preserves_review(self):
        first=self.recover()
        self.assertTrue(first["recovered"],first)
        second=self.recover()
        self.assertTrue(second["duplicate"],second)
        self.assertEqual(second["event_id"],first["event_id"])
        with self.f.data.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_inbound").fetchone()[0],1)
            self.assertEqual(conn.execute(
                "SELECT status FROM customers WHERE id='C-b'").fetchone()[0],
                "已回复")
            review=conn.execute(
                "SELECT status,linked_customer_id,reason,evidence_json "
                "FROM email_account_inbound_review").fetchone()
            self.assertEqual((review[0],review[1],review[2]),
                             ("recovered","C-b","original_sender_mailbox_mismatch"))
            self.assertIn("_imap_receipt_proof",json.loads(review[3]))
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_account_inbound_review_actions "
                "WHERE action='recover_signed_legacy_reply'").fetchone()[0],1)
            self.assertIsNone(conn.execute(
                "SELECT mailbox_account_id FROM email_outbox WHERE id='E-b'"
            ).fetchone()[0])
            audit=AUDIT.audit(
                conn,accounts={"Alex":"mail_b"},
                baselines={"mail_b":{
                    "replies":{"uidvalidity":"gen-b","last_uid":10},
                    "bounces":{"uidvalidity":"gen-b","last_uid":10},
                }},key_file=self.f.signed.pin)
            self.assertTrue(audit["healthy"],audit)

    def test_wrong_customer_cannot_replay_or_change_receipt(self):
        with self.assertRaises(RECOVER.RecoveryRefused):
            self.recover(expected_customer_id="C-c")
        with self.f.data.conn() as conn:
            self.assertIsNone(conn.execute(
                "SELECT event_id FROM email_account_message_receipts "
                "WHERE account_id='mail_b' AND stream='replies'").fetchone()[0])
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM email_inbound").fetchone()[0],0)

    def test_recovered_legacy_thread_is_ai_authorized_only_while_proven(self):
        recovered=self.recover()
        with self.f.data.conn() as conn:
            conn.execute("UPDATE channel_accounts SET enabled=1 WHERE id='mail_b'")
            conn.commit()
            found=AI_GUARD.authorized_inbound(
                conn,"usr_b",recovered["inbound_id"])
            self.assertEqual(found["outbox_id"],"E-b")
            self.assertEqual(found["mailbox_account_id"],"mail_b")
            self.assertEqual(
                AI_GUARD.require_no_active_reply(
                    conn,found,"usr_b",action="analyze"),set())
            with patch.dict(os.environ,{"CRM_4192_RETIRED":"0"}):
                with self.assertRaises(HTTPException):
                    AI_GUARD.authorized_inbound(
                        conn,"usr_b",recovered["inbound_id"])

    def test_tampered_stored_signature_proof_rejected(self):
        with self.f.data.conn() as conn:
            evidence=json.loads(conn.execute(
                "SELECT evidence_json FROM email_account_inbound_review").fetchone()[0])
            evidence["_imap_receipt_proof"]["key_id"]="fake-key"
            conn.execute("UPDATE email_account_inbound_review SET evidence_json=?",
                         (json.dumps(evidence),))
            conn.commit()
        with self.assertRaises(RECOVER.RecoveryRefused):
            self.recover()

    def test_retirement_or_physical_queue_proof_required(self):
        with patch.dict(os.environ,{"CRM_4192_RETIRED":"0"}):
            with self.assertRaises(RECOVER.RecoveryRefused):
                self.recover()
        with sqlite3.connect(self.f.physical) as queue:
            queue.execute("UPDATE outbox SET request_hash='not-the-sent-mail'")
        with self.assertRaises(RECOVER.RecoveryRefused):
            self.recover()


if __name__=="__main__":
    unittest.main()
