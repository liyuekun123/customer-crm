"""M6-47 private Iris cancellation: two signatures, fake CRM/4193 only."""
from __future__ import annotations

import hashlib
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

import iris_email_bridge as BRIDGE
import multi_sales_personal_cancel_m647 as CANCEL
import multi_sales_personal_cancel_client_m647 as CLIENT
import multi_sales_personal_handoff_m645 as HANDOFF
import multi_sales_personal_job_receipt_m646 as READ_ONLY
from test_multi_sales_iris_mail_bridge import IrisEmailIsolationTests


KEY=hashlib.sha256(b"M647 synthetic personal cancellation key").digest()
READ_KEY=hashlib.sha256(b"M646 synthetic read-only key").digest()


class PrivateIrisCancelTests(unittest.TestCase):
    def setUp(self):
        fixture=IrisEmailIsolationTests(
            "test_bridge_never_uses_alex_and_needs_exact_current_owner_grant")
        fixture.setUp()
        self.fixture=fixture
        self.addCleanup(fixture.doCleanups)
        original,_=fixture.seed_approved()
        self.uid=fixture.uid
        self.digest=original["content_hash"]
        self.msgid="<fictional-4193-scheduler@example.test>"
        self.queue={"ok":True,"status":"pending","external_id":"EML-FICT",
            "mode":"scheduled","request_hash":self.digest,
            "send_at_beijing":"2035-11-15 09:00:00","msgid":self.msgid}
        self.cancel_count=0

        def cancel(msgid):
            self.cancel_count+=1
            if msgid!=self.msgid or self.queue["status"]!="pending":
                return {"ok":False,"status":"not_cancelled"}
            self.queue["status"]="cancelled"
            return {"ok":True,"status":"cancelled","msgid":msgid}

        source=SimpleNamespace(SVC=SimpleNamespace(
            schedule_get_result=lambda email_id:dict(self.queue),
            schedule_cancel_result=cancel))
        for obj,attr,value in (
            (BRIDGE,"SOURCE",source),
            (CANCEL,"keychain_key",lambda:KEY),
            (READ_ONLY,"keychain_key",lambda:READ_KEY)):
            p=patch.object(obj,attr,value)
            p.start();self.addCleanup(p.stop)

        self.db=fixture.conn
        self.db.execute(HANDOFF.SCHEMA)
        self.db.execute("""UPDATE email_outbox SET status='scheduled',
            send_at_beijing='2035-11-15 09:00:00' WHERE id='EML-FICT'""")
        self.db.execute("""INSERT INTO personal_email_handoff_intents
            (email_id,sales_owner_user_id,mailbox_account_id,
             approved_content_hash,send_at_beijing,state,remote_msgid,
             created_at,changed_at)
             VALUES('EML-FICT',?,'mail_iris_fake',?,
             '2035-11-15 09:00:00','cancel_requested',?,
             '2035-11-01 10:00:00','2035-11-01 10:00:00')""",
            (self.uid,self.digest,self.msgid))
        self.db.commit()
        self.client=TestClient(BRIDGE.app)
        self.addCleanup(self.client.close)

    def request(self,*,uid=None,digest=None,msgid=None,stamp=None,headers=None,body=None):
        data=CANCEL.payload("EML-FICT",digest or self.digest,msgid or self.msgid)
        packed=CANCEL.canonical(data) if body is None else body
        signed=CANCEL.signed_headers("EML-FICT",uid or self.uid,
                CANCEL.canonical(data),timestamp=stamp,key=KEY)
        return self.client.post(CANCEL.target("EML-FICT"),content=packed,
                                headers=headers if headers is not None else signed)

    def test_no_intent_anonymous_spoof_old_readonly_key_and_stale_denied(self):
        path=CANCEL.target("EML-FICT")
        self.assertEqual(self.client.post(path,json={}).status_code,401)
        self.assertEqual(self.request(uid="usr_alex").status_code,401)
        old=CANCEL.signed_headers("EML-FICT",self.uid,CANCEL.canonical(
            CANCEL.payload("EML-FICT",self.digest,self.msgid)),key=READ_KEY)
        self.assertEqual(self.request(headers=old).status_code,401)
        self.assertEqual(self.request(stamp=int(time.time())-120).status_code,401)
        self.db.execute("UPDATE personal_email_handoff_intents SET state='accepted'")
        self.db.commit()
        self.assertEqual(self.request().status_code,401)
        self.assertEqual(self.cancel_count,0)

    def test_exact_signed_cancel_while_4193_outbound_disabled(self):
        with patch.object(BRIDGE,"_crm_state",return_value=False):
            done=self.request()
        self.assertEqual(done.status_code,200,done.text)
        self.assertEqual(done.json()["status"],"cancelled")
        self.assertFalse(done.json()["safe_to_auto_retry"])
        self.assertEqual(self.cancel_count,1)
        self.assertEqual(self.queue["status"],"cancelled")
        self.assertEqual(done.headers["cache-control"],"no-store")
        # Cancellation remains pending in CRM until later *read-only*
        # reconciliation confirms the exact remote result and revokes approval.
        self.assertEqual(self.db.execute("SELECT state FROM personal_email_handoff_intents").fetchone()[0],"cancel_requested")

    def test_legacy_unauthenticated_cancel_blocked_even_when_outbound_enabled(self):
        with patch.object(BRIDGE,"_crm_state",return_value=True):
            res=self.client.post("/email/cancel",json={"msgid":self.msgid})
        self.assertEqual(res.status_code,403)
        self.assertEqual(self.cancel_count,0)

    def test_signed_request_wrong_body_approved_hash_or_message_id_rejected(self):
        self.assertEqual(self.request(digest="0"*64).status_code,401)
        self.assertEqual(self.request(msgid="<wrong@example.test>").status_code,401)
        orig=CANCEL.canonical(CANCEL.payload("EML-FICT",self.digest,self.msgid))
        changed=orig.replace(b'"EML-FICT"',b'"EML-OTHER"')
        self.assertEqual(self.request(body=changed).status_code,401)
        self.assertEqual(self.cancel_count,0)

    def test_already_sending_or_sent_is_not_cancellable(self):
        for state in ("sending","sent","failed","cancelled"):
            with self.subTest(state=state):
                self.queue["status"]=state
                result=self.request()
                self.assertEqual(result.status_code,409)
        self.assertEqual(self.cancel_count,0)

    def test_remote_job_tampering_blocks_cancel(self):
        for key,value in (("external_id","EML-FOREIGN"),
                          ("request_hash","a"*64),
                          ("msgid","<foreign@example.test>"),
                          ("mode","immediate"),
                          ("send_at_beijing","2035-11-16 18:00:00")):
            with self.subTest(field=key):
                before=self.queue[key];self.queue[key]=value
                self.assertEqual(self.request().status_code,409)
                self.queue[key]=before
        self.assertEqual(self.cancel_count,0)

    def test_wrong_owner_mailbox_binding_blocks_before_queue_access(self):
        self.db.execute("UPDATE email_outbox SET sales_owner_user_id='usr_alex'")
        self.db.commit()
        self.assertEqual(self.request().status_code,401)
        self.assertEqual(self.cancel_count,0)

    def test_outbound_account_disabled_is_not_a_cancel_barrier(self):
        self.db.execute("UPDATE channel_accounts SET enabled=0")
        self.db.commit()
        with patch.object(BRIDGE,"_crm_state",return_value=False):
            self.assertEqual(self.request().status_code,200)

    def test_wrong_formal_schema_cannot_cancel_and_hmac_is_noninterchangeable(self):
        self.db.execute("DROP TABLE personal_email_handoff_intents")
        self.db.commit()
        self.assertEqual(self.request().status_code,401)
        self.assertEqual(self.cancel_count,0)

    def test_cancel_race_unknown_is_not_falsely_successful(self):
        self.queue["status"]="pending"
        def race_cancel(msgid):
            self.queue["status"]="sending"
            return {"ok":False,"status":"not_cancelled"}
        with patch.object(BRIDGE.SOURCE.SVC,"schedule_cancel_result",race_cancel):
            res=self.request()
        self.assertEqual(res.status_code,409)
        self.assertEqual(res.json()["status"],"needs_reconcile")

    def test_actual_4180_client_HMAC_http_bridge_only_4193_no_alex(self):
        network=[]
        def mock(req:httpx.Request):
            network.append((req.method,req.url.port,req.url.path))
            self.assertEqual(req.url.port,4193)
            if req.url.path=="/health":
                return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                    "mailbox_id":"iris@lanjingchemical.com",
                    "account_isolated":True,"read_only":True,
                    "outbound_enabled":False})
            response=self.client.post(req.url.path,content=req.content,
                                       headers=dict(req.headers))
            return httpx.Response(response.status_code,content=response.content)
        result=CLIENT.request(self.db,self.uid,"EML-FICT",
                              transport=httpx.MockTransport(mock),key=KEY)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"],"cancel_acknowledged")
        self.assertTrue(result["requires_receipt_check"])
        self.assertEqual(self.cancel_count,1)
        self.assertEqual(network,[("GET",4193,"/health"),
            ("POST",4193,"/_internal/iris/cancel/EML-FICT")])

    def test_4180_client_cannot_cancel_foreign_or_missing_intent(self):
        def never(req):raise AssertionError("Denied before external HTTP")
        with self.assertRaises(CLIENT.PrivateCancelError):
            CLIENT.request(self.db,"usr_alex","EML-FICT",
                           transport=httpx.MockTransport(never),key=KEY)
        self.db.execute("DROP TABLE personal_email_handoff_intents")
        self.db.commit()
        with self.assertRaises(CLIENT.PrivateCancelError):
            CLIENT.request(self.db,self.uid,"EML-FICT",
                           transport=httpx.MockTransport(never),key=KEY)

    def test_4180_client_wrong_4193_health_stops_before_cancel(self):
        network=[]
        def spoof(req):
            network.append(req.url.path)
            return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                "mailbox_id":"alex@lanjingchemical.com",
                "account_isolated":True})
        with self.assertRaises(CLIENT.PrivateCancelError):
            CLIENT.request(self.db,self.uid,"EML-FICT",
                           transport=httpx.MockTransport(spoof),key=KEY)
        self.assertEqual(network,["/health"])
        self.assertEqual(self.cancel_count,0)

