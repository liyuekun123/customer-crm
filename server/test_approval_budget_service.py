import os
import tempfile
import unittest

import db
import approval_budget_service as ABS


class ApprovalBudgetServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="approval-budget-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-BUD','Budget Test','跟进中',?,?)""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_email(self, index: int, *, status="awaiting_approval", approval="awaiting_approval"):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                f"EML-BUD-{index:03d}", "CUS-BUD", f"b{index}@example.com",
                "Subject", "Body", status, approval, f"eh-{index}", now, now,
            ),
        )

    def add_wa(self, index: int, *, status="awaiting_approval", approval="awaiting_approval"):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                f"WAO-BUD-{index:03d}", "CUS-BUD", "Buyer",
                f"+1555000{index:04d}", "Hello", "2099-01-01 10:00",
                "auto_send", status, approval, f"wh-{index}", now, now,
            ),
        )

    def test_default_caps_are_expected_contract(self):
        self.assertEqual(ABS.TOTAL_CAP, 15)
        self.assertEqual(ABS.EMAIL_CAP, 10)
        self.assertEqual(ABS.WHATSAPP_CAP, 8)
        snap = ABS.snapshot(self.conn)
        self.assertEqual(snap["counts"], {"total": 0, "email": 0, "whatsapp": 0})
        self.assertEqual(snap["remaining"], {"total": 15, "email": 10, "whatsapp": 8})

    def test_email_cap_blocks_only_automatic_email_draft(self):
        for i in range(10):
            self.add_email(i)
        self.conn.commit()

        email = ABS.check(self.conn, "email")
        wa = ABS.check(self.conn, "whatsapp")
        self.assertFalse(email["allowed"])
        self.assertEqual(email["block_reason"], "email_pending_approval_cap")
        self.assertTrue(wa["allowed"])
        self.assertEqual(email["counts"]["total"], 10)
        self.assertEqual(email["remaining"]["email"], 0)

    def test_whatsapp_cap_blocks_only_automatic_whatsapp_draft(self):
        for i in range(8):
            self.add_wa(i)
        self.conn.commit()

        wa = ABS.check(self.conn, "whatsapp")
        email = ABS.check(self.conn, "email")
        self.assertFalse(wa["allowed"])
        self.assertEqual(wa["block_reason"], "whatsapp_pending_approval_cap")
        self.assertTrue(email["allowed"])
        self.assertEqual(wa["counts"]["total"], 8)

    def test_total_cap_blocks_both_channels(self):
        for i in range(10):
            self.add_email(i)
        for i in range(5):
            self.add_wa(i)
        self.conn.commit()

        email = ABS.check(self.conn, "email")
        wa = ABS.check(self.conn, "whatsapp")
        self.assertFalse(email["allowed"])
        self.assertFalse(wa["allowed"])
        self.assertEqual(email["block_reason"], "total_pending_approval_cap")
        self.assertEqual(wa["block_reason"], "total_pending_approval_cap")
        self.assertEqual(email["counts"]["total"], 15)
        self.assertEqual(email["remaining"]["total"], 0)

    def test_non_pending_rows_do_not_consume_budget(self):
        self.add_email(1, status="sent", approval="approved")
        self.add_email(2, status="cancelled", approval="awaiting_approval")
        self.add_wa(1, status="sent", approval="approved")
        self.conn.commit()

        snap = ABS.snapshot(self.conn)
        self.assertEqual(snap["counts"], {"total": 0, "email": 0, "whatsapp": 0})

    def test_require_slot_raises_at_channel_cap(self):
        for i in range(10):
            self.add_email(i)
        self.conn.commit()
        with self.assertRaises(ABS.ApprovalBudgetExceeded) as ctx:
            ABS.require_slot(self.conn, "email")
        self.assertEqual(
            ctx.exception.result["block_reason"],
            "email_pending_approval_cap",
        )


    def test_releasing_one_pending_approval_restores_capacity(self):
        for i in range(10):
            self.add_email(i)
        self.conn.commit()
        self.assertFalse(ABS.check(self.conn, "email")["allowed"])

        self.conn.execute(
            "UPDATE email_outbox SET status='cancelled' WHERE id='EML-BUD-000'"
        )
        self.conn.commit()

        snap = ABS.check(self.conn, "email")
        self.assertTrue(snap["allowed"])
        self.assertEqual(snap["counts"]["email"], 9)
        self.assertEqual(snap["remaining"]["email"], 1)


if __name__ == "__main__":
    unittest.main()
