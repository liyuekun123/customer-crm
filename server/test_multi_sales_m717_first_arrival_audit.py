"""M717: no real inbound mail; signed MockTransport plus synthetic SQLite."""
from __future__ import annotations

import json
import sqlite3
import unittest

import multi_sales_first_arrival_audit_m717 as AUDIT
import test_multi_sales_m716_signed_legacy_business_e2e as BASE


class FirstNaturalArrivalAuditTests(unittest.TestCase):
    def setUp(self):
        source=BASE.SignedLegacyInboundBusinessTests(
            "test_verified_legacy_reply_is_signed_applied_once_without_outbox_backfill")
        source.setUp()
        self.addCleanup(source.doCleanups)
        self.f=source
        self.baselines={
            "mail_b":{
                "replies":{"uidvalidity":"gen-b","last_uid":10},
                "bounces":{"uidvalidity":"gen-b","last_uid":10},
            },
        }

    def audit(self):
        with self.f.data.conn() as conn:
            return AUDIT.audit(
                conn,accounts={"Alex":"mail_b"},baselines=self.baselines,
                key_file=self.f.signed.pin)

    def stream(self,stream):
        return self.audit()["accounts"]["Alex"]["streams"][stream]

    def test_empty_initial_scan_has_no_fake_real_customer_success(self):
        audit=self.audit()
        self.assertTrue(audit["healthy"],audit)
        self.assertFalse(audit["first_arrival_observed"])
        self.assertEqual(audit["acceptance_status"],"awaiting_natural_arrival")
        self.assertEqual(self.stream("replies")["new_receipts"],0)

    def test_signed_historical_reply_is_reconciled_to_own_business_event(self):
        reply=self.f.data.source.reply("b",uid="11",message="fictional-incoming")
        run=self.f.run_scan([reply])
        self.assertEqual(run["applied"],1,run)
        audit=self.audit()
        self.assertTrue(audit["healthy"],audit)
        self.assertTrue(audit["first_arrival_observed"])
        self.assertEqual(audit["acceptance_status"],"new_uid_receipts_reconciled")
        self.assertEqual(self.stream("replies")["categories"],
                         {"signed_attributed_event":1})
        self.assertEqual(self.stream("replies")["review_without_receipt"],0)
        self.assertEqual(self.stream("replies")["business_without_receipt"],0)
        self.assertFalse(self.stream("replies")["receipt_limit_hit"])

    def test_signed_permanent_bounce_has_account_specific_business_receipt(self):
        bounce={"uid":"11","kind":"bounce","bounces":[{
            "original_message_id":"<out-b@lanjing.test>",
            "recipient":"bbuyer@example.test",
            "original_recipient_confirmed":True,"action":"failed",
            "status_code":"5.1.1","diagnostic":"550 synthetic user unknown",
            "bounced_at":"2026-11-04 10:00:00",
        }]}
        result=self.f.run_scan([bounce],stream="bounces")
        self.assertEqual(result["applied"],1,result)
        state=self.stream("bounces")
        self.assertEqual(state["categories"],{"signed_attributed_event":1})
        self.assertEqual(state["business_without_receipt"],0)

    def test_signed_missing_legacy_owner_generates_proven_review_not_customer_effect(self):
        with self.f.data.conn() as conn:
            conn.execute("UPDATE email_outbox SET sales_owner_user_id=NULL WHERE id='E-b'")
            conn.commit()
        item=self.f.data.source.reply("b",uid="11",message="fictional unknown-owner")
        self.assertEqual(self.f.run_scan([item])["quarantined"],1)
        audit=self.audit()
        self.assertTrue(audit["healthy"],audit)
        self.assertEqual(self.stream("replies")["categories"],
                         {"signed_owner_review":1})
        self.assertEqual(self.stream("replies")["uid_only_samples"][0]["review_reason"],
                         "original_sender_mailbox_mismatch")

    def test_ignored_cross_stream_receipt_is_unknown_not_automatically_a_defect(self):
        result=self.f.run_scan([{"uid":"11","kind":"ignored"}])
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["ignored"],1)
        state=self.stream("replies")
        self.assertEqual(state["categories"],{"ignored_or_duplicate_unproven":1})
        self.assertTrue(self.audit()["healthy"])

    def test_wrong_business_attribution_is_reported(self):
        self.f.run_scan([self.f.data.source.reply("b",uid="11",message="fictional")])
        with self.f.data.conn() as conn:
            conn.execute(
                """UPDATE activity_attribution SET channel_account_id='mail_c'
                   WHERE channel_account_id='mail_b'""")
            conn.commit()
        report=self.audit()
        self.assertFalse(report["healthy"])
        self.assertIn("Alex_replies_event_attribution_conflict",report["findings"])

    def test_review_without_corresponding_receipt_is_reported(self):
        with self.f.data.conn() as conn:
            conn.execute("UPDATE email_outbox SET sales_owner_user_id=NULL WHERE id='E-b'")
            conn.commit()
        self.f.run_scan([self.f.data.source.reply("b",uid="11",message="fake")])
        with self.f.data.conn() as conn:
            conn.execute("DELETE FROM email_account_message_receipts "
                         "WHERE account_id='mail_b' AND stream='replies'")
            conn.commit()
        report=self.audit()
        self.assertIn("Alex_replies_review_missing_uid_receipt",report["findings"])
        self.assertEqual(self.stream("replies")["review_without_receipt"],1)

    def test_business_without_uid_receipt_is_reported(self):
        self.f.run_scan([self.f.data.source.reply("b",uid="11",message="fake")])
        with self.f.data.conn() as conn:
            conn.execute("DELETE FROM email_account_message_receipts "
                         "WHERE account_id='mail_b' AND stream='replies'")
            conn.commit()
        report=self.audit()
        self.assertIn("Alex_replies_business_missing_uid_receipt",report["findings"])
        self.assertEqual(self.stream("replies")["business_without_receipt"],1)

    def test_same_business_event_claimed_by_second_mailbox_is_detected(self):
        self.f.run_scan([self.f.data.source.reply("b",uid="11",message="fictional")])
        with self.f.data.conn() as conn:
            event=conn.execute(
                "SELECT event_id FROM email_account_message_receipts "
                "WHERE account_id='mail_b'").fetchone()[0]
            conn.execute(
                """INSERT INTO email_account_message_receipts(
                   account_id,stream,folder,uidvalidity,uid,event_id)
                   VALUES('mail_c','replies','INBOX','gen-c',12,?)""",
                (event,))
            conn.commit()
        self.assertIn("Alex_replies_cross_account_event_id",self.audit()["findings"])

    def test_bad_baseline_rejected_not_silently_ignored(self):
        self.baselines["mail_b"]["replies"]["uidvalidity"]="wrong-generation"
        self.assertIn("Alex_replies_cursor_baseline_conflict",self.audit()["findings"])
        self.baselines["mail_b"]["replies"]["last_uid"]=-1
        with self.assertRaises(ValueError):
            self.audit()

    def test_signed_proof_forged_in_review_is_detected(self):
        with self.f.data.conn() as conn:
            conn.execute("UPDATE email_outbox SET sales_owner_user_id=NULL WHERE id='E-b'")
            conn.commit()
        self.f.run_scan([self.f.data.source.reply("b",uid="11",message="fictional")])
        with self.f.data.conn() as conn:
            evidence=json.loads(conn.execute(
                "SELECT evidence_json FROM email_account_inbound_review").fetchone()[0])
            evidence["_imap_receipt_proof"]["key_id"]="wrong-pinned-key"
            conn.execute("UPDATE email_account_inbound_review SET evidence_json=?",
                         (json.dumps(evidence),))
            conn.commit()
        self.assertIn("Alex_replies_review_missing_signed_proof",self.audit()["findings"])

    def test_unavailable_pinned_public_policy_reports_anomaly_without_ingesting(self):
        original=self.f.signed.pin.read_text()
        self.f.signed.pin.write_text("{not valid json")
        report=self.audit()
        self.assertFalse(report["healthy"])
        self.assertIn("Alex_mandatory_pin_missing",report["findings"])
        self.f.signed.pin.write_text(original)
        self.assertTrue(self.audit()["healthy"])


if __name__=="__main__":unittest.main()
