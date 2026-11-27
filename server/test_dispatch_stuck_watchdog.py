import datetime
import os
import tempfile
import unittest

import db
import dispatch_stuck_watchdog as DSW


class DispatchStuckWatchdogTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="dispatch-stuck-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.now = datetime.datetime(2026, 10, 2, 12, 0, 0)
        stamp = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-DSW','Dispatch Co','跟进中',?,?)""",
            (stamp, stamp),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _email(self, stuck_minutes=15):
        updated = (
            self.now - datetime.timedelta(minutes=stuck_minutes)
        ).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_content_hash,approved_at,approved_by,
                 created_at,updated_at
               ) VALUES(
                 'EML-DSW','CUS-DSW','buyer@example.com','S','B',
                 'sending','approved','h','h',?,'user',?,?
               )""",
            (updated, updated, updated),
        )
        self.conn.commit()

    def test_inside_grace_does_not_alert(self):
        self._email(stuck_minutes=5)
        out = DSW.reconcile(self.conn, now=self.now, grace_minutes=10)
        self.conn.commit()
        self.assertEqual(out["active"], 0)

    def test_stuck_sending_creates_one_notice_without_retry(self):
        self._email(stuck_minutes=15)
        first = DSW.reconcile(self.conn, now=self.now, grace_minutes=10)
        self.conn.commit()
        second = DSW.reconcile(self.conn, now=self.now, grace_minutes=10)
        self.conn.commit()
        self.assertEqual(first["active"], 1)
        self.assertEqual(len(first["created"]), 1)
        self.assertEqual(second["created"], [])
        self.assertEqual(len(second["unchanged"]), 1)
        self.assertFalse(first["auto_retry"])
        row = self.conn.execute(
            "SELECT status,sent_at FROM email_outbox WHERE id='EML-DSW'"
        ).fetchone()
        self.assertEqual(row["status"], "sending")
        self.assertIsNone(row["sent_at"])

    def test_notice_resolves_when_final_result_arrives(self):
        self._email(stuck_minutes=15)
        DSW.reconcile(self.conn, now=self.now, grace_minutes=10)
        sent = self.now.strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """UPDATE email_outbox
               SET status='sent',sent_at=?,smtp_status='sent'
               WHERE id='EML-DSW'""",
            (sent,),
        )
        out = DSW.reconcile(self.conn, now=self.now, grace_minutes=10)
        self.conn.commit()
        self.assertEqual(out["active"], 0)
        self.assertEqual(len(out["resolved"]), 1)

    def test_whatsapp_stuck_sending_is_detected(self):
        updated = (
            self.now - datetime.timedelta(minutes=18)
        ).strftime("%Y-%m-%d %H:%M:%S")
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,approved_content_hash,
                 approved_at,approved_by,created_at,updated_at
               ) VALUES(
                 'WAO-DSW','CUS-DSW','Buyer','+15550003333','hello',
                 '2026-10-02 11:30','auto_send','sending','approved',
                 'h','h',?,'user',?,?
               )""",
            (updated, updated, updated),
        )
        self.conn.commit()
        snap = DSW.snapshot(conn=self.conn, now=self.now, grace_minutes=10)
        self.assertEqual(snap["count"], 1)
        self.assertEqual(snap["whatsapp_count"], 1)


if __name__ == "__main__":
    unittest.main()
