import os
import tempfile
import unittest

import db
import terminal_outbound_cleanup_service as TCS


class TerminalOutboundCleanupTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="terminal-cleanup-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,status,lifecycle_state,lifecycle_source,
                 created_at,updated_at
               ) VALUES(
                 'CUS-TC','Terminal Customer','暂停','paused',
                 'customer-lifecycle-v1',?,?
               )""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO customers(
                 id,name,status,lifecycle_state,lifecycle_source,
                 created_at,updated_at
               ) VALUES(
                 'CUS-ACT','Active Customer','已发邮件','contacted',
                 'customer-lifecycle-v1',?,?
               )""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _email(self, eid, customer_id, status, approval):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,needs_attention,created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,0,?,?)""",
            (
                eid, customer_id, "buyer@example.com", "Subject", "Body",
                status, approval, "h-" + eid, now, now,
            ),
        )

    def _wa(self, wid, customer_id, status, approval):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,needs_attention,
                 created_at,updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?)""",
            (
                wid, customer_id, "Buyer", "+15550001111", "Hello",
                "2099-01-01 10:00", "auto_send", status, approval,
                "h-" + wid, now, now,
            ),
        )

    def test_soft_intake_hold_never_generates_terminal_attention(self):
        import manual_owner_intake_exclusion as SOFT
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,excluded,exclude_reason,
               source_primary,owner_user_id,created_at,updated_at)
               VALUES('CUS-SOFT','Synthetic New Customer','待背调',1,?,
                      'Customer Intake','usr_alex',?,?)""",
            (SOFT.SOFT_INTAKE_REASON,now,now))
        self._email("EML-SOFT","CUS-SOFT","approved","approved")
        self.conn.commit()
        result=TCS.reconcile(self.conn)
        self.assertNotIn("email:EML-SOFT",result["needs_attention"])
        r=self.conn.execute(
            "SELECT status,needs_attention,error FROM email_outbox WHERE id='EML-SOFT'"
        ).fetchone()
        self.assertEqual((r["status"],r["needs_attention"]),("approved",0))
        self.assertIsNone(r["error"])

    def test_terminal_local_drafts_are_cancelled_only(self):
        self._email("EML-TC-DRAFT", "CUS-TC", "awaiting_approval", "awaiting_approval")
        self._wa("WAO-TC-DRAFT", "CUS-TC", "draft", "awaiting_approval")
        self._email("EML-ACT-DRAFT", "CUS-ACT", "awaiting_approval", "awaiting_approval")
        self.conn.commit()

        out = TCS.reconcile(self.conn)
        self.conn.commit()

        self.assertEqual(out["cancelled_count"], 2)
        self.assertEqual(out["attention_count"], 0)
        email = self.conn.execute(
            "SELECT status,approval_status FROM email_outbox WHERE id='EML-TC-DRAFT'"
        ).fetchone()
        wa = self.conn.execute(
            "SELECT status,approval_status FROM whatsapp_outbox WHERE id='WAO-TC-DRAFT'"
        ).fetchone()
        active = self.conn.execute(
            "SELECT status FROM email_outbox WHERE id='EML-ACT-DRAFT'"
        ).fetchone()
        self.assertEqual(tuple(email), ("cancelled", "revoked"))
        self.assertEqual(tuple(wa), ("cancelled", "revoked"))
        self.assertEqual(active["status"], "awaiting_approval")

    def test_terminal_active_dispatch_is_attention_not_fake_cancel(self):
        self._email("EML-TC-SCHED", "CUS-TC", "scheduled", "approved")
        self._wa("WAO-TC-SEND", "CUS-TC", "sending", "approved")
        self.conn.commit()

        out = TCS.reconcile(self.conn)
        self.conn.commit()

        self.assertEqual(out["cancelled_count"], 0)
        self.assertEqual(out["attention_count"], 2)
        email = self.conn.execute(
            "SELECT status,needs_attention FROM email_outbox WHERE id='EML-TC-SCHED'"
        ).fetchone()
        wa = self.conn.execute(
            "SELECT status,needs_attention FROM whatsapp_outbox WHERE id='WAO-TC-SEND'"
        ).fetchone()
        self.assertEqual(email["status"], "scheduled")
        self.assertEqual(email["needs_attention"], 1)
        self.assertEqual(wa["status"], "sending")
        self.assertEqual(wa["needs_attention"], 1)
        self.assertEqual(
            self.conn.execute(
                """SELECT COUNT(*) FROM crm_notifications
                   WHERE kind='terminal_outbound_attention' AND is_resolved=0"""
            ).fetchone()[0],
            2,
        )

    def test_preview_is_read_only(self):
        self._email("EML-TC-PRE", "CUS-TC", "awaiting_approval", "awaiting_approval")
        self.conn.commit()
        before = dict(self.conn.execute(
            "SELECT status,approval_status FROM email_outbox WHERE id='EML-TC-PRE'"
        ).fetchone())
        out = TCS.preview(self.conn)
        after = dict(self.conn.execute(
            "SELECT status,approval_status FROM email_outbox WHERE id='EML-TC-PRE'"
        ).fetchone())
        self.assertTrue(out["read_only"])
        self.assertEqual(out["counts"]["email_local_cancellable"], 1)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
