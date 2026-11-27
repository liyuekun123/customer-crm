"""M6-35: full Iris SMTP boundary tests using *fictional* SQLite stores.

No SMTP socket, real customer, actual Email MCP queue or production writes.
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import unittest
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock,patch

import email_outbox_service as EOS
import iris_email_bridge as BRIDGE
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests


class IrisLifecycleBoundaryTests(unittest.TestCase):
    def setUp(self):
        fixture=IrisEmailIsolationTests(
            "test_scheduled_smtp_rechecks_employee_authorization_at_actual_send")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.fixture=fixture
        gates=patch.dict(os.environ,{
            "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
            BRIDGE.SMTP_RELEASE_ENV:"1",
            # Only this disposable fake SMTP boundary test explicitly
            # re-enables the old Iris immediate subpath. Production keeps
            # the legacy immediate release OFF by default.
            BRIDGE.IMMEDIATE_RELEASE_ENV:"1"})
        gates.start()
        self.addCleanup(gates.stop)
        self.data,self.mime=fixture.seed_approved()
        self.queue=Path(fixture.dir.name)/"iris-only-queue.sqlite"
        self.smtp=MagicMock(return_value="mock-only")
        self.guard=BRIDGE._guarded_smtp(self.smtp)

    def _queue(self,**updates):
        with sqlite3.connect(self.queue) as db:
            db.execute("UPDATE outbox SET "+",".join(k+"=?" for k in updates),
                       list(updates.values()))

    def _request(self,**updates):
        row=self.data
        return {"approved":True,"expected_sender":BRIDGE.EMAIL,
                "external_id":row["id"],"request_hash":row["content_hash"],
                "to":row["to_addr"],"cc":"","subject":row["subject"],
                "body":row["body_text"],"html":row["body_html"],
                "attachments":[],"in_reply_to":"","references":[],**updates}

    def test_physical_message_plaintext_and_html_must_match_the_exact_queue(self):
        self.assertEqual(self.guard(self.mime),"mock-only")
        for replaced_text,replaced_html in (("ATTACKED!",self.data["body_html"]),
                                            (self.data["body_text"],"<p>ATTACKED!</p>")):
            message=EmailMessage()
            for key in ("From","To","Subject","Message-ID"):
                message[key]=self.mime[key]
            message.set_content(replaced_text)
            message.add_alternative(replaced_html,subtype="html")
            with self.assertRaises(RuntimeError):self.guard(message)
        self.smtp.assert_called_once()

    def test_cancel_pending_failure_recovery_and_revoked_approval_fail_closed(self):
        underlying=MagicMock(return_value="mock-only")
        send=BRIDGE._guarded_smtp(underlying)
        for state in ("pending","cancelled","failed"):
            self._queue(status=state)
            with self.assertRaises(RuntimeError):send(self.mime)
        underlying.assert_not_called()
        self._queue(status="sending")
        self.assertEqual(send(self.mime),"mock-only")
        self.fixture.conn.execute("UPDATE email_outbox SET approved_content_hash=NULL WHERE id='EML-FICT'")
        self.fixture.conn.commit()
        with self.assertRaises(RuntimeError):send(self.mime)
        self.fixture.conn.execute("UPDATE email_outbox SET approved_content_hash=? WHERE id='EML-FICT'",
                                  (self.data["content_hash"],))
        self.fixture.conn.commit()
        self._queue(request_hash="0"*64)
        with self.assertRaises(RuntimeError):send(self.mime)
        underlying.assert_called_once()

    def test_scheduled_time_identity_and_retry_are_still_owner_bound(self):
        stamp="2026-11-12 15:00:00"
        db=self.fixture.conn
        db.execute("UPDATE email_outbox SET status='scheduled',send_at_beijing=? WHERE id='EML-FICT'",
                   (stamp,))
        current=dict(db.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())
        digest=EOS.compute_content_hash(current)
        db.execute("UPDATE email_outbox SET content_hash=?,approved_content_hash=? WHERE id='EML-FICT'",
                   (digest,digest))
        db.commit()
        self._queue(mode="scheduled",send_at_cst=stamp,request_hash=digest,status="pending")
        correct=self._request(request_hash=digest,send_at_beijing=stamp)
        stub=SimpleNamespace(email_schedule=MagicMock())
        async def fake_enqueue(request):
            return BRIDGE.JSONResponse({"ok":True,"mock_queue_only":True})
        stub.email_schedule=fake_enqueue
        with patch.object(BRIDGE,"SOURCE",stub):
            # The original business proof still accepts the current exact
            # version; it no longer grants anonymous localhost scheduling.
            self.assertTrue(BRIDGE.PROOF.verify_live(
                BRIDGE.CRM_DB,correct,mode="schedule")["ok"])
            ok=asyncio.run(BRIDGE.outbound(self.fixture.fake_request('/email/schedule',correct)))
            self.assertEqual(ok.status_code,403)
            wrong=self._request(request_hash=digest,send_at_beijing="2026-11-12 12:00:00")
            with self.assertRaises(BRIDGE.PROOF.ApprovalProofError):
                BRIDGE.PROOF.verify_live(BRIDGE.CRM_DB,wrong,mode="schedule")
            denied=asyncio.run(BRIDGE.outbound(self.fixture.fake_request('/email/schedule',wrong)))
            self.assertEqual(denied.status_code,403)
        self._queue(status="sending")
        self.assertEqual(self.guard(self.mime),"mock-only")
        self._queue(status="cancelled")
        with self.assertRaises(RuntimeError):self.guard(self.mime)
        self._queue(status="sending")
        db.execute("UPDATE crm_users SET status='suspended' WHERE id=?",(self.fixture.uid,))
        db.commit()
        with self.assertRaises(RuntimeError):self.guard(self.mime)
        self.smtp.assert_called_once()

    def test_customer_paused_after_approval_stops_inflight_smtp(self):
        self.fixture.conn.execute("UPDATE customers SET excluded=1 WHERE id='CUS-FICT'")
        self.fixture.conn.commit()
        with self.assertRaises(RuntimeError):self.guard(self.mime)
        self.smtp.assert_not_called()

    def test_non_frozen_attachment_binary_is_never_approved_for_dispatch(self):
        filepath=Path(self.fixture.dir.name)/"fictional-coa.txt"
        filepath.write_text("Synthetic file contents",encoding="utf-8")
        import json
        self.fixture.conn.execute("UPDATE email_outbox SET attachments_json=? WHERE id='EML-FICT'",
            (json.dumps([str(filepath)]),))
        updated=dict(self.fixture.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())
        digest=EOS.compute_content_hash(updated)
        self.fixture.conn.execute("""UPDATE email_outbox SET content_hash=?,
            approved_content_hash=? WHERE id='EML-FICT'""",(digest,digest))
        self.fixture.conn.commit()
        with sqlite3.connect(self.queue) as conn:
            conn.execute("UPDATE outbox SET request_hash=?,attachments=?",
                         (digest,json.dumps([str(filepath)])))
        with self.assertRaises(RuntimeError):self.guard(self.mime)
        self.smtp.assert_not_called()

