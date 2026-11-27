"""Synthetic owner evidence tests: no actual Hostinger/SMTP access."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import email_provider_delivery_reconcile as R


class ProviderDeliveryReconcileTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"queue.db"
        self.diag=Path(self.tmp.name)/"smtp_delivery_diagnostics.jsonl"
        self.c=sqlite3.connect(":memory:")
        self.c.row_factory=sqlite3.Row
        self.addCleanup(self.c.close)
        self.c.executescript("""
          CREATE TABLE email_outbox(
              id TEXT PRIMARY KEY,status TEXT,approval_status TEXT,
              approved_at TEXT,sent_at TEXT,smtp_message_id TEXT,
              crm_event_id TEXT,approved_content_hash TEXT,content_hash TEXT,
              mailbox_account_id TEXT,sales_owner_user_id TEXT,
              transport_job_account_id TEXT,smtp_status TEXT,
              to_addr TEXT,cc TEXT,email_mcp_msgid TEXT,send_at_beijing TEXT,
              ai_metadata_json TEXT,delivery_status TEXT,archive_status TEXT,
              needs_attention INTEGER,error TEXT,updated_at TEXT);
          CREATE TABLE personal_email_handoff_intents(
              email_id TEXT,state TEXT,remote_msgid TEXT,
              approved_content_hash TEXT,mailbox_account_id TEXT);
          CREATE TABLE events(id TEXT,message_id TEXT);
        """)
        self.mid="<synthetic-unique-message@test.invalid>"
        self.c.execute("""
          INSERT INTO email_outbox VALUES
          ('EML-SYN','delivery_unconfirmed','approved','2026-11-24 13:20',
           NULL,NULL,NULL,'hash123','hash123','mail_alex_lanjing',
           'usr_alex','mail_alex_lanjing','delivery_unknown',
           'buyer@test.invalid','',?,'2026-11-24 16:00','{}',
           'delivery_unconfirmed',NULL,1,'smtp_result_ambiguous','2026-11-24')
        """,(self.mid,))
        self.c.execute(
          "INSERT INTO personal_email_handoff_intents VALUES(?,?,?,?,?)",
          ("EML-SYN","delivery_unknown",self.mid,"hash123","mail_alex_lanjing"))
        with sqlite3.connect(self.path) as q:
            q.execute("""CREATE TABLE outbox(
              external_id TEXT,account_slot TEXT,mailbox_account_id TEXT,
              owner_user_id TEXT,sender TEXT,request_hash TEXT,status TEXT,
              send_at_cst TEXT,msgid TEXT,smtp_message_id TEXT,to_addr TEXT,
              cc TEXT,last_attempt_at TEXT,attempt_count INTEGER,error TEXT,
              updated_at TEXT,sent_at TEXT,smtp_status TEXT)""")
            q.execute("INSERT INTO outbox VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  ("EML-SYN","slot","mail_alex_lanjing","usr_alex",
                   "alex@lanjingchemical.com","hash123","delivery_unknown",
                   "2026-11-24 16:00:00",self.mid,self.mid,"buyer@test.invalid",
                   "","2026-11-24 16:00:09",1,"smtp_result_ambiguous",
                   "2026-11-24 16:00:23",None,"delivery_unknown"))
        self.diag.write_text(json.dumps({
            "email_id":"EML-SYN","status":"smtp_result_ambiguous",
            "smtp_stage":"waiting_final_reply","exception_class":"SMTPServerDisconnected",
            "smtp_last_reply_code":354,"safe_to_auto_retry":False,
            "smtp_stage_trace":[{"stage":"data_upload_started"},
                                {"stage":"waiting_final_reply"}],
        })+"\n")
        self.evidence=dict(
            queue_path=self.path,diagnostic_path=self.diag,email_id="EML-SYN",
            provider="Hostinger",provider_result="delivered",
            sender="alex@lanjingchemical.com",recipient="buyer@test.invalid",
            delivered_at_beijing="2026-11-24 16:00:23",
            screenshot_sha256="a"*64,owner_attested=True,
        )

    def test_dry_run_has_no_changes_and_no_smtp_or_timeline(self):
        with patch.object(R.RESULTS,"_ensure_outbound_event") as event:
            r=R.reconcile(self.c,**self.evidence)
        self.assertEqual(r["proposed_status"],"sent")
        self.assertFalse(r["smtp_final_ack_observed"])
        event.assert_not_called()
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox").fetchone()[0],"delivery_unconfirmed")

    def test_owner_delivery_corrects_business_status_without_rewriting_4193(self):
        audit=[]
        with patch.object(R.RESULTS,"_ensure_outbound_event",
                          return_value={"event_id":"EVT-SYN"}) as event,\
             patch.object(R.SV,"log_change",side_effect=lambda *a,**k:audit.append(k)):
            result=R.reconcile(self.c,**{**self.evidence,"dry_run":False})
            self.c.commit()
        self.assertTrue(result["changed"])
        self.assertEqual(result["original_smtp_status"],"delivery_unknown")
        value=dict(self.c.execute("SELECT * FROM email_outbox").fetchone())
        self.assertEqual(value["status"],"sent")
        self.assertEqual(value["smtp_status"],"delivery_unknown")
        self.assertEqual(value["delivery_status"],"provider_delivered_correlated")
        self.assertEqual(value["sent_at"],"2026-11-24 16:00:23")
        self.assertEqual(value["smtp_message_id"],self.mid)
        self.assertIsNone(value["archive_status"] if False else None)
        self.assertEqual(value["archive_status"],"unverified")
        self.assertEqual(value["crm_event_id"],"EVT-SYN")
        meta=json.loads(value["ai_metadata_json"])["provider_delivery_reconciliation"]
        self.assertFalse(meta["smtp_final_250_observed"])
        self.assertFalse(meta["exact_provider_message_id_visible"])
        self.assertTrue(meta["original_4193_queue_unchanged"])
        self.assertEqual(len(audit),2)
        with sqlite3.connect(self.path) as q:
            self.assertEqual(q.execute("SELECT status FROM outbox").fetchone()[0],
                             "delivery_unknown")
        with patch.object(R.RESULTS,"_ensure_outbound_event") as event2:
            repeat=R.reconcile(self.c,**{**self.evidence,"dry_run":False})
            self.assertFalse(repeat["changed"])
            event2.assert_not_called()

    def test_unrelated_ambiguous_email_or_sender_refused(self):
        for patch_field in (
            {"recipient":"sales@test.invalid"},
            {"delivered_at_beijing":"2026-11-24 17:35:10"},
            {"owner_attested":False},
            {"provider_result":"deferred"},
            {"screenshot_sha256":"bad"},
        ):
            with self.subTest(patch_field=patch_field):
                with self.assertRaises(R.DeliveryEvidenceRefused):
                    R.reconcile(self.c,**{**self.evidence,**patch_field})
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox").fetchone()[0],"delivery_unconfirmed")

    def test_second_same_recipient_4193_job_blocks_correlation(self):
        with sqlite3.connect(self.path) as q:
            q.execute("""INSERT INTO outbox(
                external_id,sender,to_addr,last_attempt_at)
                VALUES('EML-SYN-OTHER','alex@lanjingchemical.com',
                       'buyer@test.invalid','2026-11-24 16:00:20')""")
        with self.assertRaisesRegex(R.DeliveryEvidenceRefused,
                                    "Other SMTP attempt"):
            R.reconcile(self.c,**self.evidence)

    def test_missing_diagnostic_blocks_success(self):
        self.diag.write_text("")
        with self.assertRaisesRegex(R.DeliveryEvidenceRefused,"diagnostic"):
            R.reconcile(self.c,**self.evidence)


if __name__=="__main__":
    unittest.main()
