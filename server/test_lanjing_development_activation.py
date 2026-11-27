"""Approval-only customer activation and genuine send-triggered follow-up tests."""
import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import lanjing_development_activation_service as ACT
import lanjing_development_followup_service as FOLLOW


class LanjingDevelopmentUnitTests(unittest.TestCase):
    def test_explicit_buyer_referral_preferred_to_generic_inbox(self):
        data={"contacts":[
            {"legacy_contact_id":"CON-A","role":"Generic office",
             "email_addresses":["info@example.com"],"legacy_is_do_not_send":0},
            {"legacy_contact_id":"CON-B","role":"Purchasing Manager",
             "email_addresses":["buyer@example.com"],"legacy_is_do_not_send":0,
             "legacy_email_status":"采购负责人直接回复并转介"},
            {"legacy_contact_id":"CON-C","role":"CEO",
             "email_addresses":["blocked@example.com"],"legacy_is_do_not_send":1},
        ]}
        with patch.object(ACT.FIRST,"_restriction_errors",return_value=[]):
            choice=ACT.contact_choice(data,{"id":"CUS-001"})
        self.assertEqual(choice[1],"CON-B")
        self.assertEqual(choice[2],"buyer@example.com")
        self.assertTrue(choice[3])

    def test_legacy_sales_referral_is_not_cold_contact_even_as_only_route(self):
        history={"contacts":[
            {"legacy_contact_id":"CON-SYN-SALES","role":"Procurement",
             "email_addresses":["sales@example.com"],
             "legacy_is_do_not_send":0}]}
        with patch.object(ACT.FIRST,"_restriction_errors",return_value=[]):
            self.assertIsNone(ACT.contact_choice(history,{"id":"CUS-001"}))

    def test_review_slots_are_genuine_working_days(self):
        current=dt.datetime(2026,10,22,10,0,tzinfo=ZoneInfo("Asia/Shanghai"))
        slots=ACT.review_dates(current,7)
        self.assertEqual(len(slots),7)
        self.assertTrue(slots[0].startswith("2026-10-22 "))
        self.assertTrue(all(dt.date.fromisoformat(x[:10]).weekday()<5 for x in slots))
        self.assertEqual(len(set(slots)),7)


class LanjingFollowupScheduleTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE customers(id TEXT PRIMARY KEY,country TEXT,tz TEXT);
            CREATE TABLE tasks(id TEXT PRIMARY KEY,customer_id TEXT,action TEXT,
                due_date TEXT,kind TEXT,priority TEXT,status TEXT,is_send INTEGER,
                task_type TEXT,processing_state TEXT,requires_approval INTEGER,
                note TEXT,created_at TEXT,updated_at TEXT);
            CREATE TABLE email_outbox(id TEXT PRIMARY KEY,customer_id TEXT,status TEXT,
                sent_at TEXT,smtp_message_id TEXT,ai_metadata_json TEXT,task_id TEXT);
            INSERT INTO customers VALUES('CUS-0001','India','Asia/Kolkata');
            INSERT INTO email_outbox(id,customer_id,status,sent_at,smtp_message_id,ai_metadata_json)
              VALUES('EML-0001','CUS-0001','awaiting_approval',NULL,NULL,
                     '{"workflow":"lanjing-development-activation-v1"}');
        """)
        self.p1=patch.object(FOLLOW.FIRST,"_scope")
        self.p2=patch.object(FOLLOW,"_stopped",return_value=False)
        self.p1.start()
        self.p2.start()
        self.p3=patch.object(FOLLOW.CADENCE_OWNER,"decision",
                             return_value={"owner":"lanjing"})
        self.p3.start()
        self.addCleanup(self.p3.stop)

        self.addCleanup(self.p1.stop)
        self.addCleanup(self.p2.stop)
        self.addCleanup(self.conn.close)

    def test_approval_draft_must_never_start_followup_schedule(self):
        result=FOLLOW.reconcile(self.conn)
        self.assertEqual(result["created"],[])
        self.assertFalse(result["sent"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],0)

    def test_sent_makes_next_step_once_and_later_steps_depend_on_sent(self):
        self.conn.execute(
            "UPDATE email_outbox SET status='sent',sent_at='2026-10-22 11:00:00',"
            "smtp_message_id='<first@lanjingchemical.com>' WHERE id='EML-0001'")
        first=FOLLOW.reconcile(self.conn)
        self.assertEqual(len(first["created"]),1)
        self.assertEqual(first["created"][0]["stage"],2)
        self.assertEqual(FOLLOW.reconcile(self.conn)["created"],[])
        tid=first["created"][0]["task_id"]
        self.conn.execute(
            """INSERT INTO email_outbox(id,customer_id,status,sent_at,smtp_message_id,
                 ai_metadata_json,task_id) VALUES(?,?,?,?,?,?,?)""",
            ("EML-0002","CUS-0001","sent","2026-10-28 15:00:00",
             "<second@lanjingchemical.com>",json.dumps({"workflow":FOLLOW.VERSION}),tid))
        second=FOLLOW.reconcile(self.conn)
        self.assertEqual(len(second["created"]),1)
        self.assertEqual(second["created"][0]["stage"],3)
        self.assertEqual(FOLLOW.reconcile(self.conn)["created"],[])

    def test_reply_or_suppression_cancels_open_cadence(self):
        self.conn.execute(
            "UPDATE email_outbox SET status='sent',sent_at='2026-10-22 11:00:00',"
            "smtp_message_id='<first@lanjingchemical.com>'"
            " WHERE id='EML-0001'")
        FOLLOW.reconcile(self.conn)
        with patch.object(FOLLOW,"_stopped",return_value=True):
            halted=FOLLOW.reconcile(self.conn)
        self.assertEqual(len(halted["stopped"]),1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status='open'").fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
