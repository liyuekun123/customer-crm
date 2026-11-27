import os
import tempfile
import unittest

import db
import customer_lifecycle_service as L


class CustomerLifecycleServiceTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="lifecycle-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-L1','Lifecycle Test','待背调',?,?)""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def set_status(self, status):
        self.conn.execute(
            "UPDATE customers SET status=? WHERE id='CUS-L1'", (status,)
        )
        self.conn.commit()

    def test_legacy_status_projection_contract(self):
        cases = {
            "待背调": "research",
            "背调中": "research",
            "背调完成，待发送确认": "ready_for_outreach",
            "待审批": "awaiting_approval",
            "已发邮件": "contacted",
            "已发WhatsApp": "contacted",
            "已双渠道发送": "contacted",
            "已回复": "replied",
            "样品/报价中": "active_opportunity",
            "暂停": "paused",
            "不再开发": "stopped",
            "无效联系人": "do_not_contact",
        }
        for legacy, expected in cases.items():
            with self.subTest(legacy=legacy):
                self.set_status(legacy)
                out = L.classify_customer(self.conn, "CUS-L1")
                self.assertEqual(out["state"], expected)

    def test_low_frequency_task_overrides_contacted_status(self):
        self.set_status("已发邮件")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,created_at,updated_at,
                 task_type,processing_state,is_send
               ) VALUES(
                 'TSK-LF','CUS-L1','低频复核','2099-01-01 10:00','waiting','open',
                 ?,?,'low_frequency_review','idle',0
               )""",
            (now, now),
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "low_frequency")
        self.assertEqual(out["reason"], "open_low_frequency_review")

    def test_pending_approval_outbox_projects_awaiting_approval(self):
        self.set_status("背调完成，待发送确认")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,created_at,updated_at
               ) VALUES(
                 'EML-L1','CUS-L1','buyer@example.com','S','B',
                 'awaiting_approval','awaiting_approval','h1',?,?
               )""",
            (now, now),
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "awaiting_approval")
        self.assertEqual(out["evidence"]["email_outbox_id"], "EML-L1")

    def test_sent_evidence_overrides_stale_legacy_pending_status(self):
        self.set_status("待审批")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,sent_at,created_at,updated_at
               ) VALUES(
                 'EML-L-SENT','CUS-L1','buyer@example.com','S','B',
                 'sent','approved','hsent',?,?,?
               )""",
            (now, now, now),
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "contacted")
        self.assertTrue(out["evidence"]["sent_outbound_exists"])

    def test_scheduled_outbox_projects_scheduled(self):
        self.set_status("背调完成，待发送确认")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO email_outbox(
                 id,customer_id,to_addr,subject,body_text,status,approval_status,
                 content_hash,approved_at,scheduled_at,created_at,updated_at
               ) VALUES(
                 'EML-L2','CUS-L1','buyer@example.com','S','B',
                 'scheduled','approved','h2',?,?,?,?
               )""",
            (now, now, now, now),
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "scheduled")

    def test_real_inbound_reply_event_projects_replied_without_legacy_status(self):
        self.set_status("已发邮件")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-L-REPLY','CUS-L1','Email','in','客户回复',?,
                 'Re: inquiry','Please send details',?
               )""",
            (now, now),
        )
        self.conn.commit()

        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "replied")
        self.assertEqual(out["reason"], "customer_reply_exists")

    def test_real_reply_wakes_customer_only_after_low_frequency_and_pause_anchor(self):
        self.set_status("已发邮件")
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,created_at,updated_at,
                 task_type,processing_state,is_send
               ) VALUES(
                 'TSK-LF-WAKE','CUS-L1','低频复核','2099-01-01 10:00',
                 'waiting','open','2026-10-01 09:00:00','2026-10-01 09:00:00',
                 'low_frequency_review','idle',0
               )"""
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-L-WAKE','CUS-L1','Email','in','客户回复',
                 '2026-10-01 11:00:00',
                 'Re: inquiry','We have a new requirement',
                 '2026-10-01 11:00:00'
               )"""
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "replied")
        self.assertTrue(out["evidence"]["low_frequency_awakened_by_reply"])

        self.conn.execute(
            "UPDATE customers SET status='暂停' WHERE id='CUS-L1'"
        )
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,changed_at
               ) VALUES(
                 'customers','CUS-L1','status','已发邮件','暂停',
                 'test','pause before later reply','2026-10-01 10:30:00'
               )"""
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "replied")
        self.assertTrue(out["evidence"]["pause_awakened_by_reply"])

    def test_old_reply_before_pause_does_not_wake_customer(self):
        self.set_status("暂停")
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,changed_at
               ) VALUES(
                 'customers','CUS-L1','status','已发邮件','暂停',
                 'test','pause after old reply','2026-10-01 10:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-L-OLD','CUS-L1','Email','in','客户回复',
                 '2026-10-01 09:00:00','Re: old','Old reply',
                 '2026-10-01 09:00:00'
               )"""
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "paused")
        self.assertEqual(out["evidence"]["pause_anchor"], "2026-10-01 10:00:00")

    def test_reply_without_reliable_timestamp_does_not_wake_pause(self):
        self.set_status("暂停")
        self.conn.execute(
            """INSERT INTO change_log(
                 entity,entity_id,field,old_value,new_value,actor,reason,changed_at
               ) VALUES(
                 'customers','CUS-L1','status','已发邮件','暂停',
                 'test','pause','2026-10-01 10:00:00'
               )"""
        )
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-L-NOTIME','CUS-L1','WhatsApp','in','客户回复',
                 NULL,NULL,'Untimestamped reply','2026-10-01 11:00:00'
               )"""
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "paused")

    def test_pause_outranks_stale_active_opportunity_without_new_reply(self):
        self.set_status("暂停")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO sales_opportunities(
                 id,customer_id,title,stage,priority,created_at,updated_at
               ) VALUES(
                 'OPP-L-PAUSE','CUS-L1','Old opportunity','qualified','normal',?,?
               )""",
            (now, now),
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "paused")

    def test_hard_stop_is_not_revived_by_real_reply(self):
        now = db.now_str()
        self.set_status("不再开发")
        self.conn.execute(
            """INSERT INTO events(
                 id,customer_id,channel,direction,event_type,occurred_at_bj,
                 subject,body,created_at
               ) VALUES(
                 'EVT-L-HARD','CUS-L1','Email','in','客户回复',?,
                 'Re: old thread','Unexpected late reply',?
               )""",
            (now, now),
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "stopped")

    def test_reconcile_is_idempotent_and_preserves_legacy_status(self):
        self.set_status("已回复")
        first = L.reconcile_customer(self.conn, "CUS-L1", actor="test")
        self.conn.commit()
        second = L.reconcile_customer(self.conn, "CUS-L1", actor="test")
        self.conn.commit()

        self.assertTrue(first["changed"])
        self.assertFalse(second["changed"])
        row = self.conn.execute(
            """SELECT status,lifecycle_state,lifecycle_source,lifecycle_updated_at
               FROM customers WHERE id='CUS-L1'"""
        ).fetchone()
        self.assertEqual(row["status"], "已回复")
        self.assertEqual(row["lifecycle_state"], "replied")
        self.assertEqual(row["lifecycle_source"], L.VERSION)
        self.assertTrue(row["lifecycle_updated_at"])
        self.assertEqual(
            self.conn.execute(
                """SELECT COUNT(*) FROM change_log
                   WHERE entity='customers' AND entity_id='CUS-L1'
                     AND field='lifecycle_state'"""
            ).fetchone()[0],
            1,
        )

    def test_lifecycle_reconcile_does_not_touch_generic_customer_updated_at(self):
        self.conn.execute(
            """UPDATE customers
               SET status='已回复',updated_at='2026-01-01 00:00:00',
                   lifecycle_state=NULL,lifecycle_source=NULL,lifecycle_updated_at=NULL
               WHERE id='CUS-L1'"""
        )
        self.conn.commit()
        out = L.reconcile_customer(self.conn, "CUS-L1", actor="test")
        self.conn.commit()
        self.assertTrue(out["changed"])
        row = self.conn.execute(
            """SELECT updated_at,lifecycle_state,lifecycle_updated_at
               FROM customers WHERE id='CUS-L1'"""
        ).fetchone()
        self.assertEqual(row["updated_at"], "2026-01-01 00:00:00")
        self.assertEqual(row["lifecycle_state"], "replied")
        self.assertTrue(row["lifecycle_updated_at"])

    def test_temporary_intake_exclusion_is_research_not_real_optout(self):
        import manual_owner_intake_exclusion as SOFT
        self.conn.execute(
            """UPDATE customers SET excluded=1,exclude_reason=?,
               source_primary='Customer Intake',status='待背调',
               stop_reason=NULL,stop_note=NULL
               WHERE id='CUS-L1'""",(SOFT.SOFT_INTAKE_REASON,))
        self.conn.commit()
        actual=L.classify_customer(self.conn,'CUS-L1')
        self.assertEqual(actual["state"],"research")
        self.assertEqual(actual["reason"],"temporary_intake_technical_hold")
        guard=L.automatic_outreach_guard(self.conn,'CUS-L1')
        self.assertFalse(guard["allowed"])
        self.assertEqual(guard["blocked"],
                         "intake_technical_hold_requires_owner_release")
        for changed in [
            {"stop_reason":"Customer refused further emails"},
            {"exclude_reason":"客户明确要求退订"},
            {"notes":"Unsubscribe / do not contact"},
        ]:
            set_expr=",".join(k+"=?" for k in changed)
            self.conn.execute("UPDATE customers SET "+set_expr+
                              " WHERE id='CUS-L1'",tuple(changed.values()))
            self.conn.commit()
            self.assertEqual(
                L.classify_customer(self.conn,'CUS-L1')["state"],
                "do_not_contact",changed)
            self.conn.execute(
                """UPDATE customers SET stop_reason=NULL,stop_note=NULL,
                  notes=NULL,exclude_reason=? WHERE id='CUS-L1'""",
                (SOFT.SOFT_INTAKE_REASON,))
            self.conn.commit()

    def test_excluded_customer_projects_do_not_contact(self):
        self.conn.execute(
            """UPDATE customers SET excluded=1,exclude_reason='manual exclude',
               status='已发邮件' WHERE id='CUS-L1'"""
        )
        self.conn.commit()
        out = L.classify_customer(self.conn, "CUS-L1")
        self.assertEqual(out["state"], "do_not_contact")
        self.assertEqual(out["reason"], "customer_excluded")

    def test_automatic_outreach_guard_blocks_terminal_and_low_frequency(self):
        for legacy, expected in (
            ("暂停", "lifecycle_paused"),
            ("不再开发", "lifecycle_stopped"),
            ("无效联系人", "lifecycle_do_not_contact"),
        ):
            with self.subTest(legacy=legacy):
                self.set_status(legacy)
                out = L.automatic_outreach_guard(self.conn, "CUS-L1")
                self.assertFalse(out["allowed"])
                self.assertEqual(out["blocked"], expected)

        self.set_status("已发邮件")
        now = db.now_str()
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,status,created_at,updated_at,
                 task_type,processing_state,is_send
               ) VALUES(
                 'TSK-LF-GUARD','CUS-L1','低频复核','2099-01-01 10:00',
                 'waiting','open',?,?,'low_frequency_review','idle',0
               )""",
            (now, now),
        )
        self.conn.commit()
        out = L.automatic_outreach_guard(self.conn, "CUS-L1")
        self.assertFalse(out["allowed"])
        self.assertEqual(out["blocked"], "lifecycle_low_frequency_requires_review")

    def test_preview_is_read_only(self):
        before = dict(self.conn.execute(
            "SELECT lifecycle_state,lifecycle_source FROM customers WHERE id='CUS-L1'"
        ).fetchone())
        out = L.preview()
        after = dict(self.conn.execute(
            "SELECT lifecycle_state,lifecycle_source FROM customers WHERE id='CUS-L1'"
        ).fetchone())
        self.assertTrue(out["read_only"])
        self.assertEqual(before, after)
        self.assertGreaterEqual(out["would_change"], 1)


if __name__ == "__main__":
    unittest.main()
