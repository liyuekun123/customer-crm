"""Synthetic tests: an unapproved draft can check its original 4193 queue.

These tests never contact a real queue, alter production data or send mail.
"""
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
import email_mcp_client as EMC
import multi_sales_email_dispatch as ROUTE
import router_email as ROUTER


class SignedDraftReceiptTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.row = {
            "id": "EML-FICT-1553",
            "customer_id": "CUS-FICT",
            "mailbox_account_id": "mail_alex_fict",
            "sales_owner_user_id": "usr_alex",
            "transport_job_account_id": None,
        }

    def tearDown(self):
        self.conn.close()

    def test_signed_not_found_is_proven_absence_not_delivery_permission(self):
        with patch.object(ROUTE.STEP4, "selected", return_value=True), \
             patch.object(ROUTE.STEP4, "receipt", return_value={
                "ok":True,"found":False,"status":"not_found",
                "safe_to_auto_retry":False
             }) as signed, \
             patch.object(ROUTE.MAIL, "EmailAccountTransport",
                          side_effect=AssertionError("unsigned route forbidden")):
            result=ROUTE.job(self.conn,self.row,self.row["id"])
        self.assertEqual(result["status"],"not_found")
        self.assertFalse(result["safe_to_auto_retry"])
        signed.assert_called_once_with(self.conn,"usr_alex",self.row["id"])

    def test_an_existing_durable_task_is_never_disguised_as_absent(self):
        existing={"external_id":self.row["id"],"status":"scheduled",
                  "request_hash":"f"*64,"mode":"scheduled"}
        with patch.object(ROUTE.STEP4,"selected",return_value=True), \
             patch.object(ROUTE.STEP4,"receipt",return_value={
                 "ok":True,"found":True,"job":existing,
                 "safe_to_auto_retry":False
             }):
            self.assertEqual(ROUTE.job(self.conn,self.row,self.row["id"]),existing)

    def test_failed_signature_or_unavailable_mailbox_fails_closed(self):
        with patch.object(ROUTE.STEP4,"selected",return_value=True), \
             patch.object(ROUTE.STEP4,"receipt",
                          side_effect=ROUTE.STEP4.Step4TransportDenied(
                              "invalid signature")):
            with self.assertRaisesRegex(EMC.EmailMCPError,
                                         "Signed 4193 durable task receipt"):
                ROUTE.job(self.conn,self.row,self.row["id"])

    def test_signed_receipt_cannot_probe_a_different_message_id(self):
        with patch.object(ROUTE.STEP4,"selected",return_value=True), \
             patch.object(ROUTE.STEP4,"receipt",
                          side_effect=AssertionError("should not query")):
            with self.assertRaisesRegex(EMC.EmailMCPError,
                                         "immutable CRM email ID"):
                ROUTE.job(self.conn,self.row,"EML-OTHER")

    def test_ambiguous_signed_response_cannot_be_trusted(self):
        with patch.object(ROUTE.STEP4,"selected",return_value=True), \
             patch.object(ROUTE.STEP4,"receipt",
                          return_value={"ok":True,"found":False,
                                        "status":"temporarily_unavailable"}):
            with self.assertRaisesRegex(EMC.EmailMCPError,
                                         "Ambiguous signed"):
                ROUTE.job(self.conn,self.row,self.row["id"])

    def test_4180_refresh_route_passes_signed_not_found_to_draft_policy(self):
        captured=[]
        def fake_refresh(c,email_id,expected,status):
            captured.append((email_id,expected,status))
            return {"updated":True,"status":"awaiting_approval",
                    "sent":False,"scheduled":False}
        with patch.object(ROUTER.SALES_EMAIL_DISPATCH,"job_by_email_id",
                          return_value={"ok":False,"status":"not_found",
                                        "safe_to_auto_retry":False}), \
             patch.object(ROUTER,"get_conn",
                          side_effect=lambda:sqlite3.connect(":memory:")), \
             patch.object(ROUTER.AQ04G,"refresh",side_effect=fake_refresh):
            result=ROUTER.refresh_local_first_touch_time(
                self.row["id"],ROUTER.EmailDispatchIn(
                    expected_content_hash="a"*64))
        self.assertEqual(captured,[(self.row["id"],"a"*64,"not_found")])
        self.assertFalse(result["sent"])
        self.assertFalse(result["scheduled"])

    def test_4180_refresh_route_fails_closed_when_signed_receipt_unavailable(self):
        with patch.object(ROUTER.SALES_EMAIL_DISPATCH,"job_by_email_id",
                          side_effect=EMC.EmailMCPError("signed 4193 unavailable")), \
             patch.object(ROUTER.AQ04G,"refresh",
                          side_effect=AssertionError("must not mutate")):
            with self.assertRaises(HTTPException) as ctx:
                ROUTER.refresh_local_first_touch_time(
                    self.row["id"],ROUTER.EmailDispatchIn(
                        expected_content_hash="a"*64))
        self.assertEqual(ctx.exception.status_code,503)

    def test_4180_refresh_route_blocks_any_existing_signed_remote_job(self):
        with patch.object(ROUTER.SALES_EMAIL_DISPATCH,"job_by_email_id",
                          return_value={"ok":True,"status":"scheduled",
                                        "external_id":self.row["id"]}), \
             patch.object(ROUTER,"get_conn",
                          side_effect=lambda:sqlite3.connect(":memory:")), \
             patch.object(ROUTER.AQ04G,"refresh",
                          side_effect=ValueError("远端已有任务")):
            with self.assertRaises(HTTPException) as ctx:
                ROUTER.refresh_local_first_touch_time(
                    self.row["id"],ROUTER.EmailDispatchIn(
                        expected_content_hash="a"*64))
        self.assertEqual(ctx.exception.status_code,409)

    def test_owner_approval_ui_checks_actual_refresh_response_contract(self):
        root=Path(__file__).resolve().parent.parent
        js=(root/"web/app.js").read_text(encoding="utf-8")
        html=(root/"web/index.html").read_text(encoding="utf-8")
        self.assertIn("updated.sent!==false || updated.scheduled!==false",js)
        self.assertNotIn("updated.email_sent!==false || updated.remote_queued!==false",js)
        self.assertIn('src="/app.js?v=342"',html)

if __name__ == "__main__":
    unittest.main()
