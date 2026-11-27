import datetime
import os
import tempfile
import unittest

import db
import cadence_due_draft_service as DUE
import email_followup_service as EFS


class DueOnlyCadenceDraftTests(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(prefix="cadence-due-",suffix=".sqlite3")
        os.close(fd)
        os.unlink(path)
        self.path=path
        self.previous=db.DB_PATH
        db.DB_PATH=path
        self.c=db.get_conn(path)
        db.init_db(self.c)
        self.c.execute(
            """INSERT INTO customers(id,name,status,country,tz,priority,created_at)
            VALUES ('CUS-X','Test Customer','已发邮件','印度尼西亚','Asia/Jakarta','A','2026-10-23 16:56:25')""")
        self.c.execute(
            """INSERT INTO email_outbox
            (id,customer_id,status,approval_status,subject,sent_at,smtp_message_id,created_at)
            VALUES ('EML-OLD','CUS-X','sent','approved','Original','2026-10-23 16:56:25',
                    '<original@test.example>','2026-10-23 16:56:25')""")
        self.c.execute(
            """INSERT INTO tasks(id,customer_id,kind,status,is_send,task_type,
                    action,due_date,trigger_at,next_worker_at,processing_state,
                    worker_state,created_at,note)
            VALUES ('TSK-X','CUS-X','follow_up','open',1,'no_reply_followup',
                    '第3-5天跟进','2026-10-28 10:00','2026-10-28 10:00',
                    '2026-10-28 10:00','awaiting_approval','pending',
                    '2026-10-23 17:06:49',?)""",
            ("【系统节奏任务 customer-cadence-v2】第3-5天 节点。\n"
             "首次触达：2026-10-23 16:56:25；最近外发：2026-10-23 16:56:25；已记录外发 1 次。",))
        self.c.execute(
            """INSERT INTO email_outbox (id,customer_id,task_id,status,approval_status,
                  send_at_beijing,subject,created_at,updated_at)
               VALUES ('EML-PRE','CUS-X','TSK-X','awaiting_approval','awaiting_approval',
                     '2026-10-28 10:00','Re Original',
                     '2026-10-26 10:14:52','2026-10-26 10:14:52')""")
        self.c.execute(
            """INSERT INTO email_followup_generation
               (id,task_id,customer_id,provider,prompt_version,input_hash,
                status,outbox_id,created_at,updated_at)
               VALUES ('FUP-X','TSK-X','CUS-X','test','p1','hash',
                       'generated','EML-PRE','2026-10-26 10:14:52',
                       '2026-10-26 10:14:52')""")
        self.c.commit()

    def tearDown(self):
        self.c.close()
        db.DB_PATH=self.previous
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_retract_only_premature_unapproved_draft_without_losing_task(self):
        before=DUE.retract_premature(self.c,as_of="2026-10-26 11:00",dry_run=True)
        self.assertEqual([x["email_id"] for x in before["retracted"]],["EML-PRE"])
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox WHERE id='EML-PRE'").fetchone()[0],
            "awaiting_approval")
        changed=DUE.retract_premature(self.c,as_of="2026-10-26 11:00",dry_run=False)
        self.assertEqual(len(changed["retracted"]),1)
        self.assertEqual(self.c.execute(
            "SELECT status,approval_status FROM email_outbox WHERE id='EML-PRE'"
        ).fetchone()[:],("cancelled","revoked"))
        gen=self.c.execute(
            "SELECT status,block_reason,outbox_id FROM email_followup_generation WHERE id='FUP-X'"
        ).fetchone()
        self.assertEqual(tuple(gen),("blocked","deferred_until_cadence_due",None))
        t=self.c.execute(
            "SELECT status,processing_state,next_worker_at FROM tasks WHERE id='TSK-X'"
        ).fetchone()
        self.assertEqual(tuple(t),("open","idle","2026-10-28 10:00"))
        self.assertEqual(self.c.execute(
            "SELECT status FROM email_outbox WHERE id='EML-OLD'").fetchone()[0],"sent")
        self.assertEqual(DUE.retract_premature(
            self.c,as_of="2026-10-26 11:00",dry_run=False)["retracted"],[])

    def test_reply_before_due_blocks_new_generation_from_actual_send_anchor(self):
        DUE.retract_premature(self.c,as_of="2026-10-26 11:00",dry_run=False)
        t=dict(self.c.execute("SELECT * FROM tasks WHERE id='TSK-X'").fetchone())
        customer=dict(self.c.execute("SELECT * FROM customers WHERE id='CUS-X'").fetchone())
        block, _, _=EFS._block_reason(
            self.c,t,customer,now=datetime.datetime(2026,10,26,12,0))
        self.assertEqual(block,"task_not_due")
        self.c.execute(
            """INSERT INTO events(id,customer_id,direction,channel,event_type,
                  occurred_at_bj,created_at)
            VALUES ('EVT-REPLY','CUS-X','in','email','客户回复',
                    '2026-10-27 09:00:00','2026-10-27 09:00:00')""")
        block, _, _=EFS._block_reason(
            self.c,t,customer,now=datetime.datetime(2026,10,28,10,1))
        self.assertEqual(block,"customer_replied_since_last_actual_send")

    def test_existing_user_edited_draft_is_preserved(self):
        self.c.execute(
            """INSERT INTO change_log
            (entity,entity_id,field,old_value,new_value,actor,changed_at)
            VALUES ('email_outbox','EML-PRE','body_text','a','b','web','2026-10-26 10:20')""")
        self.c.commit()
        result=DUE.retract_premature(self.c,as_of="2026-10-26 11:00",dry_run=False)
        self.assertEqual(result["retracted"],[])
        self.assertEqual(result["protected"][0]["reason"],"manual_edit_or_hold")
        self.assertEqual(self.c.execute("SELECT status FROM email_outbox WHERE id='EML-PRE'").fetchone()[0],
                         "awaiting_approval")

    def test_existing_approved_scheduled_does_not_change(self):
        self.c.execute(
            """UPDATE email_outbox SET status='scheduled',approval_status='approved',
                   approved_at='2026-10-26 10:20',scheduled_at='2026-10-26 10:20',
                   email_mcp_msgid='mcp-123' WHERE id='EML-PRE'""")
        result=DUE.retract_premature(self.c,as_of="2026-10-26 11:00",dry_run=False)
        self.assertEqual(result["retracted"],[])
        self.assertEqual(self.c.execute("SELECT status FROM email_outbox WHERE id='EML-PRE'").fetchone()[0],
                         "scheduled")


if __name__ == "__main__":
    unittest.main()
