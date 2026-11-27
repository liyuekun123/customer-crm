"""M6-45 two separate fictional durable ledgers + simulated 4193 protocol."""
from __future__ import annotations

import os
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import httpx
import multi_sales_mailbox as MAIL

import multi_sales_personal_handoff_m645 as HANDOFF
from test_multi_sales_m644_personal_lifecycle import SyntheticIrisLifecycleTests


class Fake4193:
    """Distinct durable SQLite, same external_id/request_hash semantics."""
    def __init__(self,path):
        self.conn=sqlite3.connect(path)
        self.conn.row_factory=sqlite3.Row
        self.conn.execute("""CREATE TABLE outgoing(
             external_id TEXT PRIMARY KEY,request_hash TEXT NOT NULL,
             mode TEXT NOT NULL,send_at_beijing TEXT NOT NULL,
             msgid TEXT NOT NULL UNIQUE,status TEXT NOT NULL,
             in_reply_to TEXT NOT NULL,references_json TEXT NOT NULL)""")
        self.conn.commit()
        self.scheduled_calls=0
        self.cancel_calls=0
        self.fail_after_write=False
        self.fail_before_write=False
        self.ack_missing_fields=False
        self.fail_job=False

    def job(self,external_id):
        if self.fail_job:raise ConnectionError("Synthetic 4193 offline")
        row=self.conn.execute("SELECT * FROM outgoing WHERE external_id=?",(external_id,)).fetchone()
        return {"ok":False,"status":"not_found"} if row is None else {"ok":True,**dict(row)}

    def schedule(self,payload):
        self.scheduled_calls+=1
        if self.fail_before_write:raise TimeoutError("Before enqueue")
        import json
        item={"external_id":payload["external_id"],"request_hash":payload["request_hash"],
              "send_at_beijing":payload["send_at_beijing"],"mode":"scheduled",
              "in_reply_to":payload.get("in_reply_to", ""),
              "references_json":json.dumps(payload.get("references") or []),
              "msgid":"<fict-durable-4193@example.test>","status":"scheduled"}
        try:
            self.conn.execute("""INSERT INTO outgoing
                (external_id,request_hash,send_at_beijing,mode,in_reply_to,
                 references_json,msgid,status)
                 VALUES(:external_id,:request_hash,:send_at_beijing,:mode,
                        :in_reply_to,:references_json,:msgid,:status)""",item)
            self.conn.commit()
        except sqlite3.IntegrityError:
            stored=self.job(payload["external_id"])
            if stored["request_hash"]!=payload["request_hash"]:
                return {"ok":False,"status":"idempotency_conflict"}
        if self.fail_after_write:raise TimeoutError("After durable enqueue")
        # Mirrors real 4193's short schedule_add_result: no send_at_beijing!
        return {"ok":True,"status":"scheduled","external_id":item["external_id"],
            "request_hash":item["request_hash"],"mode":"scheduled","msgid":item["msgid"]}

    def cancel(self,msgid):
        self.cancel_calls+=1
        count=self.conn.execute("UPDATE outgoing SET status='cancelled' WHERE msgid=? AND status='scheduled'",
                                (msgid,)).rowcount
        self.conn.commit()
        return {"ok":bool(count),"status":"cancelled" if count else "not_cancelled"}


class TwoLedgerAcceptanceTests(unittest.TestCase):
    def setUp(self):
        inner=SyntheticIrisLifecycleTests("test_human_approval_freezes_attachment_in_same_db_transaction")
        inner.setUp()
        self.inner=inner
        self.addCleanup(inner.doCleanups)
        self.db=inner.conn
        self.uid=inner.uid
        self.tmp=tempfile.TemporaryDirectory(prefix="m645_separate_4193_")
        self.addCleanup(self.tmp.cleanup)
        self.bridge=Fake4193(Path(self.tmp.name)/"separate_email_queue.db")
        self.addCleanup(self.bridge.conn.close)
        HANDOFF.install_fixture(self.db)
        inner.approve()
        inner.schedule()

    def prepare(self):return HANDOFF.prepare(self.db,self.uid,"EML-FICT")
    def handoff(self):return HANDOFF.handoff_once(self.db,self.uid,"EML-FICT",bridge=self.bridge)
    def reconcile(self):return HANDOFF.reconcile(self.db,self.uid,"EML-FICT",bridge=self.bridge)
    def local(self):return dict(self.db.execute(
        "SELECT * FROM personal_email_handoff_intents WHERE email_id='EML-FICT'").fetchone())

    def test_prepare_only_records_intent_never_touches_mailbox(self):
        r=self.prepare()
        self.assertTrue(r["new"])
        self.assertEqual(self.bridge.scheduled_calls,0)
        self.assertFalse(r["outbound_call_made"])
        self.assertFalse(self.prepare()["new"])
        self.assertEqual(self.local()["state"],"prepared")

    def test_only_one_enqueued_durable_job_and_exact_payload(self):
        self.prepare()
        first=self.handoff()
        self.assertEqual(first["state"],"accepted")
        self.assertEqual(self.handoff()["new_dispatch"],False)
        self.assertEqual(self.bridge.scheduled_calls,1)
        remote=self.bridge.job("EML-FICT")
        self.assertEqual(remote["request_hash"],self.inner.digest)
        self.assertEqual(remote["send_at_beijing"],"2035-11-15 09:00:00")
        self.assertEqual(self.local()["remote_msgid"],remote["msgid"])
        self.assertEqual(self.bridge.conn.execute("SELECT COUNT(*) FROM outgoing").fetchone()[0],1)

    def test_real_4180_account_transport_protocol_calls_only_mock_4193(self):
        """Actual EmailAccountTransport JSON/HTTP contract; zero real I/O."""
        requested=[]
        def backend(req:httpx.Request):
            requested.append((req.method,req.url.port,req.url.path))
            if req.url.port!=4193:
                raise AssertionError("Iris must never use Alex 4192")
            if req.url.path=="/health":
                return httpx.Response(200,json={"ok":True,"company_id":"LANJING",
                    "mailbox_id":"iris@lanjingchemical.com","account_isolated":True,
                    "read_only":False,"outbound_enabled":True})
            if req.method=="GET" and req.url.path.startswith("/email/jobs/"):
                res=self.bridge.job(req.url.path.rsplit("/",1)[-1])
                return httpx.Response(200 if res.get("ok") else 404,json=res)
            if req.url.path=="/email/schedule":
                data=json.loads(req.content)
                assert data["expected_sender"]=="iris@lanjingchemical.com"
                assert data["request_hash"]==self.inner.digest
                return httpx.Response(200,json=self.bridge.schedule(data))
            raise AssertionError("unexpected mailbox request path")
        transport=MAIL.EmailAccountTransport(
            transport=httpx.MockTransport(backend),allowed_ports={4193})
        uid=self.uid
        db=self.db
        class Adapter:
            def job(self,external_id):
                return transport.request(db,uid,"mail_iris_fake","GET",
                    "/email/jobs/"+external_id,allow_statuses={"not_found"})
            def schedule(self,payload):
                return transport.request(db,uid,"mail_iris_fake","POST",
                    "/email/schedule",payload)
        self.prepare()
        result=HANDOFF.handoff_once(db,uid,"EML-FICT",bridge=Adapter())
        self.assertEqual(result["state"],"accepted")
        self.assertEqual(self.bridge.scheduled_calls,1)
        self.assertEqual([port for method,port,path in requested if port!=4193],[])
        self.assertEqual([path for _,_,path in requested if path=="/email/schedule"],
                         ["/email/schedule"])

    def test_remote_accepts_then_timeout_no_duplicate_on_crash_recovery(self):
        self.prepare()
        self.bridge.fail_after_write=True
        self.assertEqual(self.handoff()["state"],"needs_reconcile")
        self.assertEqual(self.bridge.scheduled_calls,1)
        self.bridge.fail_after_write=False
        self.assertEqual(self.handoff()["new_dispatch"],False)
        result=self.reconcile()
        self.assertEqual(result["local_state"],"accepted")
        self.assertFalse(result["may_retry"])
        self.assertEqual(self.bridge.scheduled_calls,1)

    def test_timeout_before_network_still_never_blindly_retries(self):
        self.prepare()
        self.bridge.fail_before_write=True
        self.assertEqual(self.handoff()["state"],"needs_reconcile")
        self.bridge.fail_before_write=False
        self.assertEqual(self.reconcile()["remote_state"],"not_found")
        self.assertEqual(self.handoff()["new_dispatch"],False)
        self.assertEqual(self.bridge.scheduled_calls,1)

    def test_process_restart_reopens_local_intent_without_requeue(self):
        self.prepare()
        self.bridge.fail_after_write=True
        self.assertEqual(self.handoff()["state"],"needs_reconcile")
        self.bridge.fail_after_write=False
        with sqlite3.connect(self.inner.source.fixture.path) as fresh:
            fresh.row_factory=sqlite3.Row
            result=HANDOFF.reconcile(fresh,self.uid,"EML-FICT",bridge=self.bridge)
            self.assertEqual(result["local_state"],"accepted")
            repeat=HANDOFF.handoff_once(fresh,self.uid,"EML-FICT",bridge=self.bridge)
            self.assertFalse(repeat["new_dispatch"])
        self.assertEqual(self.bridge.scheduled_calls,1)

    def test_post_ack_with_wrong_request_hash_is_not_accepted(self):
        class Spoof4193(Fake4193):
            def schedule(self,payload):
                result=super().schedule(payload)
                self.conn.execute("UPDATE outgoing SET request_hash=?",("0"*64,))
                self.conn.commit()
                return result
        self.bridge.conn.close()
        self.bridge=Spoof4193(Path(self.tmp.name)/"different.sqlite")
        self.prepare()
        result=self.handoff()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"],"needs_reconcile")
        self.assertEqual(self.reconcile()["remote_state"],"conflict")

    def test_prior_remote_sending_or_sent_is_never_treated_as_new_queue(self):
        self.prepare()
        # A foreign process or earlier crash might have persisted an outcome
        # before this first local network call. The exact ID/hash is not
        # sufficient evidence to call it a newly accepted scheduled job.
        self.bridge.schedule({"external_id":"EML-FICT","request_hash":self.inner.digest,
             "send_at_beijing":"2035-11-15 09:00:00","in_reply_to":"","references":[]})
        self.bridge.conn.execute("UPDATE outgoing SET status='sent'")
        self.bridge.conn.commit()
        old_calls=self.bridge.scheduled_calls
        result=self.handoff()
        self.assertEqual(result["state"],"needs_reconcile")
        self.assertFalse(result["new_dispatch"])
        self.assertEqual(self.bridge.scheduled_calls,old_calls)
        self.assertTrue(self.reconcile()["requires_manual_reconciliation"])

    def test_remote_changed_schedule_time_blocks_as_conflict(self):
        self.prepare()
        self.bridge.schedule({"external_id":"EML-FICT","request_hash":self.inner.digest,
             "send_at_beijing":"2035-11-16 15:30:00","in_reply_to":"","references":[]})
        result=self.handoff()
        self.assertEqual(result["state"],"needs_reconcile")
        self.assertEqual(self.reconcile()["remote_state"],"conflict")
        self.assertEqual(self.bridge.scheduled_calls,1)

    def test_lost_ack_without_persistent_sender_job_requires_reconcile(self):
        self.prepare()
        self.bridge.ack_missing_fields=True
        self.bridge.fail_job=True
        outcome=self.handoff()
        self.assertEqual(outcome["state"],"needs_reconcile")
        self.bridge.fail_job=False
        self.assertEqual(self.reconcile()["remote_state"],"not_found")
        self.assertEqual(self.bridge.scheduled_calls,0)

    def test_confirmed_cancel_revokes_crm_approval_and_remote_queue(self):
        self.prepare();self.handoff()
        result=HANDOFF.request_cancel(self.db,self.uid,"EML-FICT",bridge=self.bridge)
        self.assertEqual(result["local_state"],"cancelled")
        self.assertEqual(self.bridge.cancel_calls,1)
        self.assertEqual(self.bridge.job("EML-FICT")["status"],"cancelled")
        self.assertEqual(self.inner.row()["approval_status"],"revoked")
        self.assertEqual(self.local()["state"],"cancelled")
        with self.assertRaises(HANDOFF.HandoffError):
            HANDOFF.request_cancel(self.db,self.uid,"EML-FICT",bridge=self.bridge)

    def test_4193_cancel_timeout_is_unknown_not_falsely_revoked(self):
        self.prepare();self.handoff()
        real=self.bridge.cancel
        def broken(msgid):
            real(msgid)
            raise TimeoutError("cancel ack lost")
        self.bridge.cancel=broken
        result=HANDOFF.request_cancel(self.db,self.uid,"EML-FICT",bridge=self.bridge)
        self.assertEqual(result["state"],"cancel_requested")
        self.assertEqual(self.inner.row()["approval_status"],"approved")
        self.assertEqual(self.reconcile()["local_state"],"cancelled")
        self.assertEqual(self.inner.row()["approval_status"],"revoked")

    def test_alex_cannot_handoff_or_cancel_Iris_personal_job(self):
        self.prepare()
        with self.assertRaises(Exception):HANDOFF.handoff_once(self.db,"usr_alex","EML-FICT",bridge=self.bridge)
        self.assertEqual(self.bridge.scheduled_calls,0)
        self.handoff()
        with self.assertRaises(Exception):HANDOFF.request_cancel(self.db,"usr_alex","EML-FICT",bridge=self.bridge)
        self.assertEqual(self.bridge.cancel_calls,0)

    def test_approved_attachment_changed_blocks_before_any_mail_request(self):
        self.prepare()
        self.inner.source.path.write_bytes(b"%PDF-1.7\nDIFFERENT CONTENT")
        with self.assertRaises(Exception):self.handoff()
        self.assertEqual(self.bridge.scheduled_calls,0)

    def test_production_test_flag_off_forbids_every_queue_transition(self):
        self.prepare()
        from unittest.mock import patch
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(Exception):self.handoff()
            with self.assertRaises(Exception):self.reconcile()
        self.assertEqual(self.bridge.scheduled_calls,0)

