"""M6-46 signed 4180->4193 receipts without any production queues or mail."""
from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from unittest.mock import patch

import iris_email_bridge as IRIS
import multi_sales_personal_job_client_m646 as CLIENT
import multi_sales_personal_job_receipt_m646 as SIGNED
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests
from test_multi_sales_original_edits_m632 import OriginalScopedEditTests,IRIS as FAKE_IRIS,SECRET
import sales_auth_context as IDENTITY
import email_result_sync as RESULT_SYNC


KEY=hashlib.sha256(b"m646_synthetic_private_service_key").digest()


class M646PrivateJobTests(unittest.TestCase):
    def setUp(self):
        fake=IrisEmailIsolationTests("test_bridge_never_uses_alex_and_needs_exact_current_owner_grant")
        fake.setUp()
        self.fake=fake
        self.addCleanup(fake.doCleanups)
        self.conn=fake.conn
        fake.seed_approved()
        self.uid=fake.uid
        self.job={"ok":True,"external_id":"EML-FICT",
            "request_hash":"a"*64,"mode":"scheduled",
            "send_at_beijing":"2035-11-15 09:00:00","status":"scheduled",
            "msgid":"<synthetic-job@example.test>",
            "to_addr":"buyer@example.test","subject":"Confidential fake quote",
            "body":"never reveal these fields"}
        self.queue={"EML-FICT":self.job}
        service=SimpleNamespace(SVC=SimpleNamespace(schedule_get_result=lambda ref:
            dict(self.queue.get(ref,{"ok":False,"status":"not_found"}))))
        p1=patch.object(IRIS,"SOURCE",service)
        p2=patch.object(SIGNED,"keychain_key",return_value=KEY)
        p1.start();p2.start()
        self.addCleanup(p1.stop);self.addCleanup(p2.stop)
        self.browser=TestClient(IRIS.app)
        self.addCleanup(self.browser.close)

    def signed(self,uid=None,email_id="EML-FICT",timestamp=None):
        return SIGNED.signed_headers(email_id,uid or self.uid,
                                     timestamp=timestamp,key=KEY)

    def test_old_job_endpoint_locked_even_when_personal_mailbox_disabled(self):
        # This synthetic fixture provisions an eligible mailbox to construct
        # the approved row; emulate the actual production disabled bridge.
        with patch.object(IRIS,"_crm_state",return_value=False):
            r=self.browser.get("/email/jobs/EML-FICT")
        self.assertEqual(r.status_code,423,r.text)
        with patch.object(IRIS,"_crm_state",return_value=True):
            unprotected=self.browser.get("/email/jobs/EML-FICT")
        self.assertEqual(unprotected.status_code,403)

    def test_new_private_endpoint_denies_anonymous_spoofed_old_user_and_stale(self):
        path=SIGNED.target("EML-FICT")
        self.assertEqual(self.browser.get(path).status_code,401)
        wrong=self.signed("usr_alex")
        self.assertEqual(self.browser.get(path,headers=wrong).status_code,401)
        tampered=self.signed()
        tampered["x-lanjing-job-actor"]="usr_alex"
        self.assertEqual(self.browser.get(path,headers=tampered).status_code,401)
        stale=self.signed(timestamp=int(time.time())-60)
        self.assertEqual(self.browser.get(path,headers=stale).status_code,401)
        self.assertEqual(self.browser.get("/_internal/iris/jobs/EML-OTHER",
            headers=self.signed()).status_code,401)

    def test_signed_own_mail_receipt_reads_while_outbound_disabled(self):
        r=self.browser.get(SIGNED.target("EML-FICT"),headers=self.signed())
        self.assertEqual(r.status_code,200,r.text)
        data=r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["external_id"],"EML-FICT")
        self.assertEqual(data["status"],"scheduled")
        self.assertEqual(data["send_at_beijing"],"2035-11-15 09:00:00")
        self.assertNotIn("to_addr",data)
        self.assertNotIn("body",data)
        self.assertNotIn("subject",data)
        self.assertEqual(r.headers.get("cache-control"),"no-store")

    def test_valid_owner_but_absent_queue_is_read_only_404(self):
        self.queue.clear()
        r=self.browser.get(SIGNED.target("EML-FICT"),headers=self.signed())
        self.assertEqual(r.status_code,404)
        self.assertEqual(r.json()["status"],"not_found")

    def test_revoked_user_still_can_reconcile_historical_own_mail(self):
        self.conn.execute("UPDATE crm_users SET status='suspended' WHERE id=?",(self.uid,))
        self.conn.execute("UPDATE channel_accounts SET enabled=0 WHERE id='mail_iris_fake'")
        self.conn.commit()
        r=self.browser.get(SIGNED.target("EML-FICT"),headers=self.signed())
        self.assertEqual(r.status_code,200)

    def test_wrong_employee_sender_customer_binding_rejected(self):
        self.conn.execute("UPDATE email_outbox SET sales_owner_user_id='usr_alex' WHERE id='EML-FICT'")
        self.conn.commit()
        r=self.browser.get(SIGNED.target("EML-FICT"),headers=self.signed())
        self.assertEqual(r.status_code,401)

    def test_transport_client_fails_closed_when_mailbox_health_wrong(self):
        def mock(req):
            if req.url.path=="/health":
                return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                     "mailbox_id":"alex@lanjingchemical.com","account_isolated":True})
            raise AssertionError("Never fetch private queue after wrong health identity")
        with self.assertRaises(CLIENT.PrivateJobReadError):
            CLIENT.read(self.conn,self.uid,"EML-FICT",transport=httpx.MockTransport(mock),key=KEY)

    def test_transport_client_signed_valid_read_and_absent_never_retries(self):
        requests=[]
        def mock(req):
            requests.append((req.method,req.url.port,req.url.path))
            if req.url.path=="/health":
                return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                     "mailbox_id":SIGNED.IRIS,"account_isolated":True,
                     "read_only":True,"outbound_enabled":False})
            head={k.lower():v for k,v in req.headers.items()}
            try:
                actor,email=SIGNED.verify_headers(req.method,req.url.path,head,key=KEY)
            except SIGNED.ReceiptAuthError:return httpx.Response(401,json={"ok":False})
            if not SIGNED.approved_owner(self.fake.path,actor,email):
                return httpx.Response(401,json={"ok":False})
            entry=self.queue.get(email)
            return httpx.Response(200 if entry else 404,
                json=SIGNED.clean_receipt(entry or {"ok":False}))
        transport=httpx.MockTransport(mock)
        found=CLIENT.read(self.conn,self.uid,"EML-FICT",transport=transport,key=KEY)
        self.assertTrue(found["found"])
        self.assertFalse(found["safe_to_auto_retry"])
        self.queue.clear()
        missing=CLIENT.read(self.conn,self.uid,"EML-FICT",transport=transport,key=KEY)
        self.assertFalse(missing["found"])
        self.assertFalse(missing["safe_to_auto_retry"])
        self.assertEqual([p for _,p,_ in requests],[4193,4193,4193,4193])
        self.assertTrue(all(m=="GET" for m,_,_ in requests))

    def test_transport_client_rejects_other_employee_without_any_http(self):
        def no_request(req):raise AssertionError("Foreign user must never access 4193")
        with self.assertRaises(CLIENT.PrivateJobReadError):
            CLIENT.read(self.conn,"usr_alex","EML-FICT",
                        transport=httpx.MockTransport(no_request),key=KEY)

    def test_background_result_reader_switches_iris_to_signed_receipt_only(self):
        row=self.conn.execute("SELECT * FROM email_outbox WHERE id='EML-FICT'").fetchone()
        with patch.object(RESULT_SYNC.PERSONAL_RECEIPT,"read",return_value={
            "ok":True,"found":True,"job":SIGNED.clean_receipt(self.job)}) as signed,\
             patch.object(RESULT_SYNC.MULTI_MAIL,"EmailAccountTransport",
                          side_effect=AssertionError("Unsigned Iris queue must not be queried")):
            found=RESULT_SYNC._job_for_original_mailbox(self.conn,row,"EML-FICT")
            self.assertEqual(found["status"],"scheduled")
            self.assertEqual(signed.call_args.args[1:],(self.uid,"EML-FICT"))
            notfound=RESULT_SYNC._job_for_original_mailbox(self.conn,row,"<other-msgid>")
            self.assertEqual(notfound["status"],"not_found")


class Native4180OriginalReceiptTests(unittest.TestCase):
    def setUp(self):
        fixture=OriginalScopedEditTests("test_own_customer_fields_edit_and_reject_illegal_closure")
        fixture.setUp()
        self.fixture=fixture
        self.addCleanup(fixture.doCleanups)

    def test_only_employee_signed_user_can_reach_own_original_crm_receipt(self):
        path="/api/email-outbox/EML-IRIS/mailbox-receipt"
        expected={"ok":True,"found":False,"status":"not_found",
                  "safe_to_auto_retry":False}
        with patch("multi_sales_personal_job_client_m646.read",return_value=expected) as reader:
            signed=IDENTITY.make_headers("GET",path,b"",FAKE_IRIS,SECRET)
            response=self.fixture.client.get(path,headers=signed)
            self.assertEqual(response.status_code,200,response.text)
            self.assertFalse(response.json()["safe_to_auto_retry"])
            self.assertEqual(reader.call_args.args[1:],(FAKE_IRIS,"EML-IRIS"))
        anonymous=self.fixture.client.get(path)
        self.assertEqual(anonymous.status_code,401)
        foreign=IDENTITY.make_headers("GET",path,b"","usr_alex",SECRET)
        other=self.fixture.client.get(path,headers=foreign)
        self.assertEqual(other.status_code,404)

