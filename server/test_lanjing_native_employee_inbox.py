"""Native 4180 multi-account IMAP rollout; all records are synthetic.

Tests the REAL background worker with per-account SQLite leases and fake
4193 IMAP; no external mailbox is read and no real customer is touched.
"""
from __future__ import annotations
import os
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import multi_sales_inbound_pipeline as PIPE
import multi_sales_inbound_worker as WORKER
import multi_sales_inbound_review as REVIEW
import multi_sales_original_tools_m636 as TOOLS
from test_multi_sales_inbound_pipeline import AccountInboundPipelineTests


class NativeAccountIngestTests(unittest.TestCase):
    def setUp(self):
        source=AccountInboundPipelineTests("test_exact_thread_applied_only_to_correct_account")
        source.setUp()
        self.addCleanup(source.tearDown)
        self.source=source
        self.tmp=tempfile.TemporaryDirectory(prefix="lanjing_native_inbox_")
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/"synthetic.sqlite"
        target=sqlite3.connect(self.path)
        source.c.backup(target)
        target.close()
        self.env=patch.dict(os.environ,{
            "CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_MULTI_USER_AUTH":"0",
            "CRM_NATIVE_EMPLOYEE_ROUTING":"1",
            "CRM_MULTI_INBOUND_APPLY_ENABLED":"1",
            "CRM_MULTI_INBOUND_WORKER_ENABLED":"1",
            "CRM_MULTI_INBOUND_ACCOUNT_IDS":"mail_b",
            "CRM_MULTI_INBOUND_STREAMS":"replies",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        WORKER._stop.clear()

    def conn(self):
        c=sqlite3.connect(self.path,timeout=10)
        c.row_factory=sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    def test_native_only_commissioned_account_is_polled(self):
        self.assertTrue(WORKER.enabled())
        transport=self.source.transport({
            "b":[self.source.reply("b",message="native-iris")],
            "c":[self.source.reply("c",message="uncommissioned-other")]})
        result=WORKER.tick(conn_factory=self.conn,transport=transport)
        self.assertEqual(len(result),1,result)
        self.assertEqual(result[0]["account_id"],"mail_b")
        self.assertEqual(result[0]["stream"],"replies")
        self.assertTrue(result[0]["ok"],result)
        self.assertEqual(result[0]["applied"],1)
        with self.conn() as c:
            self.assertEqual(c.execute(
                "SELECT mailbox_account_id FROM email_inbound").fetchone()[0],
                             "mail_b")
            self.assertEqual(c.execute(
                "SELECT status FROM customers WHERE id='C-b'").fetchone()[0],
                             "已回复")
            self.assertEqual(c.execute(
                "SELECT status FROM customers WHERE id='C-c'").fetchone()[0],
                             "待跟进")
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_account_sync_cursors "
                "WHERE account_id='mail_c'").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_account_message_receipts").fetchone()[0],1)
        self.assertEqual(WORKER.tick(conn_factory=self.conn,
                         transport=transport)[0]["applied"],0)

    def test_native_unmatched_inbox_goes_to_own_review_no_customer_mutation(self):
        unknown=self.source.reply("b",message="unknown-iris")
        unknown.pop("in_reply_to")
        result=WORKER.tick(conn_factory=self.conn,
            transport=self.source.transport({"b":[unknown]}))
        self.assertEqual(result[0]["applied"],0)
        self.assertEqual(result[0]["quarantined"],1)
        with self.conn() as c:
            review=c.execute(
                "SELECT account_id,assigned_user_id FROM email_account_inbound_review").fetchone()
            self.assertEqual(tuple(review),("mail_b","usr_b"))
            self.assertEqual(len(REVIEW.list_assigned(c,"usr_b")),1)
            self.assertEqual(len(REVIEW.list_assigned(c,"usr_c")),0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM email_inbound").fetchone()[0],0)
            self.assertEqual(c.execute(
                "SELECT status FROM customers WHERE id='C-b'").fetchone()[0],
                             "待跟进")

    def test_old_multi_user_flag_must_stay_disabled(self):
        with patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"0",
               "CRM_NATIVE_EMPLOYEE_ROUTING":"0"}):
            self.assertFalse(WORKER.enabled())
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_ACCOUNT_IDS":"*"}):
            self.assertFalse(WORKER.enabled())
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_ACCOUNT_IDS":""}):
            self.assertFalse(WORKER.enabled())
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_WORKER_ENABLED":"0"}):
            self.assertFalse(WORKER.enabled())
        with patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LUOKE"}):
            self.assertFalse(WORKER.enabled())

    def test_other_mailbox_cannot_call_native_processor_directly(self):
        with self.conn() as c:
            with self.assertRaises(PIPE.InboundApplyError):
                PIPE.process_batch(c,owner_user_id="usr_c",
                    account_id="mail_c",stream="replies",
                    transport=self.source.transport({"c":[self.source.reply("c")]}))
            self.assertEqual(c.execute(
                "SELECT COUNT(*) FROM email_account_message_receipts").fetchone()[0],0)

    def test_bounce_stream_disabled_even_if_worker_could_scan_it(self):
        result=WORKER.run_one(owner_user_id="usr_b",account_id="mail_b",
            stream="bounces",conn_factory=self.conn,
            transport=self.source.transport({"b":[]}))
        self.assertEqual(result["status"],"stream_not_commissioned")
        self.assertEqual(result["checked"],0) if "checked" in result else None

    def test_worker_failure_fences_cursor_before_bad_uid(self):
        first=self.source.reply("b",uid="11",message="native-good")
        unreadable={"uid":"12","kind":"error","error":"synthetic-broken-imap"}
        results=WORKER.tick(conn_factory=self.conn,
            transport=self.source.transport({"b":[first,unreadable]}))
        self.assertEqual(len(results),1)
        self.assertFalse(results[0]["ok"])
        with self.conn() as c:
            self.assertEqual(c.execute("""SELECT last_uid
                  FROM email_account_sync_cursors
                  WHERE account_id='mail_b' AND stream='replies'""").fetchone()[0],11)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE direction='in'").fetchone()[0],1)
        # Failed UID remains unread and can be safely retried; don't skip it.
        second=WORKER.tick(conn_factory=self.conn,
            transport=self.source.transport({"b":[first,unreadable]}))
        self.assertFalse(second[0]["ok"])
        with self.conn() as c:
            self.assertEqual(c.execute("""SELECT last_uid
                  FROM email_account_sync_cursors
                  WHERE account_id='mail_b' AND stream='replies'""").fetchone()[0],11)


    def test_native_verified_bounce_stream_is_owner_scoped_and_idempotent(self):
        bounce={"uid":"11","kind":"bounce","bounces":[{
            "original_message_id":"<out-b@lanjing.test>",
            "recipient":"bbuyer@example.test",
            "original_recipient_confirmed":True,
            "action":"failed","status_code":"5.1.1",
            "diagnostic":"550 5.1.1 user unknown",
            "bounced_at":"2026-11-03 10:00:00",
        }]}
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_STREAMS":"replies,bounces"}):
            first=WORKER.run_one(owner_user_id="usr_b",account_id="mail_b",
                stream="bounces",conn_factory=self.conn,
                transport=self.source.transport({"b":[bounce]}))
            self.assertTrue(first["ok"],first)
            self.assertEqual(first["status"],"complete")
            self.assertEqual(first["applied"],1)
            with self.conn() as c:
                row=c.execute("SELECT mailbox_account_id,match_status,recipient "
                    "FROM email_bounces").fetchone()
                self.assertEqual(tuple(row),("mail_b","applied","bbuyer@example.test"))
                contact=c.execute("SELECT is_do_not_send,verify_result FROM contacts "
                    "WHERE id='CT-b'").fetchone()
                self.assertEqual(contact["is_do_not_send"],1)
            second=WORKER.run_one(owner_user_id="usr_b",account_id="mail_b",
                stream="bounces",conn_factory=self.conn,
                transport=self.source.transport({"b":[bounce]}))
            self.assertTrue(second["ok"],second)
            self.assertEqual(second["checked"],0)
            with self.conn() as c:
                self.assertEqual(c.execute("SELECT COUNT(*) FROM email_bounces").fetchone()[0],1)
                self.assertEqual(c.execute("SELECT last_uid FROM email_account_sync_cursors "
                    "WHERE account_id='mail_b' AND stream='bounces'").fetchone()[0],11)

    def test_bounce_status_reports_only_the_commissioned_owner_stream(self):
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_STREAMS":"replies,bounces"}):
            own=TOOLS.bounce_status(self.source.c,"usr_b")
            other=TOOLS.bounce_status(self.source.c,"usr_c")
        self.assertTrue(own["enabled"])
        self.assertEqual(own["state"]["account_id"],"mail_b")
        self.assertFalse(other["enabled"])
        self.assertEqual(other["total"],0)


    def test_ai_reply_status_reports_shared_worker_and_personal_pending_queue(self):
        reply=self.source.reply("b",message="ai-status-iris")
        result=WORKER.tick(conn_factory=self.conn,
            transport=self.source.transport({"b":[reply]}))
        self.assertEqual(result[0]["applied"],1,result)
        worker={"enabled":True,"authorized":True,"running":True,
                "provider":{"mode":"codex","model":"synthetic","configured":True,
                            "enabled":True,"paused":False,"callable":True},
                "last_cycle":{"at":"2026-11-03 10:00:00","ok":True}}
        with self.conn() as c:
            with patch.object(TOOLS.AI_SYNC,"worker_status",return_value=worker):
                own=TOOLS.ai_reply_status(c,"usr_b")
                other=TOOLS.ai_reply_status(c,"usr_c")
        self.assertTrue(own["enabled"])
        self.assertEqual(own["provider"]["model"],"synthetic")
        self.assertEqual(len(own["pending"]),1)
        self.assertEqual(own["pending"][0]["customer_name"],"b Test Plastics")
        self.assertEqual(other["pending"],[])
        self.assertEqual(other["recent"],[])


    def test_stream_status_separates_actionable_reviews_from_retained_non_target_audit(self):
        for stream,uid,kind,sender in (
            ("replies",21,"bounce",None),("replies",22,"reply","buyer@example.test"),
            ("replies",25,"reply","alex@lanjingchemical.com"),
            ("replies",26,"reply","notification@email.meta.com"),
            ("bounces",23,"ignored",None),("bounces",24,"bounce",None)):
            self.source.c.execute("""INSERT INTO email_account_inbound_review(
                account_id,stream,folder,uidvalidity,uid,reason,evidence_json,
                status,created_at,assigned_user_id)
                VALUES('mail_b',?,'INBOX','gen-b',?,'synthetic',
                ?,'needs_review','2026-11-03 10:00:00','usr_b')""",
                (stream,uid,json.dumps({"kind":kind,"from_addr":sender})))
        self.source.c.commit()
        with patch.dict(os.environ,{"CRM_MULTI_INBOUND_STREAMS":"replies,bounces"}):
            replies=TOOLS.reply_status(self.source.c,"usr_b")
            bounces=TOOLS.bounce_status(self.source.c,"usr_b")
        self.assertEqual(replies["pending_inbound_review"],1)
        self.assertEqual(replies["non_target_retained_for_audit"],3)
        self.assertEqual(bounces["pending_inbound_review"],1)
        self.assertEqual(bounces["non_target_retained_for_audit"],1)


if __name__=="__main__":unittest.main()
