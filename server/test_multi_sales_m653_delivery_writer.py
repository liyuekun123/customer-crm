"""M6-53 full signed 4193 receipt -> one 4180 atomic SQL state writer.

Only fictional databases and mock HTTP transport, never real SMTP/CRM sends.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import unittest
from unittest.mock import patch

from fastapi import HTTPException
import httpx

import iris_email_bridge as IRIS
import multi_sales_personal_cancel_m647 as CANCEL_AUTH
import multi_sales_personal_delivery_writer_m653 as DELIVERY
from test_multi_sales_m652_signed_enqueue import (
    RealRouteSeparateFictionalLedgers,RECEIPT_KEY)

CANCEL_KEY=hashlib.sha256(b"m653-fictitious-cancel-secret").digest()

class PersonalDeliveryTwoLedgerTests(unittest.TestCase):
    def setUp(self):
        inner=RealRouteSeparateFictionalLedgers(
            "test_success_one_remote_job_and_repeat_never_posts_again")
        inner.setUp()
        self.addCleanup(inner.doCleanups)
        self.inner=inner
        self.db=inner.db
        self.uid=inner.uid
        self.email_id=inner.id
        inner.queue.conn.execute("ALTER TABLE outgoing ADD COLUMN smtp_message_id TEXT")
        inner.queue.conn.execute("ALTER TABLE outgoing ADD COLUMN sent_at TEXT")
        inner.queue.conn.execute("ALTER TABLE outgoing ADD COLUMN smtp_status TEXT")
        inner.queue.conn.execute("ALTER TABLE outgoing ADD COLUMN archive_status TEXT")
        inner.queue.conn.commit()
        self.cancel_calls=0
        def cancelled(msgid):
            self.cancel_calls+=1
            return inner.queue.cancel(msgid)
        IRIS.SOURCE.SVC.schedule_cancel_result=cancelled
        p1=patch.object(CANCEL_AUTH,"keychain_key",return_value=CANCEL_KEY)
        p2=patch.dict(os.environ,{"CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED":"1"})
        p1.start();p2.start()
        self.addCleanup(p1.stop);self.addCleanup(p2.stop)
        inner.prepare()
        result=inner.dispatch()
        self.assertEqual(result["state"],"accepted")

    def reconcile(self,**updates):
        if updates:self.remote(**updates)
        return DELIVERY.reconcile(self.db,self.uid,self.email_id,
              transport=self.inner.transport,receipt_key=RECEIPT_KEY)

    def remote(self,**updates):
        if updates:
            self.inner.queue.conn.execute(
                "UPDATE outgoing SET "+",".join(k+"=?" for k in updates)+" WHERE external_id=?",
                (*updates.values(),self.email_id))
            self.inner.queue.conn.commit()
        return self.inner.queue.job(self.email_id)

    def cancel(self,transport=None):
        return DELIVERY.cancel_once(self.db,self.uid,self.email_id,
              transport=transport or self.inner.transport,
              receipt_key=RECEIPT_KEY,cancel_key=CANCEL_KEY)

    def outbox(self):return self.inner.base.row()
    def intent(self):return self.inner.local()
    def events(self):
        return self.inner.base.conn.execute(
            "SELECT count(*) FROM events WHERE customer_id='CUS-FICT'").fetchone()[0]

    def test_receipt_pending_does_not_create_outbound_or_event(self):
        before=self.events()
        response=self.reconcile()
        self.assertTrue(response["ok"])
        self.assertEqual(self.outbox()["status"],"scheduled")
        self.assertEqual(self.events(),before)
        self.assertEqual(self.inner.post_calls,1)

    def test_smtp_sent_exact_receipt_creates_one_event_once(self):
        before=self.events()
        self.remote(status="sent",sent_at="2035-11-15 09:00:31",
                    smtp_message_id="<fict-smtp@example.test>",
                    smtp_status="sent",archive_status="archived")
        first=self.reconcile()
        self.assertEqual(first["status"],"sent")
        self.assertEqual(self.outbox()["status"],"sent")
        self.assertEqual(self.outbox()["smtp_message_id"],"<fict-smtp@example.test>")
        self.assertIsNotNone(self.outbox()["crm_event_id"])
        self.assertEqual(self.events(),before+1)
        replay=self.reconcile()
        self.assertFalse(replay["changed"])
        self.assertEqual(self.events(),before+1)
        self.assertEqual(self.cancel_calls,0)

    def test_send_archive_failed_is_already_sent_not_resent(self):
        self.remote(status="sent_archive_failed",sent_at="2035-11-15 09:00:31",
                    smtp_message_id="<fict-smtp@example.test>",
                    smtp_status="sent",archive_status="failed")
        response=self.reconcile()
        self.assertTrue(response["ok"])
        self.assertEqual(self.outbox()["status"],"sent_archive_failed")
        self.assertEqual(self.outbox()["needs_attention"],1)
        self.assertEqual(self.inner.post_calls,1)

    def test_reported_sent_without_smtp_proof_is_unknown_not_success(self):
        before=self.events()
        r=self.reconcile(status="sent")
        self.assertEqual(r["state"],"delivery_unknown")
        self.assertEqual(self.outbox()["status"],"scheduled")
        self.assertEqual(self.events(),before)
        self.assertFalse(r["safe_to_auto_retry"])
        self.remote(sent_at="2035-11-15 09:00:31",
                    smtp_message_id="<fict-smtp@example.test>",
                    smtp_status="sent")
        self.assertEqual(self.reconcile()["status"],"sent")
        self.assertEqual(self.intent()["state"],"accepted")

    def test_failed_receipt_sets_failed_with_no_auto_resend(self):
        r=self.reconcile(status="failed",smtp_status="failed")
        self.assertEqual(r["status"],"failed")
        self.assertEqual(self.outbox()["status"],"failed")
        self.assertTrue(self.outbox()["needs_attention"])
        self.assertEqual(self.inner.post_calls,1)
        self.assertFalse(self.reconcile()["changed"])

    def test_failed_with_smtp_proof_stays_unknown(self):
        r=self.reconcile(status="failed",smtp_status="failed",
             smtp_message_id="<maybe-sent@example.test>")
        self.assertFalse(r["ok"])
        self.assertEqual(self.outbox()["status"],"scheduled")
        self.assertEqual(self.intent()["state"],"delivery_unknown")

    def test_wrong_hash_time_or_job_id_cannot_change_state(self):
        for key,bad in (("request_hash","0"*64),
                        ("send_at_beijing","2035-11-15 10:00:00"),
                        ("msgid","<wrong@fake.test>")):
            with self.subTest(key=key):
                original=self.remote()[key]
                r=self.reconcile(**{key:bad,"status":"sent",
                   "sent_at":"2035-11-15 09:00:31",
                   "smtp_message_id":"<smtp@fake.test>"})
                self.assertEqual(r["state"],"delivery_unknown")
                self.assertEqual(self.outbox()["status"],"scheduled")
                self.remote(**{key:original})
        self.assertEqual(self.events(),0)

    def test_unknown_receipt_read_loss_then_restart_recovery(self):
        def lost(req):
            raise httpx.ReadTimeout("synthetic 4193 offline")
        r=DELIVERY.reconcile(self.db,self.uid,self.email_id,
            transport=httpx.MockTransport(lost),receipt_key=RECEIPT_KEY)
        self.assertFalse(r["ok"])
        self.assertEqual(self.intent()["state"],"delivery_unknown")
        self.assertEqual(self.outbox()["status"],"scheduled")
        self.assertEqual(self.inner.post_calls,1)
        # After process restart, only GET signed receipt; never re-POST.
        self.remote(status="sent",sent_at="2035-11-15 09:00:31",
                    smtp_message_id="<smtp@fake.test>",smtp_status="sent")
        self.assertEqual(self.reconcile()["status"],"sent")
        self.assertEqual(self.inner.post_calls,1)

    def test_cancel_pending_one_signed_request_then_durable_cancel(self):
        r=self.cancel()
        self.assertEqual(r["state"],"cancelled")
        self.assertEqual(self.cancel_calls,1)
        self.assertEqual(self.outbox()["status"],"cancelled")
        self.assertEqual(self.outbox()["approval_status"],"revoked")
        self.assertIsNone(self.outbox()["approved_content_hash"])
        self.assertEqual(self.intent()["state"],"cancelled")
        self.assertTrue(r["new_id"])
        self.assertNotEqual(r["new_id"],self.email_id)
        restored=dict(self.inner.base.conn.execute(
            "SELECT * FROM email_outbox WHERE id=?",(r["new_id"],)).fetchone())
        old=self.outbox()
        self.assertEqual(restored["status"],"awaiting_approval")
        self.assertEqual(restored["approval_status"],"awaiting_approval")
        self.assertIsNone(restored["approved_content_hash"])
        self.assertIsNone(restored["email_mcp_msgid"])
        self.assertEqual(restored["mailbox_account_id"],old["mailbox_account_id"])
        self.assertEqual(restored["sales_owner_user_id"],self.uid)
        self.assertEqual(restored["sender_identity_hash"],old["sender_identity_hash"])
        self.assertEqual(restored["signature_snapshot_hash"],old["signature_snapshot_hash"])
        for key in ("to_addr","cc","subject","body_text","body_html",
                    "attachments_json","in_reply_to","references_json"):
            self.assertEqual(restored[key],old[key],key)
        self.assertEqual(restored["content_hash"],
                         __import__("email_outbox_service").compute_content_hash(restored))
        again=self.cancel()
        self.assertEqual(again["state"],"cancelled")
        self.assertEqual(again["new_id"],r["new_id"])
        self.assertEqual(self.cancel_calls,1)

    def test_cancel_4193_ack_lost_after_commit_no_repeat_cancel(self):
        inner=self.inner
        def reply(req):
            if req.url.path.startswith("/_internal/iris/cancel/"):
                response=inner.browser.request(req.method,req.url.path,
                    content=req.content,headers=dict(req.headers))
                self.assertEqual(response.status_code,200,response.text)
                raise httpx.ReadTimeout("synthetic response lost after cancel")
            return inner.transport.handler(req)
        t=httpx.MockTransport(reply)
        r=self.cancel(transport=t)
        self.assertEqual(r["state"],"cancelled")
        self.assertEqual(self.cancel_calls,1)
        self.assertEqual(self.outbox()["status"],"cancelled")
        self.assertTrue(r.get("new_id"))

    def test_cancel_race_smtp_sent_does_not_revoke_approval(self):
        inner=self.inner
        def race(req):
            if req.url.path.startswith("/_internal/iris/cancel/"):
                self.remote(status="sent",sent_at="2035-11-15 09:00:31",
                            smtp_message_id="<already-sent@fake.test>",
                            smtp_status="sent")
            return inner.transport.handler(req)
        r=self.cancel(transport=httpx.MockTransport(race))
        self.assertEqual(r["status"],"sent")
        self.assertEqual(self.outbox()["approval_status"],"approved")
        self.assertEqual(self.outbox()["status"],"sent")
        self.assertEqual(self.intent()["state"],"accepted")
        self.assertEqual(self.cancel_calls,0)

    def test_cancel_network_fails_before_request_and_never_reposts_after_restart(self):
        inner=self.inner
        posts=[]
        def absent(req):
            if req.url.path.startswith("/_internal/iris/cancel/"):
                posts.append(req.url.path)
                raise httpx.ConnectTimeout("fictional cancellation not delivered")
            return inner.transport.handler(req)
        r=self.cancel(transport=httpx.MockTransport(absent))
        self.assertEqual(r["state"],"cancel_requested")
        self.assertEqual(len(posts),1)
        self.assertEqual(self.outbox()["status"],"scheduled")
        self.assertEqual(self.outbox()["approval_status"],"approved")
        another=self.cancel(transport=httpx.MockTransport(absent))
        self.assertEqual(another["state"],"cancel_requested")
        self.assertEqual(len(posts),1)
        self.assertEqual(self.cancel_calls,0)
        self.assertEqual(self.inner.post_calls,1)

    def test_pending_cancel_then_sent_on_later_reconcile_never_claims_cancelled(self):
        inner=self.inner
        def absent(req):
            if req.url.path.startswith("/_internal/iris/cancel/"):
                raise httpx.ConnectTimeout("cancel request lost")
            return inner.transport.handler(req)
        self.cancel(transport=httpx.MockTransport(absent))
        self.assertEqual(self.intent()["state"],"cancel_requested")
        self.remote(status="sent",sent_at="2035-11-15 09:00:31",
                    smtp_message_id="<real-send@fake.test>",smtp_status="sent")
        answer=self.reconcile()
        self.assertEqual(answer["status"],"sent")
        self.assertEqual(self.outbox()["approval_status"],"approved")
        self.assertEqual(self.intent()["state"],"accepted")
        self.assertEqual(self.cancel_calls,0)

    def test_terminal_result_cannot_be_overwritten_by_late_cancel_or_failed(self):
        self.reconcile(status="sent",sent_at="2035-11-15 09:00:31",
                       smtp_message_id="<sent@fake.test>",smtp_status="sent")
        original=self.outbox()["crm_event_id"]
        self.remote(status="cancelled",smtp_message_id=None,sent_at=None)
        late=self.reconcile()
        self.assertFalse(late["ok"])
        self.assertTrue(late["terminal_conflict"])
        self.assertEqual(self.outbox()["status"],"sent")
        self.assertEqual(self.outbox()["crm_event_id"],original)
        self.assertEqual(self.cancel_calls,0)
        self.remote(status="failed",smtp_status="failed")
        self.assertTrue(self.reconcile()["terminal_conflict"])
        self.assertEqual(self.outbox()["status"],"sent")

    def test_remote_cancel_without_local_intent_cannot_revoke(self):
        result=self.reconcile(status="cancelled")
        self.assertFalse(result["ok"])
        self.assertEqual(self.intent()["state"],"delivery_unknown")
        self.assertEqual(self.outbox()["approval_status"],"approved")

    def test_after_sent_cannot_issue_cancel_again(self):
        self.reconcile(status="sent",sent_at="2035-11-15 09:00:31",
                       smtp_message_id="<sent@fake.test>",smtp_status="sent")
        with self.assertRaises(HTTPException):self.cancel()
        self.assertEqual(self.cancel_calls,0)

    def test_account_suspension_still_allows_historical_receipt_but_not_new_cancel(self):
        self.inner.base.conn.execute("UPDATE crm_users SET status='suspended' WHERE id=?",
                                     (self.uid,))
        self.inner.base.conn.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_iris_fake'")
        self.inner.base.conn.commit()
        self.reconcile(status="sent",sent_at="2035-11-15 09:00:31",
                       smtp_message_id="<sent@fake.test>",smtp_status="sent")
        self.assertEqual(self.outbox()["status"],"sent")
        with self.assertRaises(HTTPException):self.cancel()

    def test_foreign_staff_never_reconciles_private_mailbox(self):
        before=len(self.inner.calls)
        with self.assertRaises(HTTPException):
            DELIVERY.reconcile(self.db,"usr_alex",self.email_id,
                transport=self.inner.transport,receipt_key=RECEIPT_KEY)
        self.assertEqual(len(self.inner.calls),before)

    def test_release_off_cannot_reconcile_or_cancel(self):
        before=len(self.inner.calls)
        with patch.dict(os.environ,{"CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED":"0"}):
            with self.assertRaises(HTTPException):self.reconcile()
            with self.assertRaises(HTTPException):self.cancel()
        self.assertEqual(len(self.inner.calls),before)
