"""M6-52 actual 4180 client + real Starlette 4193 route; two FAKE SQLite DBs."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient
from fastapi import HTTPException

import email_outbox_service as EOS
import iris_email_bridge as IRIS
import multi_sales_personal_enqueue_m652 as CONTRACT
import multi_sales_personal_job_receipt_m646 as RECEIPT
import multi_sales_personal_handoff_live_m652 as LIVE
import multi_sales_personal_writer_m651 as WRITER
from test_multi_sales_m645_handoff import Fake4193
from test_multi_sales_m651_single_writer import SingleFormalWriterFictionalTests

RECEIPT_KEY=hashlib.sha256(b"fictional-4193-receipt-key").digest()
ENQUEUE_KEY=hashlib.sha256(b"fictional-4193-enqueue-key").digest()


class RealRouteSeparateFictionalLedgers(unittest.TestCase):
    def setUp(self):
        initial=SingleFormalWriterFictionalTests(
            "test_exact_approval_freezes_binary_and_no_network_or_smtp")
        initial.setUp()
        self.addCleanup(initial.doCleanups)
        self.base=initial
        self.db=initial.database
        self.uid=initial.uid
        self.id="EML-FICT"
        self.hash=initial.hash
        self.temp=tempfile.TemporaryDirectory(prefix="m652_iris_4193_separate_")
        self.addCleanup(self.temp.cleanup)
        self.queue=Fake4193(Path(self.temp.name)/"real_separate_4193.sqlite")
        # Starlette's run_in_threadpool uses a separate worker thread, just
        # like the real 4193 scheduler. A default test SQLite connection
        # would raise ProgrammingError before any durable response is read.
        self.queue.conn.close()
        self.queue.conn=sqlite3.connect(
            Path(self.temp.name)/"real_separate_4193.sqlite",
            check_same_thread=False)
        self.queue.conn.row_factory=sqlite3.Row
        self.addCleanup(self.queue.conn.close)
        self.post_calls=0
        self.calls=[]

        def add_result(**payload):
            self.post_calls+=1
            return self.queue.schedule(payload)
        svc=SimpleNamespace(
            schedule_get_result=lambda ref:self.queue.job(ref),
            schedule_add_result=add_result,
            sched=SimpleNamespace(running=False))
        self.start(patch.object(IRIS,"SOURCE",SimpleNamespace(SVC=svc)))
        self.start(patch.object(IRIS,"CRM_DB",self.db))
        self.start(patch.object(CONTRACT,"keychain_key",return_value=ENQUEUE_KEY))
        self.start(patch.object(RECEIPT,"keychain_key",return_value=RECEIPT_KEY))
        self.start(patch.dict(os.environ,{
            "CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED":"1",
            "IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1",
            IRIS.SMTP_RELEASE_ENV:"1"}))
        self.browser=TestClient(IRIS.app)
        self.addCleanup(self.browser.close)

        def route(req):
            self.calls.append((req.method,req.url.port,req.url.path))
            if req.url.port!=4193:
                raise AssertionError("Iris 4193 must never touch Alex 4192")
            reply=self.browser.request(req.method,req.url.path,
                content=req.content,headers=dict(req.headers))
            try: body=reply.json()
            except ValueError:body={"ok":False}
            return httpx.Response(reply.status_code,json=body)
        self.transport=httpx.MockTransport(route)

    def start(self,patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def prepare(self):
        self.base.approve()
        return self.base.prepare()

    def dispatch(self):
        return LIVE.dispatch_once(self.db,self.uid,self.id,transport=self.transport,
            receipt_key=RECEIPT_KEY,enqueue_key=ENQUEUE_KEY)

    def reconcile(self):
        return LIVE.reconcile(self.db,self.uid,self.id,
            transport=self.transport,receipt_key=RECEIPT_KEY)

    def local(self):
        return dict(self.base.conn.execute(
            "SELECT * FROM personal_email_handoff_intents WHERE email_id=?",
            (self.id,)).fetchone())

    def test_signed_post_requires_existing_inflight_and_real_employee(self):
        self.prepare()
        row=self.base.row()
        payload=EOS.mcp_payload(row,include_schedule_time=True,conn=self.base.conn)
        payload["expected_sender"]=CONTRACT.IRIS
        data=CONTRACT.envelope(self.id,self.hash,row["send_at_beijing"],payload)
        raw=CONTRACT.canonical(data)
        path=CONTRACT.target(self.id)
        self.assertEqual(self.browser.post(path,content=raw).status_code,401)
        signature=CONTRACT.signed_headers(self.id,self.uid,raw,key=ENQUEUE_KEY)
        self.assertEqual(self.browser.post(path,content=raw,headers=signature).status_code,401)
        self.assertEqual(self.post_calls,0)
        self.assertEqual(self.browser.post("/email/schedule",json=payload).status_code,403)
        self.assertEqual(self.browser.post("/email/send",json=payload).status_code,403)
        self.base.conn.execute("UPDATE personal_email_handoff_intents SET state='in_flight' WHERE email_id=?",
                               (self.id,))
        self.base.conn.commit()
        stale=CONTRACT.signed_headers(self.id,self.uid,raw,
            timestamp=int(time.time())-90,key=ENQUEUE_KEY)
        self.assertEqual(self.browser.post(path,content=raw,headers=stale).status_code,401)
        other=CONTRACT.signed_headers(self.id,"usr_alex",raw,key=ENQUEUE_KEY)
        self.assertEqual(self.browser.post(path,content=raw,headers=other).status_code,401)
        tampered=raw.replace(b"Fictional quote",b"Fictional price")
        self.assertEqual(self.browser.post(path,content=tampered,headers=signature).status_code,401)
        self.assertEqual(self.post_calls,0)

    def test_success_one_remote_job_and_repeat_never_posts_again(self):
        self.prepare()
        completed=self.dispatch()
        self.assertTrue(completed["ok"])
        self.assertEqual(completed["state"],"accepted")
        self.assertEqual(self.post_calls,1)
        self.assertEqual(self.local()["state"],"accepted")
        self.assertEqual(self.base.row()["status"],"scheduled")
        self.assertEqual(self.base.row()["email_mcp_msgid"],
                         "<fict-durable-4193@example.test>")
        self.assertEqual(self.queue.conn.execute("SELECT count(*) FROM outgoing").fetchone()[0],1)
        again=self.dispatch()
        self.assertEqual(again["state"],"accepted")
        self.assertEqual(self.post_calls,1)
        self.assertTrue(all(p==4193 for _,p,_ in self.calls))
        self.assertEqual([p for method,_,p in self.calls if method=="POST"],
                         [CONTRACT.target(self.id)])

    def test_http_timeout_after_remote_commit_accepts_only_signed_get(self):
        self.prepare()
        self.queue.fail_after_write=True
        result=self.dispatch()
        self.assertEqual(result["state"],"accepted")
        self.assertEqual(self.queue.scheduled_calls,1)
        self.assertEqual(self.post_calls,1)
        self.assertEqual(self.queue.conn.execute("SELECT count(*) FROM outgoing").fetchone()[0],1)
        self.assertEqual(self.dispatch()["state"],"accepted")
        self.assertEqual(self.post_calls,1)

    def test_timeout_before_remote_commit_never_second_post(self):
        self.prepare()
        self.queue.fail_before_write=True
        result=self.dispatch()
        self.assertEqual(result["state"],"needs_reconcile")
        self.assertFalse(result["safe_to_auto_retry"])
        self.queue.fail_before_write=False
        self.assertEqual(self.dispatch()["state"],"needs_reconcile")
        self.assertEqual(self.reconcile()["state"],"needs_reconcile")
        self.assertEqual(self.post_calls,1)
        self.assertEqual(self.queue.conn.execute("SELECT count(*) FROM outgoing").fetchone()[0],0)

    def test_replayed_signed_post_4193_is_idempotent(self):
        self.prepare()
        self.base.conn.execute("""UPDATE personal_email_handoff_intents
            SET state='in_flight' WHERE email_id=?""",(self.id,))
        self.base.conn.commit()
        row=self.base.row()
        request=EOS.mcp_payload(row,include_schedule_time=True,conn=self.base.conn)
        request["expected_sender"]=CONTRACT.IRIS
        body=CONTRACT.canonical(CONTRACT.envelope(
            self.id,self.hash,row["send_at_beijing"],request))
        path=CONTRACT.target(self.id)
        signed=CONTRACT.signed_headers(self.id,self.uid,body,key=ENQUEUE_KEY)
        first=self.browser.post(path,content=body,headers=signed)
        again=self.browser.post(path,content=body,headers=signed)
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(again.status_code,200,again.text)
        self.assertFalse(first.json()["durable_replay"])
        self.assertTrue(again.json()["durable_replay"])
        self.assertEqual(self.post_calls,1)
        self.assertEqual(self.queue.conn.execute(
            "SELECT count(*) FROM outgoing").fetchone()[0],1)

    def test_wrong_scheduled_time_in_remote_job_fails_closed(self):
        self.prepare()
        request=EOS.mcp_payload(self.base.row(),include_schedule_time=True,conn=self.base.conn)
        request["send_at_beijing"]="2035-11-15 10:00:00"
        self.queue.schedule(request)
        outcome=self.dispatch()
        self.assertEqual(outcome["state"],"needs_reconcile")
        self.assertEqual(self.post_calls,0)

    def test_accepted_job_later_sent_requires_separate_delivery_reconciliation(self):
        self.prepare()
        self.assertEqual(self.dispatch()["state"],"accepted")
        self.queue.conn.execute("UPDATE outgoing SET status='sent' WHERE external_id=?",
                                (self.id,))
        self.queue.conn.commit()
        outcome=self.reconcile()
        self.assertEqual(outcome["state"],"accepted")
        self.assertFalse(outcome["ok"])
        self.assertTrue(outcome["requires_delivery_reconciliation"])
        self.assertEqual(self.post_calls,1)

    def test_existing_mismatched_hash_or_schedule_never_overwrites(self):
        self.prepare()
        original=self.base.row()
        payload=EOS.mcp_payload(original,include_schedule_time=True,conn=self.base.conn)
        payload["request_hash"]="e"*64
        self.queue.schedule(payload)
        result=self.dispatch()
        self.assertEqual(result["state"],"needs_reconcile")
        self.assertEqual(self.post_calls,0)
        self.assertEqual(self.base.row()["status"],"approved")
        self.assertEqual(self.queue.conn.execute("SELECT count(*) FROM outgoing").fetchone()[0],1)

    def test_already_sent_remote_stays_unreconciled_and_never_posted(self):
        self.prepare()
        payload=EOS.mcp_payload(self.base.row(),include_schedule_time=True,conn=self.base.conn)
        self.queue.schedule(payload)
        self.queue.conn.execute("UPDATE outgoing SET status='sent' WHERE external_id=?",(self.id,))
        self.queue.conn.commit()
        self.assertEqual(self.dispatch()["state"],"needs_reconcile")
        self.assertEqual(self.post_calls,0)

    def test_wrong_owner_and_disabled_gates_never_touch_private_mailbox(self):
        self.prepare()
        before=len(self.calls)
        with self.assertRaises(Exception):
            LIVE.dispatch_once(self.db,"usr_alex",self.id,transport=self.transport)
        self.assertEqual(len(self.calls),before)
        with patch.dict(os.environ,{"CRM_PERSONAL_ENQUEUE_RELEASE_ENABLED":"0"}):
            with self.assertRaises(HTTPException):self.dispatch()
        with patch.dict(os.environ,{"IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"0"}):
            self.assertEqual(self.browser.post(CONTRACT.target(self.id)).status_code,423)
        self.assertEqual(self.post_calls,0)

    def test_disconnection_from_private_get_never_posts(self):
        self.prepare()
        def offline(req):
            raise httpx.ConnectTimeout("fictional connection dropped")
        result=LIVE.dispatch_once(self.db,self.uid,self.id,
            transport=httpx.MockTransport(offline),receipt_key=RECEIPT_KEY,
            enqueue_key=ENQUEUE_KEY)
        self.assertEqual(result["state"],"prepared")
        self.assertIs(result["remote_post_attempted"],False)
        self.assertIs(result["retry_after_transport_recovers"],True)
        self.assertEqual(self.post_calls,0)
        self.assertEqual(self.local()["state"],"prepared")
        self.assertIsNone(self.local()["remote_msgid"])
        # A subsequent explicit human request can now complete normally;
        # the zero-effect preflight failure must not strand this version.
        recovered=self.dispatch()
        self.assertEqual(recovered["state"],"accepted")
        self.assertEqual(self.post_calls,1)

    def test_historical_unknown_handoff_never_rearms_from_empty_receipt(self):
        self.prepare()
        self.base.conn.execute("""UPDATE personal_email_handoff_intents
            SET state='needs_reconcile' WHERE email_id=?""",(self.id,))
        self.base.conn.commit()
        result=self.dispatch()
        self.assertEqual(result["state"],"needs_reconcile")
        self.assertFalse(result["safe_to_auto_retry"])
        self.assertEqual(self.post_calls,0)
        self.assertEqual(self.local()["state"],"needs_reconcile")
