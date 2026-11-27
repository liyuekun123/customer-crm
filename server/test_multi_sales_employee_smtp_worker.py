"""Synthetic independent worker routing, physical SMTP and crash recovery."""
from __future__ import annotations
import json
import sqlite3
import unittest
from email.message import EmailMessage
from unittest.mock import MagicMock,patch

from starlette.testclient import TestClient

import multi_sales_employee_smtp_worker as W
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_employee_queue_v2 as QUEUE
from test_multi_sales_employee_queue_v2 import EmployeePrivateQueueV2Tests


class EmployeeSMTPWorkerTests(unittest.TestCase):
    ROOT_KEY=b"synthetic-employee-worker-control-key-01234567"

    def setUp(self):
        fx=EmployeePrivateQueueV2Tests("test_positive_fake_smtp_acceptance_receipt")
        fx.setUp()
        self.fx=fx
        self.addCleanup(fx.doCleanups)
        self.identity=fx.identity
        self.db=fx.fx.fx.path
        self.queue=fx.queue
        self.fx.c.execute("UPDATE customers SET country='中国' WHERE id='CUS-SECOND'")
        self.fx.c.commit()
        self.send=MagicMock(return_value={"accepted":True})
        self.approved=fx.approved

    def signed(self,op="enqueue",payload=None):
        identity=self.identity
        payload=(dict(self.fx.payload) if payload is None else payload)
        eid=self.fx.id
        data=CONTROL.envelope(identity,op,eid,payload)
        encoded=CONTROL.canonical(data,identity) if op!="receipt" else b""
        route=CONTROL.target(identity,op,eid)
        method="GET" if op=="receipt" else "POST"
        signed=CONTROL.signed_headers(identity,method,route,
                identity.owner_user_id,encoded,self.ROOT_KEY,timestamp=1800000000)
        return route,method,{**signed,"Content-Type":"application/json"},encoded

    def test_scheduled_due_send_fake_smtp_exact_once(self):
        QUEUE.enqueue(self.identity,self.queue,self.approved())
        result=W.deliver_one(self.db,self.queue,self.identity,self.send,
             now="2035-11-15 09:02:00",release_check=lambda:True)
        self.assertEqual(result["status"],"sent")
        self.assertTrue(result["smtp_accepted"])
        self.send.assert_called_once()
        message=self.send.call_args.args[0]
        self.assertEqual(str(message["From"]),self.identity.sender)
        self.assertEqual(str(message["To"]),self.fx.payload["to"])
        self.assertEqual(str(message["Subject"]),self.fx.payload["subject"])
        self.assertEqual(message.get_content_type(),"multipart/alternative")
        later=W.deliver_one(self.db,self.queue,self.identity,self.send,
             now="2035-11-18 09:00:00",release_check=lambda:True)
        self.assertEqual(later["status"],"no_due_job")
        self.send.assert_called_once()

    def test_revoked_sender_before_claim_is_not_smtp_called(self):
        QUEUE.enqueue(self.identity,self.queue,self.approved())
        self.fx.c.execute(
            "UPDATE channel_accounts SET enabled=0 WHERE id=?",
            (self.identity.mailbox_account_id,))
        self.fx.c.commit()
        result=W.deliver_one(self.db,self.queue,self.identity,self.send,
             now="2035-11-15 09:02:00",release_check=lambda:True)
        self.assertEqual(result["status"],"not_commissioned")
        self.assertEqual(QUEUE.receipt(self.identity,self.queue,self.fx.id)["status"],
                         "scheduled")
        self.send.assert_not_called()

    def test_revoked_human_approval_at_smtp_boundary_quarantines(self):
        QUEUE.enqueue(self.identity,self.queue,self.approved())
        self.fx.c.execute(
            "UPDATE email_outbox SET approved_content_hash=NULL WHERE id=?",
            (self.fx.id,))
        self.fx.c.commit()
        result=W.deliver_one(self.db,self.queue,self.identity,self.send,
             now="2035-11-15 09:02:00",release_check=lambda:True)
        self.assertEqual(result["status"],"delivery_unknown")
        self.send.assert_not_called()
        self.assertEqual(QUEUE.receipt(self.identity,self.queue,self.fx.id)
                         ["status"],"delivery_unknown")

    def test_fake_smtp_timeout_quarantines_without_retry(self):
        QUEUE.enqueue(self.identity,self.queue,self.approved())
        self.send.side_effect=TimeoutError("synthetic SMTP server timeout")
        result=W.deliver_one(self.db,self.queue,self.identity,self.send,
             now="2035-11-15 09:02:00",release_check=lambda:True)
        self.assertEqual(result["status"],"delivery_unknown")
        self.assertFalse(result["safe_to_auto_retry"])
        self.assertEqual(self.send.call_count,1)
        W.deliver_one(self.db,self.queue,self.identity,self.send,
             now="2035-11-18 09:00:00",release_check=lambda:True)
        self.assertEqual(self.send.call_count,1)

    def test_smtp_function_requires_same_owner_and_uses_tls_authenticated_sender(self):
        message=EmailMessage()
        message["From"]=self.identity.sender
        message["To"]="fake-buyer@example.test"
        message["Subject"]="Synthetic SMTP identity"
        message.set_content("Synthetic test message")
        client=MagicMock()
        client.__enter__.return_value=client
        client.send_message.return_value={}
        factory=MagicMock(return_value=client)
        ok=W.smtp_send_account(self.identity,"fake-test-secret",message,
                               smtp_factory=factory)
        self.assertTrue(ok["accepted"])
        client.login.assert_called_once_with(self.identity.sender,"fake-test-secret")
        client.send_message.assert_called_once()
        self.assertEqual(client.send_message.call_args.kwargs["from_addr"],
                         self.identity.sender)
        self.assertEqual(client.send_message.call_args.kwargs["to_addrs"],
                         ["fake-buyer@example.test"])
        message.replace_header("From","iris@lanjingchemical.com")
        with self.assertRaises(W.SMTPWorkerRefused):
            W.smtp_send_account(self.identity,"fake-test-secret",message,
                                smtp_factory=factory)
        self.assertEqual(client.send_message.call_count,1)

    def test_loopback_unauthenticated_route_and_disabled_health(self):
        self.approved()
        app=W.create_app(crm_db=self.db,queue_db=self.queue,
                         identity=self.identity,root_key=self.ROOT_KEY,
                         smtp_sender=self.send)
        with TestClient(app) as http:
            health=http.get("/health").json()
            self.assertTrue(health["read_only"])
            self.assertFalse(health["outbound_enabled"])
            self.assertEqual(health["mailbox_id"],self.identity.sender)
            self.assertTrue(health["scheduler_running"])
            route,method,headers,body=self.signed()
            self.assertEqual(http.post(route,content=body).status_code,401)
            # Real HMAC in a locked app still must never queue/smtp.
            with patch("multi_sales_employee_transport_protocol.time.time",
                       return_value=1800000000):
                response=http.post(route,content=body,headers=headers)
            self.assertEqual(response.status_code,423)
            self.assertEqual(QUEUE.receipt(self.identity,self.queue,self.fx.id)
                             ["status"],"not_found")
            self.send.assert_not_called()

    def test_signed_http_worker_enqueue_receipt_cancel(self):
        self.approved()
        app=W.create_app(crm_db=self.db,queue_db=self.queue,
                         identity=self.identity,root_key=self.ROOT_KEY,
                         smtp_sender=self.send,release_check=lambda:True,
                         schedule_seconds=3600)
        with TestClient(app) as http:
            route,method,headers,body=self.signed()
            with patch("multi_sales_employee_transport_protocol.time.time",
                       return_value=1800000000):
                first=http.post(route,headers=headers,content=body)
                replay=http.post(route,headers=headers,content=body)
            self.assertEqual(first.status_code,200,first.text)
            self.assertFalse(first.json()["durable_replay"])
            self.assertEqual(replay.status_code,200,replay.text)
            self.assertTrue(replay.json()["durable_replay"])
            self.send.assert_not_called()
            url,method,h,b=self.signed("receipt",{})
            with patch("multi_sales_employee_transport_protocol.time.time",
                       return_value=1800000000):
                receipt=http.get(url,headers=h)
            self.assertEqual(receipt.status_code,200)
            self.assertEqual(receipt.json()["status"],"scheduled")
            self.fx.c.execute("""UPDATE personal_email_handoff_intents
                 SET state='cancel_requested',remote_msgid=?
                 WHERE email_id=?""",(receipt.json()["msgid"],self.fx.id))
            self.fx.c.commit()
            cancel_payload={"external_id":self.fx.id,
                "request_hash":self.fx.payload["request_hash"],
                "remote_msgid":receipt.json()["msgid"]}
            cancel_path,_,cancel_head,cancel_body=self.signed("cancel",cancel_payload)
            with patch("multi_sales_employee_transport_protocol.time.time",
                       return_value=1800000000):
                cancelled=http.post(cancel_path,headers=cancel_head,content=cancel_body)
            self.assertEqual(cancelled.status_code,200,cancelled.text)
            self.assertEqual(cancelled.json()["status"],"cancelled")
            self.send.assert_not_called()

    def test_one_mailbox_rejects_second_running_worker_process(self):
        first=W.create_app(crm_db=self.db,queue_db=self.queue,
                           identity=self.identity,root_key=self.ROOT_KEY)
        second=W.create_app(crm_db=self.db,queue_db=self.queue,
                            identity=self.identity,root_key=self.ROOT_KEY)
        with TestClient(first) as original:
            self.assertTrue(original.get("/health").json()["ok"])
            with self.assertRaisesRegex(W.SMTPWorkerRefused,"Another worker"):
                with TestClient(second):
                    pass
        with TestClient(second) as after:
            self.assertTrue(after.get("/health").json()["ok"])

    def test_due_queued_development_email_sends_even_after_local_cutoff(self):
        QUEUE.enqueue(self.identity,self.queue,self.approved())
        result=W.deliver_one(self.db,self.queue,self.identity,self.send,
             now="2035-11-15 17:30:00",release_check=lambda:True)
        self.assertEqual(result["status"],"sent",result)
        self.assertTrue(result["smtp_accepted"])
        self.send.assert_called_once()
        self.assertIsNone(QUEUE.claim_due(self.identity,self.queue,
                                          now="2035-11-17 09:30:00"))

    def test_queued_email_does_not_recheck_customer_timezone_before_smtp(self):
        QUEUE.enqueue(self.identity,self.queue,self.approved())
        self.fx.c.execute("UPDATE customers SET country=NULL WHERE id='CUS-SECOND'")
        self.fx.c.commit()
        result=W.deliver_one(self.db,self.queue,self.identity,self.send,
             now="2035-11-15 09:02:00",release_check=lambda:True)
        self.assertEqual(result["status"],"sent",result)
        self.send.assert_called_once()

    def test_worker_rejected_partial_smtp_acceptance_is_unknown(self):
        QUEUE.enqueue(self.identity,self.queue,self.approved())
        fake_client=MagicMock()
        fake_client.__enter__.return_value=fake_client
        fake_client.send_message.return_value={"fake-other@example.test":(550,b"Rejected")}
        fake_factory=MagicMock(return_value=fake_client)
        def fake_sender(message):
            return W.smtp_send_account(self.identity,"fake-password",message,
                                       smtp_factory=fake_factory)
        result=W.deliver_one(self.db,self.queue,self.identity,fake_sender,
                            now="2035-11-15 09:05:00",release_check=lambda:True)
        self.assertEqual(result["status"],"delivery_unknown")
        self.assertTrue(result["smtp_called"])
        self.assertFalse(result["safe_to_auto_retry"])
        self.assertEqual(fake_client.send_message.call_count,1)

    def test_signed_immediate_reply_with_parent_thread_sends_fake_once(self):
        import email_outbox_service as EOS
        import email_reply_builder as THREAD
        import multi_sales_personal_immediate_m700 as IMMEDIATE
        self.fx.c.execute("""INSERT INTO email_inbound(
            id,message_id,from_addr,from_name,subject,body_text,
            to_json,cc_json,customer_id,mailbox_account_id,
            received_at_bj,imap_folder,imap_uid,kind,match_status)
            VALUES('INB-EMPLOYEE-FAKE','<source-fake@example.test>',
              'buyer2@example.test','Synthetic buyer','Quotation request',
              'Please quote a fictitious quantity.','["sales2@lanjingchemical.com"]',
              '[]','CUS-SECOND','mail_second_fake',
              '2035-11-13 09:00:00','INBOX','100','inquiry','matched')""")
        inbound=dict(self.fx.c.execute(
            "SELECT * FROM email_inbound WHERE id='INB-EMPLOYEE-FAKE'").fetchone())
        body=THREAD.build_reply_body(
            "A fictional quotation is available.",inbound,
            signature_text="Second Staff Signature")
        self.fx.c.execute("""UPDATE email_outbox SET
            reply_to_inbound_id='INB-EMPLOYEE-FAKE',
            in_reply_to='<source-fake@example.test>',
            references_json=?,body_text=?,send_at_beijing=NULL
            WHERE id=?""",
            (json.dumps(["<source-fake@example.test>"]),body,self.fx.id))
        current=dict(self.fx.c.execute(
            "SELECT * FROM email_outbox WHERE id=?",(self.fx.id,)).fetchone())
        digest=EOS.compute_content_hash(current)
        self.fx.c.execute("""UPDATE email_outbox SET
            content_hash=?,approved_content_hash=? WHERE id=?""",
            (digest,digest,self.fx.id))
        self.fx.c.execute(IMMEDIATE.SCHEMA)
        self.fx.c.execute("""INSERT INTO personal_email_immediate_intents(
            email_id,sales_owner_user_id,mailbox_account_id,
            approved_content_hash,state,created_at,changed_at)
            VALUES(?,?,?,?,'in_flight',
                '2035-11-14 09:00:00','2035-11-14 09:00:00')""",
            (self.fx.id,self.identity.owner_user_id,
             self.identity.mailbox_account_id,digest))
        self.fx.c.commit()
        frozen=dict(self.fx.c.execute("SELECT * FROM email_outbox WHERE id=?",
                                      (self.fx.id,)).fetchone())
        payload=EOS.mcp_payload(frozen,include_schedule_time=False,conn=self.fx.c)
        payload["expected_sender"]=self.identity.sender
        payload["send_at_beijing"]=""
        app=W.create_app(crm_db=self.db,queue_db=self.queue,
                         identity=self.identity,root_key=self.ROOT_KEY,
                         smtp_sender=self.send,release_check=lambda:True,
                         schedule_seconds=3600)
        with TestClient(app) as client:
            route,method,headers,encoded=self.signed("immediate",payload)
            with patch("multi_sales_employee_transport_protocol.time.time",
                       return_value=1800000000):
                first=client.post(route,headers=headers,content=encoded)
                repeated=client.post(route,headers=headers,content=encoded)
            self.assertEqual(first.status_code,200,first.text)
            self.assertEqual(first.json()["status"],"sent")
            self.assertEqual(repeated.status_code,200,repeated.text)
            self.assertTrue(repeated.json()["durable_replay"])
            self.send.assert_called_once()
            message=self.send.call_args.args[0]
            self.assertEqual(str(message["In-Reply-To"]),
                             "<source-fake@example.test>")
            self.assertEqual(str(message["References"]),
                             "<source-fake@example.test>")
            self.assertIn("Original Message",message.get_body(
                preferencelist=("plain",)).get_content())
    def test_worker_restart_sending_job_quarantined_no_send(self):
        QUEUE.enqueue(self.identity,self.queue,self.approved())
        QUEUE.claim_due(self.identity,self.queue,now="2035-11-15 09:05:00")
        app=W.create_app(crm_db=self.db,queue_db=self.queue,
                         identity=self.identity,root_key=self.ROOT_KEY,
                         smtp_sender=self.send)
        with TestClient(app) as http:
            self.assertEqual(QUEUE.receipt(self.identity,self.queue,self.fx.id)
                             ["status"],"delivery_unknown")
            self.assertFalse(http.get("/health").json()["outbound_enabled"])
        self.send.assert_not_called()


if __name__=="__main__":
    unittest.main()
