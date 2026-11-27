"""Regress global 09:00-16:00 business-hours safety on an isolated CRM copy."""
import datetime as dt
import sqlite3
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo
import email_local_hours_policy as H
import aq04g_send_time_refresh as REF
import email_outbox_service as EOS
import email_bounce_contact_recovery as BCR
import router_email as ROUTER
import db as DB
from scripts.global_local_hours_fix_massolkem import fix, QA, ROOT
BASE=ROOT/"backups/global_local_hours_20261023_220704/lanjing_before.db"
BJ=ZoneInfo("Asia/Shanghai")

class BusinessHourPolicyTests(unittest.TestCase):
    def setUp(self):
        source=sqlite3.connect("file:"+str(BASE)+"?mode=ro",uri=True)
        target=sqlite3.connect(str(QA))
        source.backup(target);source.close();target.close()

    def connect(self):
        c=sqlite3.connect(str(QA));c.row_factory=sqlite3.Row;return c

    def test_taskless_bounce_recovery_is_development(self):
        c=self.connect()
        row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-0096'").fetchone())
        self.assertIsNone(row["task_id"])
        self.assertTrue(H.is_development(row))
        for action in ("send_now","send_now_expired"):
            self.assertTrue(any("禁止立即发送" in z for z in H.plan_errors(c,row,action)))
        self.assertTrue(any("缺少" in z for z in H.plan_errors(c,row,"schedule")))
        c.close()

    def test_real_reply_does_not_require_cold_outreach_policy(self):
        c=self.connect()
        row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-0095'").fetchone())
        self.assertFalse(H.is_development(row))
        self.assertEqual(H.plan_errors(c,row,"send_now"),[])
        c.close()

    def test_india_schedule_avoids_friday_evening(self):
        c=self.connect()
        cust=dict(c.execute("SELECT * FROM customers WHERE id='CUS-0035'").fetchone())
        ref=dt.datetime(2026,10,23,22,2,tzinfo=BJ)
        p=H.next_plan(cust,ref=ref)
        self.assertEqual(p["send_local"],"2026-10-26 09:00")
        self.assertEqual(p["send_at_beijing"],"2026-10-26 11:30")
        row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-0096'").fetchone())
        row["send_at_beijing"]=p["send_at_beijing"]
        self.assertEqual(H.plan_errors(c,row,"schedule",ref=ref),[])
        row["send_at_beijing"]="2026-10-23 22:02"
        self.assertTrue(H.plan_errors(c,row,"schedule",ref=ref))
        c.close()

    def test_approved_mail_is_replanned_without_sending_or_duplicate(self):
        c=self.connect()
        old=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-0096'").fetchone())
        n=c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0]
        c.close()
        applied=fix(QA,apply=True,ref=dt.datetime(2026,10,23,22,2,tzinfo=BJ))
        self.assertFalse(applied["sent"])
        self.assertFalse(applied["scheduled"])
        c=self.connect()
        new=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-0096'").fetchone())
        self.assertEqual(new["send_at_beijing"],"2026-10-26 11:30")
        self.assertEqual(new["status"],"awaiting_approval")
        self.assertIsNone(new["approved_at"])
        self.assertEqual(new["body_text"],old["body_text"])
        self.assertEqual(new["to_addr"],old["to_addr"])
        self.assertEqual(new["content_hash"],EOS.compute_content_hash(new))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],n)
        c.close()
        self.assertTrue(fix(QA,apply=True)["already_planned"])

    def test_missing_time_can_be_refreshed_but_not_durable_job(self):
        c=self.connect()
        row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-0096'").fetchone())
        with self.assertRaises(ValueError):
            REF.refresh(c,row["id"],row["content_hash"],"scheduled")
        result=REF.refresh(c,row["id"],row["content_hash"],"not_found",
                           ref=dt.datetime(2026,10,23,22,2,tzinfo=BJ))
        self.assertEqual(result["send_at_beijing"],"2026-10-26 11:30")
        newer=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-0096'").fetchone())
        self.assertEqual(newer["status"],"awaiting_approval")
        self.assertNotEqual(newer["content_hash"],row["content_hash"])
        c.rollback();c.close()

    def test_missing_country_fails_closed(self):
        c=self.connect()
        c.execute("UPDATE customers SET country=NULL,tz=NULL WHERE id='CUS-0035'")
        row=dict(c.execute("SELECT * FROM email_outbox WHERE id='EML-0096'").fetchone())
        self.assertTrue(H.plan_errors(c,row,"schedule"))
        c.rollback();c.close()

    def test_new_replacement_contact_draft_gets_real_customer_plan(self):
        c=self.connect()
        rec=c.execute(
            "SELECT * FROM email_bounce_contact_recovery WHERE old_outbox_id='EML-0068' LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(rec)
        c.execute("INSERT INTO contacts(id,customer_id,email) VALUES(?,?,?)",
                  ("CON-QA-NEW","CUS-0035","new-contact.qa@bulbul.in"))
        ident=BCR._create_replacement_draft(
            c,dict(rec),{"id":"CON-QA-NEW","email":"new-contact.qa@bulbul.in"},"invalid_mailbox")
        created=dict(c.execute("SELECT * FROM email_outbox WHERE id=?",(ident,)).fetchone())
        self.assertTrue(created["send_at_beijing"])
        self.assertEqual(created["status"],"awaiting_approval")
        self.assertIsNone(created["sent_at"])
        self.assertEqual(H.plan_errors(c,created,"approve"),[])
        c.rollback();c.close()

    def test_manual_draft_without_task_gets_business_hour_plan(self):
        def qa_conn():
            return DB.get_conn(str(QA))
        draft=ROUTER.EmailDraftIn(
            contact_id="CON-0091",subject="Product information for new contact",
            body_text="This is an isolated test only. No transport.")
        with patch.object(ROUTER,"get_conn",side_effect=qa_conn):
            out=ROUTER.create_email_draft("CUS-0035",draft)
        c=self.connect()
        m=dict(c.execute("SELECT * FROM email_outbox WHERE id=?",(out["id"],)).fetchone())
        self.assertIsNone(m["task_id"])
        self.assertTrue(m["send_at_beijing"])
        self.assertEqual(m["status"],"awaiting_approval")
        self.assertEqual(H.plan_errors(c,m,"approve"),[])
        c.close()

if __name__=="__main__":
    unittest.main()
