"""Full signed 4180->4193 immediate reply protocol, fictional databases only."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch,MagicMock

import httpx
from fastapi import HTTPException
from starlette.testclient import TestClient

import email_outbox_service as EOS
import email_reply_builder as THREAD
import iris_email_bridge as BRIDGE
import multi_sales_personal_immediate_m700 as SEND
import multi_sales_personal_immediate_wire_m700 as WIRE
import multi_sales_personal_job_receipt_m646 as RECEIPT
import multi_sales_personal_handoff_m645 as HANDOFF
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests
from test_multi_sales_m645_handoff import Fake4193

NOW_KEY=hashlib.sha256(b"fictional-immediate-hmac").digest()
GET_KEY=hashlib.sha256(b"fictional-receipt-hmac").digest()
FLAGS={"CRM_ACTIVE_COMPANY":"LANJING",
       "CRM_EMPLOYEE_SCOPED_WRITES_ENABLED":"1",
       "CRM_PERSONAL_APPROVAL_RELEASE_ENABLED":"1",
       "CRM_PERSONAL_IMMEDIATE_RELEASE_ENABLED":"1",
       "CRM_PERSONAL_DELIVERY_WRITER_RELEASE_ENABLED":"1",
       "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
       "IRIS_PRIVATE_IMMEDIATE_RELEASE_ENABLED":"1",
       BRIDGE.SMTP_RELEASE_ENV:"1"}


class SyntheticImmediateSignedFlowTests(unittest.TestCase):
    def setUp(self):
        base=IrisEmailIsolationTests("test_bridge_never_uses_alex_and_needs_exact_current_owner_grant")
        base.setUp()
        self.addCleanup(base.doCleanups)
        self.fx=base
        self.c=base.conn
        self.db=base.path
        self.uid=base.uid
        self.data,_=base.seed_approved()
        self.c.execute(HANDOFF.SCHEMA)
        self.c.execute("""INSERT INTO email_inbound(
            id,message_id,from_addr,from_name,subject,body_text,to_json,cc_json,
            customer_id,mailbox_account_id,received_at_bj,
            imap_folder,imap_uid,kind,match_status)
            VALUES('INB-M700','<source@example.test>','buyer@example.test',
              'Fiction Buyer','Original inquiry','Can you quote?',
              '["iris@lanjingchemical.com"]','[]','CUS-FICT','mail_iris_fake',
              '2035-11-13 09:00:00','INBOX','9876','inquiry','matched')""")
        parent=dict(self.c.execute("SELECT * FROM email_inbound WHERE id='INB-M700'").fetchone())
        quoted=THREAD.build_reply_body("We can provide a quotation.",parent,
                                      signature_text="Best regards, Iris")
        self.c.execute("""UPDATE email_outbox SET
            reply_to_inbound_id='INB-M700',in_reply_to='<source@example.test>',
            references_json=?,body_text=?,send_at_beijing=NULL
            WHERE id='EML-FICT'""",(json.dumps(['<source@example.test>']),quoted))
        row=dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())
        self.digest=EOS.compute_content_hash(row)
        self.c.execute("""UPDATE email_outbox
             SET content_hash=?,approved_content_hash=? WHERE id='EML-FICT'""",
             (self.digest,self.digest))
        self.c.commit()
        self.env=patch.dict(os.environ,FLAGS)
        self.env.start();self.addCleanup(self.env.stop)
        self.start(patch.object(SEND.EOS,"pre_send_errors",return_value=[]))
        self.start(patch.object(SEND.HOURS,"plan_errors",return_value=[]))
        self.start(patch.object(WIRE,"keychain_key",return_value=NOW_KEY))
        self.start(patch.object(RECEIPT,"keychain_key",return_value=GET_KEY))
        self.fake=Fake4193(Path(base.dir.name)/"m700_jobs.sqlite")
        self.fake.conn.close()
        self.fake.conn=sqlite3.connect(Path(base.dir.name)/"m700_jobs.sqlite",
                                      check_same_thread=False)
        self.fake.conn.row_factory=sqlite3.Row
        self.addCleanup(self.fake.conn.close)
        self.calls=0
        self.sent_immediate=0
        self.throw_after_commit=False
        def result_for_receipt(email_id):
            job=self.fake.job(email_id)
            if job.get("ok") and job.get("status")=="sent":
                return {**job,"smtp_message_id":"<fake-mime@example.test>",
                        "sent_at":"2035-11-15 09:00:00",
                        "smtp_status":"sent","archive_status":"archived"}
            return job

        def record_send(**payload):
            self.calls+=1
            self.sent_immediate+=1  # mock only; no SMTP transport is present.
            item={"external_id":payload["external_id"],
                  "request_hash":payload["request_hash"],
                  "send_at_beijing":"","mode":"immediate",
                  "in_reply_to":payload["in_reply_to"],
                  "references_json":json.dumps(payload["references"]),
                  "msgid":"<fake-now-job@example.test>","status":"sent"}
            self.fake.conn.execute("""INSERT INTO outgoing(
                external_id,request_hash,send_at_beijing,mode,in_reply_to,
                references_json,msgid,status)
                VALUES(:external_id,:request_hash,:send_at_beijing,:mode,
                    :in_reply_to,:references_json,:msgid,:status)""",item)
            self.fake.conn.commit()
            if self.throw_after_commit: raise TimeoutError("mock lost HTTP ACK after send")
            return {"ok":True,"status":"sent"}
        self.start(patch.object(BRIDGE,"CRM_DB",self.db))
        self.start(patch.object(BRIDGE,"SOURCE",SimpleNamespace(SVC=SimpleNamespace(
            schedule_get_result=result_for_receipt,smtp_send_result=record_send,
            sched=SimpleNamespace(running=True)))))
        self.start(patch.object(BRIDGE,"_crm_state",return_value=True))
        self.browser=TestClient(BRIDGE.app)
        self.addCleanup(self.browser.close)

        def route(req):
            if req.url.port!=4193:raise AssertionError("No Alex/other employee SMTP")
            response=self.browser.request(req.method,req.url.path,
                                          headers=dict(req.headers),content=req.content)
            return httpx.Response(response.status_code,json=response.json())
        self.transport=httpx.MockTransport(route)

    def start(self,patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def local(self):
        return dict(self.c.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone())

    def send(self,actor=None,digest=None):
        return SEND.send_once(self.db,actor or self.uid,"EML-FICT",digest or self.digest,
            transport=self.transport,receipt_key=GET_KEY,immediate_key=NOW_KEY)

    def test_both_protocols_use_disjoint_signature_domain_and_routes(self):
        row=self.local()
        payload=EOS.mcp_payload(row,include_schedule_time=False,conn=self.c)
        payload["expected_sender"]=WIRE.IRIS
        body=WIRE.canonical(WIRE.envelope("EML-FICT",self.digest,payload))
        sig=WIRE.signed_headers("EML-FICT",self.uid,body,key=NOW_KEY)
        self.assertEqual(WIRE.verify("POST",WIRE.target("EML-FICT"),
                                    sig,body,key=NOW_KEY)[0],self.uid)
        with self.assertRaises(WIRE.ImmediateAuthError):
            WIRE.verify("POST","/_internal/iris/enqueue/EML-FICT",sig,body,key=NOW_KEY)
        with self.assertRaises(WIRE.ImmediateAuthError):
            WIRE.verify("POST",WIRE.target("EML-FICT"),sig,body,key=b"f"*32)
        stale=WIRE.signed_headers("EML-FICT",self.uid,body,key=NOW_KEY,
                                  timestamp=int(time.time())-80)
        with self.assertRaises(WIRE.ImmediateAuthError):
            WIRE.verify("POST",WIRE.target("EML-FICT"),stale,body,key=NOW_KEY)

    def test_owner_and_preflight_can_claim_once_without_network(self):
        with self.assertRaises(HTTPException):self.send(actor="usr_alex")
        with self.assertRaises(HTTPException):self.send(digest="e"*64)
        self.assertEqual(self.calls,0)
        self.assertFalse(self.c.execute("SELECT name FROM sqlite_master WHERE name='personal_email_immediate_intents'").fetchone())

    def test_immediate_forbidden_for_cold_first_touch_and_planned_reply(self):
        for mutation in (
            "UPDATE email_outbox SET reply_to_inbound_id=NULL WHERE id='EML-FICT'",
            "UPDATE email_outbox SET send_at_beijing='2035-11-20 09:00:00' WHERE id='EML-FICT'",
        ):
            self.c.execute(mutation)
            self.c.commit()
            with self.assertRaises(HTTPException):self.send()
            self.assertEqual(self.calls,0)
            self.c.execute("""UPDATE email_outbox SET
                reply_to_inbound_id='INB-M700',send_at_beijing=NULL WHERE id='EML-FICT'""")
            self.c.commit()

    def test_smtp_endpoint_denies_unsigned_stale_and_no_intent(self):
        payload=EOS.mcp_payload(self.local(),include_schedule_time=False,conn=self.c)
        payload["expected_sender"]=WIRE.IRIS
        body=WIRE.canonical(WIRE.envelope("EML-FICT",self.digest,payload))
        path=WIRE.target("EML-FICT")
        self.assertEqual(self.browser.post(path,content=body).status_code,401)
        signed=WIRE.signed_headers("EML-FICT",self.uid,body,key=NOW_KEY)
        self.assertEqual(self.browser.post(path,content=body,headers=signed).status_code,401)
        self.assertEqual(self.calls,0)

    def test_no_new_signed_post_after_network_failure(self):
        def offline(req):
            raise httpx.ConnectError("Mock service offline")
        first=SEND.send_once(self.db,self.uid,"EML-FICT",self.digest,
            transport=httpx.MockTransport(offline),receipt_key=GET_KEY,
            immediate_key=NOW_KEY)
        self.assertEqual(first["state"],"needs_reconcile")
        second=self.send()
        self.assertEqual(second["state"],"needs_reconcile")
        self.assertEqual(self.calls,0)

    def test_release_switch_off_prevents_claim(self):
        with patch.dict(os.environ,{"CRM_PERSONAL_IMMEDIATE_RELEASE_ENABLED":"0"}):
            with self.assertRaises(HTTPException):self.send()
        self.assertEqual(self.calls,0)

    def test_emergency_send_off_still_allows_receipt_lookup(self):
        completed=self.send()
        self.assertTrue(completed["email_sent"])
        with patch.dict(os.environ,{"CRM_PERSONAL_IMMEDIATE_RELEASE_ENABLED":"0",
                                  BRIDGE.IMMEDIATE_RELEASE_ENV:"0"}):
            current=SEND.reconcile(self.db,self.uid,"EML-FICT",
                                   transport=self.transport,receipt_key=GET_KEY)
            self.assertTrue(current["email_sent"])
            self.assertEqual(self.calls,1)

    def test_exact_immediate_signed_post_and_get_once_only_no_real_smtp(self):
        response=self.send()
        self.assertEqual(response["state"],"settled")
        self.assertTrue(response["email_sent"])
        self.assertEqual(self.local()["status"],"sent")
        self.assertEqual(self.calls,1)
        self.assertEqual(self.sent_immediate,1)
        again=self.send()
        self.assertEqual(again["state"],"settled")
        self.assertEqual(self.calls,1)
        self.assertEqual(self.c.execute(
            "SELECT COUNT(*) FROM personal_email_immediate_intents").fetchone()[0],1)

    def test_smtp_commits_then_http_reply_lost_only_signed_receipt_is_truth(self):
        self.throw_after_commit=True
        result=self.send()
        self.assertEqual(self.calls,1)
        self.assertEqual(result["state"],"settled")
        self.assertEqual(self.local()["status"],"sent")
        self.assertEqual(self.send()["state"],"settled")
        self.assertEqual(self.calls,1)

    def test_physical_mime_reply_thread_and_emergency_revocation(self):
        """Actual SMTP guard, fictional queue and MIME, no network."""
        row=self.local()
        with sqlite3.connect(Path(self.fx.dir.name)/"iris-only-queue.sqlite") as q:
            q.execute("""UPDATE outbox SET request_hash=?,body=?,html=?,
                in_reply_to=?,references_json=? WHERE external_id='EML-FICT'""",
                (self.digest,row["body_text"],row["body_html"],
                 row["in_reply_to"],row["references_json"]))
        message=EmailMessage()
        message["From"]="Iris <iris@lanjingchemical.com>"
        message["To"]=row["to_addr"]
        message["Subject"]=row["subject"]
        message["Message-ID"]="<fict-iris-mcp@example.test>"
        message["In-Reply-To"]="<source@example.test>"
        message["References"]="<source@example.test>"
        message.set_content(row["body_text"])
        message.add_alternative(row["body_html"],subtype="html")
        mock=MagicMock(return_value="synthetic SMTP accepted")
        boundary=BRIDGE._guarded_smtp(mock)
        with patch.dict(os.environ,{BRIDGE.IMMEDIATE_RELEASE_ENV:"0"}):
            with self.assertRaises(RuntimeError):boundary(message)
        mock.assert_not_called()
        self.assertEqual(boundary(message),"synthetic SMTP accepted")
        self.assertEqual(mock.call_count,1)
        message.replace_header("References","<unrelated@example.test>")
        with self.assertRaises(RuntimeError):boundary(message)
        self.assertEqual(mock.call_count,1)
        self.c.execute("""UPDATE email_outbox SET approved_content_hash=NULL
            WHERE id='EML-FICT'""")
        self.c.commit()
        with self.assertRaises(RuntimeError):boundary(message)
        self.assertEqual(mock.call_count,1)


if __name__=="__main__":
    unittest.main()
