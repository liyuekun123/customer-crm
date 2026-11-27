"""Sent-only archive reconciliation: exact Message-ID, exact recipients, never SMTP."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import db
import email_result_sync as SYNC
import email_result_service as ERS


class EmailArchiveReconciliationTests(unittest.TestCase):
    MESSAGE_ID="<archive-test-0280@lanjingchemical.com>"
    PARENT_ID="<parent-archive-test@lanjingchemical.com>"
    SUBJECT="Re: Polymer additive sourcing | Lanjing Chemical"
    RECIPIENT="sales@example-buyer.test"
    REQUEST_HASH="a"*64

    def setUp(self):
        temp=tempfile.TemporaryDirectory(prefix="email_archive_reconcile_")
        self.addCleanup(temp.cleanup)
        self.path=str(Path(temp.name)/"crm.sqlite")
        conn=db.get_conn(self.path)
        db.init_db(conn)
        now="2026-11-03 10:21:42"
        conn.execute(
            "INSERT INTO customers(id,name,status,created_at,updated_at) VALUES(?,?,?,?,?)",
            ("CUS-ARCHIVE","Synthetic archive customer","已回复",now,now))
        conn.execute(
            """INSERT INTO events(id,customer_id,channel,direction,event_type,
               occurred_at_bj,subject,body,source,source_hash,created_at)
               VALUES('EVT-ARCHIVE','CUS-ARCHIVE','email','out','客户邮件发送',
                      ?,?,'Synthetic sent event','test','archive-event',?)""",
            (now,self.SUBJECT,now))
        conn.execute(
            """INSERT INTO email_outbox(
                id,customer_id,to_addr,cc,subject,body_text,in_reply_to,references_json,
                status,approval_status,content_hash,approved_content_hash,email_mcp_msgid,
                smtp_message_id,smtp_status,archive_status,error,needs_attention,crm_event_id,
                created_at,updated_at,sent_at)
               VALUES('EML-0280','CUS-ARCHIVE',?,NULL,?,'Synthetic body',?,
                ?,'sent_archive_failed','approved',?,?, 'EML-0280',?,'sent','failed',
                'IMAP Sent APPEND timed out',1,'EVT-ARCHIVE',?,?,?)""",
            (self.RECIPIENT,self.SUBJECT,self.PARENT_ID,
             '["'+self.PARENT_ID+'"]',self.REQUEST_HASH,self.REQUEST_HASH,
             self.MESSAGE_ID,now,now,now))
        conn.commit()
        conn.close()

    def _conn(self):
        return db.get_conn(self.path)

    def _job(self,archive_status="archived",status="sent"):
        return {
            "ok":True,"status":status,"external_id":"EML-0280",
            "smtp_status":"sent","archive_status":archive_status,
            "smtp_message_id":self.MESSAGE_ID,"request_hash":self.REQUEST_HASH,
            "archive_retry_count":1,
        }

    def _sent_search(self,*,message_id=None,to=None,total=1,items=None):
        item={
            "folder":"Sent","uid":"242","message_id":message_id or self.MESSAGE_ID,
            "from":["Alex Li <alex@lanjingchemical.com>"],
            "to":[to or self.RECIPIENT],"cc":[],"subject":self.SUBJECT,
            "in_reply_to":self.PARENT_ID,"references":self.PARENT_ID,
        }
        return {"ok":True,"status":"history_search","total_matches":total,
                "truncated":False,"items":items if items is not None else [item]}

    def _snapshot(self):
        conn=self._conn()
        try:
            row=dict(conn.execute("SELECT * FROM email_outbox WHERE id='EML-0280'").fetchone())
            event_count=conn.execute("SELECT COUNT(*) FROM events WHERE id='EVT-ARCHIVE'").fetchone()[0]
            return row,event_count
        finally:
            conn.close()

    def test_archive_recovery_requires_exact_sent_match_and_never_calls_smtp(self):
        env=patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_MAILBOX_ID":"alex@lanjingchemical.com","CRM_MULTI_USER_AUTH":"0"})
        env.start();self.addCleanup(env.stop)
        with (
            patch.object(SYNC,"get_conn",side_effect=self._conn),
            patch.object(SYNC.EMC,"job",return_value=self._job()) as job,
            patch.object(SYNC.EMC,"history_search",return_value=self._sent_search()) as search,
            patch.object(SYNC.EMC,"send_now",create=True,
                         side_effect=AssertionError("archive repair must never send SMTP")) as send,
        ):
            result=SYNC.sync_one("EML-0280")
        self.assertTrue(result["ok"],result)
        self.assertTrue(result["changed"],result)
        self.assertEqual(result["status"],"sent")
        self.assertEqual(result["archive_status"],"archived")
        self.assertEqual(result["imap_folder"],"Sent")
        self.assertEqual(str(result["imap_uid"]),"242")
        job.assert_called_once_with("EML-0280")
        search.assert_called_once()
        send.assert_not_called()
        row,event_count=self._snapshot()
        self.assertEqual(row["status"],"sent")
        self.assertEqual(row["archive_status"],"archived")
        self.assertEqual(row["imap_folder"],"Sent")
        self.assertEqual(str(row["imap_uid"]),"242")
        self.assertIsNone(row["error"])
        self.assertEqual(row["needs_attention"],0)
        self.assertEqual(event_count,1,"existing sent event must not be duplicated")

    def test_wrong_sent_recipient_keeps_archive_failed_and_does_not_send(self):
        env=patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_MAILBOX_ID":"alex@lanjingchemical.com","CRM_MULTI_USER_AUTH":"0"})
        env.start();self.addCleanup(env.stop)
        with (
            patch.object(SYNC,"get_conn",side_effect=self._conn),
            patch.object(SYNC.EMC,"job",return_value=self._job()),
            patch.object(SYNC.EMC,"history_search",
                         return_value=self._sent_search(to="wrong@example.test")),
            patch.object(SYNC.ERS,"apply_archive_recovery_result",
                         side_effect=AssertionError("mismatched Sent copy must not be applied")),
            patch.object(SYNC.EMC,"send_now",create=True,
                         side_effect=AssertionError("no SMTP resend")),
        ):
            result=SYNC.sync_one("EML-0280")
        self.assertTrue(result["ok"])
        self.assertTrue(result["archive_repair_pending"])
        self.assertFalse(result["changed"])
        row,event_count=self._snapshot()
        self.assertEqual(row["status"],"sent_archive_failed")
        self.assertEqual(row["archive_status"],"failed")
        self.assertIsNone(row["imap_folder"])
        self.assertIsNone(row["imap_uid"])
        self.assertEqual(row["needs_attention"],1)
        self.assertEqual(event_count,1)

    def test_remote_archive_still_failed_is_deferred_without_sent_search(self):
        env=patch.dict(os.environ,{"CRM_ACTIVE_COMPANY":"LANJING",
            "CRM_MAILBOX_ID":"alex@lanjingchemical.com","CRM_MULTI_USER_AUTH":"0"})
        env.start();self.addCleanup(env.stop)
        with (
            patch.object(SYNC,"get_conn",side_effect=self._conn),
            patch.object(SYNC.EMC,"job",return_value=self._job(archive_status="failed",status="sent_archive_failed")),
            patch.object(SYNC.EMC,"history_search",
                         side_effect=AssertionError("do not search Sent until remote archive reports archived")),
            patch.object(SYNC.EMC,"send_now",create=True,
                         side_effect=AssertionError("no SMTP resend")),
        ):
            result=SYNC.sync_one("EML-0280")
        self.assertTrue(result["ok"])
        self.assertTrue(result["archive_repair_pending"])
        self.assertEqual(result["remote_archive_status"],"failed")
        row,event_count=self._snapshot()
        self.assertEqual(row["status"],"sent_archive_failed")
        self.assertEqual(row["archive_status"],"failed")
        self.assertEqual(event_count,1)

    def test_background_sync_polls_only_due_legacy_archive_failures(self):
        conn=self._conn()
        try:
            conn.execute(
                "INSERT INTO crm_users(id,username,display_name,role,status) VALUES('usr_iris_archive','iris_archive','Iris','sales','active')")
            conn.execute("""INSERT INTO email_outbox(id,customer_id,status,sales_owner_user_id,
                mailbox_account_id,created_at,updated_at) VALUES
                ('EML-ARCHIVE-OLD','CUS-ARCHIVE','sent_archive_failed',NULL,NULL,
                 '2000-01-01 00:00:00','2000-01-01 00:00:00'),
                ('EML-ARCHIVE-RECENT','CUS-ARCHIVE','sent_archive_failed',NULL,NULL,
                 '2099-01-01 00:00:00','2099-01-01 00:00:00'),
                ('EML-ARCHIVE-IRIS','CUS-ARCHIVE','sent_archive_failed','usr_iris_archive',NULL,
                 '2000-01-01 00:00:00','2000-01-01 00:00:00')""")
            conn.commit()
        finally:
            conn.close()
        seen=[]
        with (
            patch.object(SYNC,"get_conn",side_effect=self._conn),
            patch.object(SYNC,"sync_one",side_effect=lambda eid:seen.append(eid) or {"ok":True,"changed":False}),
        ):
            result=SYNC._sync_all_unlocked()
        self.assertEqual(result["checked"],2,result)
        self.assertEqual(set(seen),{"EML-0280","EML-ARCHIVE-OLD"})
        self.assertNotIn("EML-ARCHIVE-RECENT",seen)
        self.assertNotIn("EML-ARCHIVE-IRIS",seen)


if __name__=="__main__":
    unittest.main()
