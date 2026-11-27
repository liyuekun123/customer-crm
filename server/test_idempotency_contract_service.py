import os
import tempfile
import unittest

import db
import idempotency_contract_service as ICS


class IdempotencyContractServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="idempotency-contract-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_fresh_schema_is_complete_and_has_no_violations(self):
        before = self.conn.total_changes
        out = ICS.snapshot(conn=self.conn)
        after = self.conn.total_changes
        self.assertEqual(before, after)
        self.assertTrue(out["read_only"])
        self.assertTrue(out["complete"])
        self.assertEqual(out["schema_gaps"], [])
        self.assertEqual(out["violation_count"], 0)
        self.assertTrue(all(out["guarantees"].values()))
        self.assertEqual(
            out["cross_channel_triggers"]["missing"], []
        )

    def test_missing_hard_constraint_breaks_contract(self):
        self.conn.execute("DROP INDEX idx_email_outbox_one_active_task")
        out = ICS.snapshot(conn=self.conn)
        self.assertFalse(out["complete"])
        self.assertIn(
            "idx_email_outbox_one_active_task",
            out["indexes"]["email_outbox"]["missing"],
        )
        self.assertTrue(any(
            x["code"] == "missing_idempotency_index"
            and x.get("table") == "email_outbox"
            for x in out["schema_gaps"]
        ))

    def test_scheduled_rows_require_durable_external_binding(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-IDEM','Binding Co','跟进中',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,send_at_beijing,
                 status,approval_status,content_hash,approved_content_hash,
                 approved_at,approved_by,scheduled_at,created_at,updated_at
               ) VALUES(
                 'EML-IDEM-MISS','CUS-IDEM','buyer@example.com','S','B',
                 '2099-01-01 10:00','scheduled','approved','h','h',
                 ?,'user',?, ?, ?
               )""",
            (now, now, now, now),
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,approved_content_hash,
                 approved_at,approved_by,scheduled_at,created_at,updated_at
               ) VALUES(
                 'WAO-IDEM-MISS','CUS-IDEM','Buyer','+15550004444','hello',
                 '2099-01-01 10:00','auto_send','scheduled','approved','h','h',
                 ?,'user',?, ?, ?
               )""",
            (now, now, now, now),
        )
        self.conn.commit()

        out = ICS.snapshot(conn=self.conn)
        self.assertFalse(out["complete"])
        self.assertEqual(
            out["violations"]["scheduled_email_missing_mcp_binding"][0]["id"],
            "EML-IDEM-MISS",
        )
        self.assertEqual(
            out["violations"]["scheduled_whatsapp_missing_bridge_binding"][0]["id"],
            "WAO-IDEM-MISS",
        )
        self.assertFalse(
            out["guarantees"]["scheduled_dispatch_has_durable_binding"]
        )

        self.conn.execute(
            """UPDATE email_outbox
               SET email_mcp_msgid='mcp-idem'
               WHERE id='EML-IDEM-MISS'"""
        )
        self.conn.execute(
            """UPDATE whatsapp_outbox
               SET bridge_task_id='bridge-idem'
               WHERE id='WAO-IDEM-MISS'"""
        )
        self.conn.commit()
        healed = ICS.snapshot(conn=self.conn)
        self.assertTrue(healed["complete"])
        self.assertEqual(healed["violation_count"], 0)
        self.assertTrue(
            healed["guarantees"]["scheduled_dispatch_has_durable_binding"]
        )

    def test_scheduled_rows_require_valid_plan_time(self):
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-IDEM-TIME','Plan Time Co','跟进中',?,?)""",
            (now, now),
        )
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,send_at_beijing,
                 status,approval_status,content_hash,approved_content_hash,
                 approved_at,approved_by,scheduled_at,email_mcp_msgid,
                 created_at,updated_at
               ) VALUES(
                 'EML-IDEM-TIME','CUS-IDEM-TIME','buyer@example.com','S','B',NULL,
                 'scheduled','approved','h','h',?,'user',?,'mcp-time',?,?
               )""",
            (now, now, now, now),
        )
        self.conn.execute(
            """INSERT INTO whatsapp_outbox(
                 id,customer_id,recipient_name,phone_e164,message,send_at_beijing,
                 mode,status,approval_status,content_hash,approved_content_hash,
                 approved_at,approved_by,scheduled_at,bridge_task_id,
                 created_at,updated_at
               ) VALUES(
                 'WAO-IDEM-TIME','CUS-IDEM-TIME','Buyer','+15550005555','hello',
                 'not-a-time','auto_send','scheduled','approved','h','h',
                 ?,'user',?,'bridge-time',?,?
               )""",
            (now, now, now, now),
        )
        self.conn.commit()

        out = ICS.snapshot(conn=self.conn)
        self.assertFalse(out["complete"])
        self.assertEqual(
            out["violations"]["scheduled_email_invalid_plan_time"][0]["id"],
            "EML-IDEM-TIME",
        )
        self.assertEqual(
            out["violations"]["scheduled_whatsapp_invalid_plan_time"][0]["id"],
            "WAO-IDEM-TIME",
        )
        self.assertFalse(
            out["guarantees"]["scheduled_dispatch_has_valid_plan_time"]
        )

        self.conn.execute(
            """UPDATE email_outbox
               SET send_at_beijing='2099-01-01 10:00'
               WHERE id='EML-IDEM-TIME'"""
        )
        self.conn.execute(
            """UPDATE whatsapp_outbox
               SET send_at_beijing='2099-01-01 10:00'
               WHERE id='WAO-IDEM-TIME'"""
        )
        self.conn.commit()
        healed = ICS.snapshot(conn=self.conn)
        self.assertTrue(healed["complete"])
        self.assertEqual(healed["violation_count"], 0)
        self.assertTrue(
            healed["guarantees"]["scheduled_dispatch_has_valid_plan_time"]
        )


if __name__ == "__main__":
    unittest.main()
