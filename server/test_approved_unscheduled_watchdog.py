import datetime
import os
import tempfile
import unittest

import db
import approved_unscheduled_watchdog as AUW


class ApprovedUnscheduledWatchdogTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="approved-watch-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.now = datetime.datetime(2026, 10, 2, 12, 0, 0)
        stamp = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-AUW','Watchdog Co','跟进中',?,?)""",
            (stamp, stamp),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _email(self, approved_minutes_ago=10):
        approved = (
            self.now - datetime.timedelta(minutes=approved_minutes_ago)
        ).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,approved_at,approved_by,
                 created_at,updated_at
               ) VALUES(
                 'EML-AUW','CUS-AUW','buyer@example.com','S','B',
                 'approved','approved','h','h',?,'user',?,?
               )""",
            (approved, approved, approved),
        )
        self.conn.commit()

    def test_within_grace_does_not_alert(self):
        self._email(approved_minutes_ago=2)
        out = AUW.reconcile(self.conn, now=self.now, grace_minutes=5)
        self.conn.commit()
        self.assertEqual(out["active"], 0)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM crm_notifications").fetchone()[0],
            0,
        )

    def test_approved_unscheduled_creates_one_deduped_notice(self):
        self._email(approved_minutes_ago=10)
        first = AUW.reconcile(self.conn, now=self.now, grace_minutes=5)
        self.conn.commit()
        second = AUW.reconcile(self.conn, now=self.now, grace_minutes=5)
        self.conn.commit()

        self.assertEqual(first["active"], 1)
        self.assertEqual(len(first["created"]), 1)
        self.assertEqual(second["created"], [])
        self.assertEqual(len(second["unchanged"]), 1)
        row = self.conn.execute(
            """SELECT * FROM crm_notifications
               WHERE dedupe_key='approved-unscheduled:email:EML-AUW'"""
        ).fetchone()
        self.assertEqual(row["kind"], "approved_unscheduled")
        self.assertEqual(row["severity"], "warning")
        self.assertEqual(row["is_resolved"], 0)
        email = self.conn.execute(
            "SELECT status,scheduled_at,sent_at FROM email_outbox WHERE id='EML-AUW'"
        ).fetchone()
        self.assertEqual(email["status"], "approved")
        self.assertIsNone(email["scheduled_at"])
        self.assertIsNone(email["sent_at"])

    def test_notice_resolves_after_scheduling_without_dispatching(self):
        self._email(approved_minutes_ago=10)
        AUW.reconcile(self.conn, now=self.now, grace_minutes=5)
        scheduled = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """UPDATE email_outbox
               SET status='scheduled',scheduled_at=?,send_at_beijing=?
               WHERE id='EML-AUW'""",
            (scheduled, "2026-10-02 13:00"),
        )
        out = AUW.reconcile(self.conn, now=self.now, grace_minutes=5)
        self.conn.commit()

        self.assertEqual(out["active"], 0)
        self.assertEqual(len(out["resolved"]), 1)
        row = self.conn.execute(
            """SELECT is_resolved FROM crm_notifications
               WHERE dedupe_key='approved-unscheduled:email:EML-AUW'"""
        ).fetchone()
        self.assertEqual(row["is_resolved"], 1)

    def test_whatsapp_approved_unscheduled_is_detected(self):
        approved = (self.now - datetime.timedelta(minutes=8)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,approved_content_hash,
                 approved_at,approved_by,created_at,updated_at
               ) VALUES(
                 'WAO-AUW','CUS-AUW','Buyer','+15550001111','hello','2026-10-02 13:00',
                 'auto_send','approved','approved','h','h',?,'user',?,?
               )""",
            (approved, approved, approved),
        )
        self.conn.commit()
        snap = AUW.snapshot(conn=self.conn, now=self.now, grace_minutes=5)
        self.assertEqual(snap["count"], 1)
        self.assertEqual(snap["whatsapp_count"], 1)
        self.assertEqual(snap["email_count"], 0)


if __name__ == "__main__":
    unittest.main()
