import os
import sqlite3
import tempfile
import unittest

import db


class OutboxIdempotencyConstraintTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="outbox-idempotency-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-IDEM','Idempotency Test','跟进中',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO contacts(id,customer_id,name,email,whatsapp)
               VALUES('CON-IDEM','CUS-IDEM','Buyer','buyer@example.com','+15550001111')"""
        )
        for tid in ("TSK-IDEM-1", "TSK-IDEM-2", "TSK-IDEM-3", "TSK-IDEM-4"):
            self.conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,status,kind,is_send,created_at,updated_at
                   ) VALUES(?, 'CUS-IDEM','test','open','action',1,?,?)""",
                (tid, now, now),
            )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_email(
        self, eid, task_id, status="awaiting_approval",
        mcp=None, smtp=None,
    ):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,contact_id,task_id,to_addr,subject,body_text,
                 status,approval_status,content_hash,email_mcp_msgid,
                 smtp_message_id,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                eid, "CUS-IDEM", "CON-IDEM", task_id, "buyer@example.com",
                "Subject", "Body", status,
                "awaiting_approval" if status == "awaiting_approval" else "approved",
                f"hash-{eid}", mcp, smtp, now, now,
            ),
        )

    def add_wa(self, wid, task_id, status="awaiting_approval"):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,contact_id,task_id,recipient_name,phone_e164,
                 message,send_at_beijing,mode,status,approval_status,content_hash,
                 created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                wid, "CUS-IDEM", "CON-IDEM", task_id, "Buyer", "+15550001111",
                "Hello", "2099-01-01 10:00", "auto_send", status,
                "awaiting_approval", f"hash-{wid}", now, now,
            ),
        )

    def test_one_active_email_per_task_is_hard_unique(self):
        self.add_email("EML-I1", "TSK-IDEM-1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_email("EML-I2", "TSK-IDEM-1")
        self.conn.rollback()

    def test_superseded_history_does_not_block_one_current_active_email(self):
        self.add_email("EML-H1", "TSK-IDEM-1", status="superseded")
        self.add_email("EML-H2", "TSK-IDEM-1", status="superseded")
        self.add_email("EML-H3", "TSK-IDEM-1", status="awaiting_approval")
        self.conn.commit()
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM email_outbox WHERE task_id='TSK-IDEM-1'"
            ).fetchone()[0],
            3,
        )

    def test_one_active_whatsapp_per_task_is_hard_unique(self):
        self.add_wa("WAO-I1", "TSK-IDEM-2")
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_wa("WAO-I2", "TSK-IDEM-2")
        self.conn.rollback()

    def test_cross_channel_active_outbox_is_rejected_both_directions(self):
        self.add_email("EML-X1", "TSK-IDEM-1")
        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "active Email outbox already exists"
        ):
            self.add_wa("WAO-X1", "TSK-IDEM-1")
        self.conn.rollback()

        self.add_wa("WAO-X2", "TSK-IDEM-2")
        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "active WhatsApp outbox already exists"
        ):
            self.add_email("EML-X2", "TSK-IDEM-2")
        self.conn.rollback()

    def test_duplicate_email_mcp_message_id_is_rejected(self):
        self.add_email(
            "EML-M1", "TSK-IDEM-1", status="sent", mcp="mcp-id-123"
        )
        self.conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_email(
                "EML-M2", "TSK-IDEM-2", status="sent", mcp="mcp-id-123"
            )
        self.conn.rollback()

    def test_duplicate_smtp_message_id_is_rejected(self):
        self.add_email(
            "EML-S1", "TSK-IDEM-3", status="sent",
            smtp="<same-message@example.com>",
        )
        self.conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.add_email(
                "EML-S2", "TSK-IDEM-4", status="sent",
                smtp="<same-message@example.com>",
            )
        self.conn.rollback()

    def test_update_cannot_reactivate_cross_channel_history(self):
        self.add_email("EML-U1", "TSK-IDEM-3", status="superseded")
        self.add_wa("WAO-U1", "TSK-IDEM-3", status="awaiting_approval")
        self.conn.commit()
        with self.assertRaisesRegex(
            sqlite3.IntegrityError, "active WhatsApp outbox already exists"
        ):
            self.conn.execute(
                """UPDATE email_outbox
                   SET status='awaiting_approval',approval_status='awaiting_approval'
                   WHERE id='EML-U1'"""
            )
        self.conn.rollback()


    def test_prospect_source_ref_cannot_promote_to_two_customers(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,source_primary,source_ref,created_at,updated_at
               ) VALUES(
                 'CUS-PROMO-1','Promo One','Prospect Discovery','PRO-SAME',?,?
               )""",
            (now, now),
        )
        self.conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """INSERT INTO customers(
                     id,name,source_primary,source_ref,created_at,updated_at
                   ) VALUES(
                     'CUS-PROMO-2','Promo Two','Prospect Discovery','PRO-SAME',?,?
                   )""",
                (now, now),
            )
        self.conn.rollback()

    def test_wa_lookup_job_id_cannot_bind_to_two_contacts(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO prospect_candidates(
                 id,company_name,created_at,updated_at
               ) VALUES('PRO-JOB','Lookup Candidate',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO prospect_contacts(
                 id,candidate_id,phone,wa_lookup_status,wa_lookup_job_id,
                 created_at,updated_at
               ) VALUES(
                 'PC-JOB-1','PRO-JOB','+15550002221','pending','JOB-SAME',?,?
               )""",
            (now, now),
        )
        self.conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                """INSERT INTO prospect_contacts(
                     id,candidate_id,phone,wa_lookup_status,wa_lookup_job_id,
                     created_at,updated_at
                   ) VALUES(
                     'PC-JOB-2','PRO-JOB','+15550002222','pending','JOB-SAME',?,?
                   )""",
                (now, now),
            )
        self.conn.rollback()


if __name__ == "__main__":
    unittest.main()
