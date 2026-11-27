import datetime
import os
import tempfile
import unittest

import db
import scheduled_overdue_watchdog as SOW


class ScheduledOverdueWatchdogTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="scheduled-overdue-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.now = datetime.datetime(2026, 10, 2, 12, 0, 0)
        stamp = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-SOW','Overdue Co','跟进中',?,?)""",
            (stamp, stamp),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _email(self, planned_minutes_ago=20):
        planned = (
            self.now - datetime.timedelta(minutes=planned_minutes_ago)
        ).strftime("%Y-%m-%d %H:%M:%S")
        scheduled = (
            self.now - datetime.timedelta(minutes=30)
        ).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,send_at_beijing,
                 status,approval_status,content_hash,approved_content_hash,
                 approved_at,approved_by,scheduled_at,email_mcp_msgid,
                 created_at,updated_at
               ) VALUES(
                 'EML-SOW','CUS-SOW','buyer@example.com','S','B',?,
                 'scheduled','approved','h','h',?,'user',?,'mcp-1',?,?
               )""",
            (planned, scheduled, scheduled, scheduled, scheduled),
        )
        self.conn.commit()

    def test_inside_grace_does_not_alert(self):
        self._email(planned_minutes_ago=10)
        out = SOW.reconcile(self.conn, now=self.now, grace_minutes=15)
        self.conn.commit()
        self.assertEqual(out["active"], 0)

    def test_overdue_schedule_creates_one_notice_without_retry(self):
        self._email(planned_minutes_ago=20)
        first = SOW.reconcile(self.conn, now=self.now, grace_minutes=15)
        self.conn.commit()
        second = SOW.reconcile(self.conn, now=self.now, grace_minutes=15)
        self.conn.commit()
        self.assertEqual(first["active"], 1)
        self.assertEqual(len(first["created"]), 1)
        self.assertEqual(second["created"], [])
        self.assertEqual(len(second["unchanged"]), 1)
        self.assertFalse(first["auto_retry"])
        row = self.conn.execute(
            "SELECT status,sent_at FROM email_outbox WHERE id='EML-SOW'"
        ).fetchone()
        self.assertEqual(row["status"], "scheduled")
        self.assertIsNone(row["sent_at"])

    def test_notice_resolves_when_sent_result_arrives(self):
        self._email(planned_minutes_ago=20)
        SOW.reconcile(self.conn, now=self.now, grace_minutes=15)
        sent = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """UPDATE email_outbox
               SET status='sent',sent_at=?,smtp_status='sent'
               WHERE id='EML-SOW'""",
            (sent,),
        )
        out = SOW.reconcile(self.conn, now=self.now, grace_minutes=15)
        self.conn.commit()
        self.assertEqual(out["active"], 0)
        self.assertEqual(len(out["resolved"]), 1)

    def test_whatsapp_overdue_schedule_is_detected(self):
        planned = (
            self.now - datetime.timedelta(minutes=25)
        ).strftime("%Y-%m-%d %H:%M:%S")
        scheduled = (
            self.now - datetime.timedelta(minutes=30)
        ).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,approved_content_hash,
                 approved_at,approved_by,bridge_task_id,scheduled_at,
                 created_at,updated_at
               ) VALUES(
                 'WAO-SOW','CUS-SOW','Buyer','+15550002222','hello',?,
                 'auto_send','scheduled','approved','h','h',?,'user','bridge-1',?,?,?
               )""",
            (planned, scheduled, scheduled, scheduled, scheduled),
        )
        self.conn.commit()
        snap = SOW.snapshot(conn=self.conn, now=self.now, grace_minutes=15)
        self.assertEqual(snap["count"], 1)
        self.assertEqual(snap["whatsapp_count"], 1)


if __name__ == "__main__":
    unittest.main()
