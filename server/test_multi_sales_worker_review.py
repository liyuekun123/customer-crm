"""M6-05 fake two-employee E2E: durable worker lease, recovery and triage."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_inbound_worker as WORK
import multi_sales_inbound_review as REVIEW
import multi_sales_inbound_pipeline as PIPE
import router_email as API
from test_multi_sales_inbound_pipeline import AccountInboundPipelineTests


FLAGS={"CRM_MULTI_USER_AUTH":"1","CRM_MULTI_INBOUND_APPLY_ENABLED":"1",
       "CRM_MULTI_INBOUND_WORKER_ENABLED":"1"}


class WorkerReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="m6_05_worker_")
        self.path=str(Path(self.temp.name)/"fake.db")
        fixture=AccountInboundPipelineTests(methodName="test_flag_blocks_unsanctioned_pipeline")
        fixture.setUp()
        try:
            with sqlite3.connect(self.path) as target:
                fixture.c.backup(target)
        finally:
            fixture.tearDown()
        self.transport=fixture.transport
        self.reply=fixture.reply
        WORK._stop.clear()

    def tearDown(self):
        self.temp.cleanup()
        WORK._stop.clear()

    def conn(self):
        c=sqlite3.connect(self.path,timeout=10)
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    def one(self,suffix="b",records=None,stream="replies"):
        return WORK.run_one(
            owner_user_id="usr_"+suffix,account_id="mail_"+suffix,stream=stream,
            transport=self.transport(records or {}),
            conn_factory=self.conn,worker_id="fake-worker",
        )

    def test_disabled_flags_never_touch_inbound(self):
        with patch.dict(os.environ,{**FLAGS,"CRM_MULTI_INBOUND_WORKER_ENABLED":"0"}):
            x=self.one("b",{"b":[self.reply()]})
            self.assertEqual(x["status"],"disabled")
        c=self.conn()
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_account_sync_runs").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],0)
        finally:c.close()

    def test_two_staff_end_to_end_with_independent_sync_and_audit(self):
        with patch.dict(os.environ,FLAGS):
            a=self.one("b",{"b":[self.reply("b",message="b-mock")]})
            b=self.one("c",{"c":[self.reply("c",message="c-mock")]})
        self.assertEqual(a["status"],"complete",a)
        self.assertEqual(b["status"],"complete",b)
        c=self.conn()
        try:
            self.assertEqual(dict(c.execute(
                "SELECT account_id,last_uid FROM email_account_sync_cursors"
            ).fetchall()),{"mail_b":11,"mail_c":11})
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_inbound WHERE mailbox_account_id IS NOT NULL"
            ).fetchone()[0],2)
            self.assertEqual(dict(c.execute(
                "SELECT id,status FROM customers WHERE id in ('C-b','C-c')"
            ).fetchall()),{"C-b":"已回复","C-c":"已回复"})
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_account_sync_runs").fetchone()[0],2)
        finally:c.close()

    def test_same_mailbox_double_worker_excluded_and_expiry_recovers(self):
        with patch.dict(os.environ,FLAGS):
            token,err=WORK._acquire(self.conn,"usr_b","mail_b","replies",
                                    "INBOX","worker-one",300)
            self.assertTrue(token)
            self.assertIsNone(err)
            busy=self.one("b",{"b":[self.reply()]})
            self.assertEqual(busy["status"],"already_running")
            c=self.conn()
            c.execute("UPDATE email_account_sync_leases SET lease_expires_at=0 "
                      "WHERE account_id='mail_b'")
            c.commit();c.close()
            second=self.one("b",{"b":[self.reply()]})
            self.assertEqual(second["status"],"complete",second)
            WORK._finish(self.conn,account="mail_b",stream="replies",
                         folder="INBOX",token=token,
                         result={"ok":False,"error":"stale"})
        c=self.conn()
        try:
            row=c.execute("SELECT last_error FROM email_account_sync_leases "
                          "WHERE account_id='mail_b'").fetchone()
            self.assertIsNone(row[0])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],1)
        finally:c.close()

    def test_worker_rollback_when_lease_expires_during_apply(self):
        # Fake processor writes a receipt but leaves it uncommitted, while its
        # token expires. Fencing check must roll back all business effects.
        def fake_process(c,**kwargs):
            c.execute("UPDATE email_account_sync_leases SET lease_expires_at=0 "
                      "WHERE account_id='mail_b'")
            c.execute("UPDATE customers SET status='已回复' WHERE id='C-b'")
            return {"ok":True,"checked":1,"applied":1,"quarantined":0}
        with patch.dict(os.environ,FLAGS),patch.object(WORK.PIPE,"process_batch",side_effect=fake_process):
            result=self.one("b",{"b":[]})
        self.assertEqual(result["status"],"error")
        c=self.conn()
        try:self.assertEqual(c.execute("SELECT status FROM customers WHERE id='C-b'").fetchone()[0],"待跟进")
        finally:c.close()

    def _seed_held(self,account="mail_b",uid=11,from_addr="bbuyer@example.test"):
        c=self.conn()
        c.execute(
            """INSERT INTO email_account_inbound_review(
               account_id,stream,folder,uidvalidity,uid,reason,evidence_json)
               VALUES(?,'replies','INBOX','gen-b',?,'no_original_message_id',?)""",
            (account,uid,__import__("json").dumps({"kind":"reply","from_addr":from_addr,"subject":"Mock inquiry"})),
        )
        c.commit();c.close()

    def test_triage_ignore_link_and_audit_without_customer_side_effect(self):
        self._seed_held()
        c=self.conn()
        try:
            chosen=REVIEW.candidates(c,actor_user_id="usr_b",account_id="mail_b",
                    stream="replies",folder="INBOX",uidvalidity="gen-b",uid=11)
            self.assertEqual(len(chosen),1)
            self.assertEqual(chosen[0]["id"],"C-b")
            result=REVIEW.decide(c,actor_user_id="usr_b",account_id="mail_b",
                  stream="replies",folder="INBOX",uidvalidity="gen-b",uid=11,
                  action="link_existing",customer_id="C-b",reason="Exact verified known contact")
            c.commit()
            self.assertEqual(result["linked_customer_id"],"C-b")
            self.assertEqual(c.execute("SELECT status FROM customers WHERE id='C-b'").fetchone()[0],"待跟进")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE direction='in'").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_account_inbound_review_actions").fetchone()[0],1)
            with self.assertRaises(REVIEW.ReviewDecisionError):
                REVIEW.decide(c,actor_user_id="usr_b",account_id="mail_b",
                  stream="replies",folder="INBOX",uidvalidity="gen-b",uid=11,
                  action="ignore",reason="Repeat")
        finally:c.close()

    def test_transfer_review_does_not_transfer_customer_or_mailbox(self):
        self._seed_held()
        c=self.conn()
        try:
            with self.assertRaises(REVIEW.ReviewDecisionError):
                REVIEW.decide(c,actor_user_id="usr_c",account_id="mail_b",
                    stream="replies",folder="INBOX",uidvalidity="gen-b",uid=11,
                    action="ignore",reason="Unauthorized")
            a=REVIEW.decide(c,actor_user_id="usr_b",account_id="mail_b",
                stream="replies",folder="INBOX",uidvalidity="gen-b",uid=11,
                action="transfer",target_user_id="usr_c",reason="Ask colleague")
            self.assertEqual(a["target_user_id"],"usr_c")
            self.assertEqual(len(REVIEW.list_assigned(c,"usr_c")),1)
            REVIEW.decide(c,actor_user_id="usr_c",account_id="mail_b",
                stream="replies",folder="INBOX",uidvalidity="gen-b",uid=11,
                action="ignore",reason="Not relevant")
            c.commit()
            self.assertEqual(dict(c.execute("SELECT id,owner_user_id FROM customers")),
                             {"C-b":"usr_b","C-c":"usr_c"})
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_account_inbound_review_actions").fetchone()[0],2)
        finally:c.close()

    def test_tick_isolates_unverified_mailbox_without_halting_other_employee(self):
        with patch.dict(os.environ,FLAGS):
            c=self.conn()
            # Since M713, an inbound-only verified account may have
            # enabled=0 without losing its IMAP receive right. Losing the
            # verified identity is the actual inbound safety cutoff.
            c.execute("UPDATE channel_accounts SET verification_status='unverified' "
                      "WHERE id='mail_b'")
            c.commit();c.close()
            results=WORK.tick(conn_factory=self.conn,transport=self.transport({"c":[]}))
        self.assertEqual(len(results),2)
        self.assertTrue(all(item["account_id"]=="mail_c" for item in results))
        self.assertTrue(all(item["status"]=="complete" for item in results))
        c=self.conn()
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_account_sync_runs "
                                       "WHERE account_id='mail_b'").fetchone()[0],0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_account_sync_runs "
                                       "WHERE account_id='mail_c'").fetchone()[0],2)
        finally:c.close()

    def test_uid_error_preserves_last_success_and_retry(self):
        good=self.reply("b",uid="11",message="one")
        broken={"uid":"12","kind":"error","error":"mock temporary IMAP read error"}
        with patch.dict(os.environ,FLAGS):
            first=self.one("b",{"b":[good,broken]})
            self.assertEqual(first["status"],"partial_error",first)
            self.assertEqual(first["last_uid"],11)
            fixed=self.reply("b",uid="12",message="two")
            second=self.one("b",{"b":[good,fixed]})
            self.assertEqual(second["status"],"complete",second)
        c=self.conn()
        try:
            self.assertEqual(c.execute("SELECT last_uid FROM email_account_sync_cursors "
                        "WHERE account_id='mail_b' AND stream='replies'").fetchone()[0],12)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],2)
        finally:c.close()

    def test_signed_user_api_enforces_assignee_and_owner(self):
        self._seed_held()
        reqb=types.SimpleNamespace(state=types.SimpleNamespace(crm_user_id="usr_b"))
        reqc=types.SimpleNamespace(state=types.SimpleNamespace(crm_user_id="usr_c"))
        with patch.dict(os.environ,FLAGS), patch.object(API,"get_conn",side_effect=self.conn):
            self.assertEqual(len(API.my_mailbox_inbound_review("mail_b",reqb)["items"]),1)
            from fastapi import HTTPException
            with self.assertRaises(HTTPException):
                API.my_mailbox_inbound_review("mail_b",reqc)
            act=API.InboundReviewDecisionIn(stream="replies",folder="INBOX",uidvalidity="gen-b",
                  uid=11,action="transfer",reason="Review request",target_user_id="usr_c")
            self.assertTrue(API.decide_personal_inbound_review("mail_b",act,reqb)["ok"])
            self.assertEqual(len(API.my_delegated_inbound_reviews(reqc)["items"]),1)
            self.assertIn("usr_c",[x["id"] for x in API.inbound_review_transfer_users(reqb)["items"]])


if __name__=="__main__":
    unittest.main()
