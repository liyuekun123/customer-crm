from __future__ import annotations

import os
import tempfile
import unittest

import db
import queries as Q


class DynamicReadyWorkbenchTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="workbench-ready-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = self.path
        db.init_db()

    def tearDown(self):
        db.DB_PATH = self.old_db_path
        if os.path.exists(self.path):
            os.unlink(self.path)

    def _customer(self, cid: str, *, status: str = "待背调", excluded: int = 0, owner: str = "Alex Li"):
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO customers(id,name,status,priority,excluded,owner,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (cid, f"Customer {cid}", status, "B", excluded, owner, now, now),
            )
            conn.commit()
        finally:
            conn.close()

    def test_new_research_customer_without_task_enters_ready_as_virtual(self):
        self._customer("CUS-V1", status="待背调")
        conn = db.get_conn()
        try:
            wb = Q.workbench(conn, today="2026-09-25")
            row = next(x for x in wb["ready"] if x["customer_id"] == "CUS-V1")
            self.assertTrue(row["virtual"])
            self.assertIsNone(row["id"])
            self.assertEqual(row["customer_status"], "待背调")
        finally:
            conn.close()

    def test_existing_open_task_prevents_virtual_duplicate(self):
        self._customer("CUS-V2", status="背调中")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,kind,status,created_at,updated_at)
                   VALUES(?,?,?,'action','open',?,?)""",
                ("TSK-V2", "CUS-V2", "已有背调任务", now, now),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            rows = [x for x in wb["ready"] if x["customer_id"] == "CUS-V2"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], "TSK-V2")
            self.assertFalse(rows[0].get("virtual", False))
        finally:
            conn.close()

    def test_linkedin_followup_is_aggregated_without_entering_main_due_bucket(self):
        self._customer("CUS-LI", status="已发邮件")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,status,note,created_at,updated_at)
                   VALUES(?,?,?,?,'follow_up','open',?,?,?)""",
                ("TSK-LI", "CUS-LI", "通过LinkedIn联系采购负责人", "2026-09-25 16:00",
                 "【LinkedIn AI准备】\nLinkedIn：https://www.linkedin.com/in/example-person\nAI文案来源=Provider/test-model\n背调依据：官网采购职责\n履历核验：current；依据：当前公开资料确认仍任职目标公司\n连接邀请备注：Hi, I would value connecting regarding sourcing.\n通过后消息：Hi, could you advise who handles sourcing?", now, now),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            self.assertEqual([x["id"] for x in wb["linkedin"]], ["TSK-LI"])
            self.assertEqual(wb["linkedin"][0]["linkedin_url"], "https://www.linkedin.com/in/example-person")
            main_ids = {x["id"] for name in ("overdue","due_today","soon","undated","ready") for x in wb[name]}
            self.assertNotIn("TSK-LI", main_ids)
            self.assertEqual(wb["counts"]["linkedin"], 1)
        finally:
            conn.close()

    def test_waiting_monitoring_task_never_enters_main_due_buckets(self):
        self._customer("CUS-WAIT", status="已发邮件")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,status,is_send,created_at,updated_at)
                   VALUES(?,?,?,?,'waiting','open',0,?,?)""",
                ("TSK-WAIT", "CUS-WAIT", "只读核验回复状态", "2026-09-25 10:00", now, now),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            main_ids = {x["id"] for name in ("overdue","due_today","soon","undated","ready") for x in wb[name]}
            self.assertNotIn("TSK-WAIT", main_ids)
            self.assertIn("TSK-WAIT", {x["id"] for x in wb["waiting"]})
            self.assertEqual(wb["counts"]["actionable_customers"], 0)
        finally:
            conn.close()

    def test_loop_frozen_task_is_not_presented_as_business_plan(self):
        self._customer("CUS-FROZEN", status="已发WhatsApp")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,kind,status,is_send,task_type,
                     processing_state,created_at,updated_at
                   ) VALUES(?,?,?,?,'follow_up','open',1,'no_reply_followup',
                            'loop_frozen',?,?)""",
                ("TSK-FROZEN", "CUS-FROZEN", "第7-10天跟进", "2026-09-25 11:30", now, now),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            self.assertNotIn("TSK-FROZEN", {x["id"] for x in wb["planned_today"]})
            self.assertEqual(wb["counts"]["planned_today"], 0)
        finally:
            conn.close()

    def test_research_overdue_is_not_commercial_action_or_auto_completed(self):
        self._customer("CUS-RESEARCH", status="背调中")
        self._customer("CUS-MANUAL", status="已发邮件")
        conn = db.get_conn()
        try:
            now = db.now_str()
            for tid,cid,kind in (
                ("TSK-RESEARCH","CUS-RESEARCH","prospect_business_research_v2"),
                ("TSK-MANUAL","CUS-MANUAL","human_review"),
            ):
                conn.execute(
                    """INSERT INTO tasks
                       (id,customer_id,action,due_date,kind,status,task_type,
                        processing_state,created_at,updated_at)
                       VALUES(?,?,?,'2026-09-24 13:00','action','open',?,
                              'needs_human',?,?)""",
                    (tid,cid,"Review real evidence",kind,now,now))
            conn.commit()
            work = Q.workbench(conn,today="2026-09-25")
            self.assertNotIn("TSK-RESEARCH",{r["id"] for r in work["overdue"]})
            self.assertIn("TSK-MANUAL",{r["id"] for r in work["overdue"]})
            self.assertEqual(work["counts"]["overdue"],1)
            self.assertEqual(conn.execute(
                "SELECT status FROM tasks WHERE id='TSK-RESEARCH'"
            ).fetchone()[0],"open")
            self.assertIsNone(conn.execute(
                "SELECT done_at FROM tasks WHERE id='TSK-RESEARCH'"
            ).fetchone()[0])
        finally:
            conn.close()

    def test_email_outbox_schedule_is_plan_source_of_truth_without_mutation(self):
        """A draft creation timestamp is not its mail send deadline."""
        self._customer("CUS-SAME", status="待开发")
        self._customer("CUS-OLD", status="待开发")
        self._customer("CUS-FUTURE", status="待开发")
        self._customer("CUS-PENDING", status="待开发")
        self._customer("CUS-CADENCE", status="已发邮件")
        conn = db.get_conn()
        try:
            samples = [
                ("SAME", "2026-10-26 00:05:00", "scheduled", "2026-10-26 23:00"),
                ("OLD", "2026-10-24 00:05:00", "scheduled", "2026-10-26 10:00"),
                ("FUTURE", "2026-10-26 00:10:00", "scheduled", "2026-10-27 14:00"),
                ("PENDING", "2026-10-26 00:15:00", "awaiting_approval", "2026-10-26 11:00"),
            ]
            for name, created, mail_status, send_time in samples:
                conn.execute(
                    """INSERT INTO tasks(
                       id,customer_id,action,due_date,kind,status,task_type,
                       processing_state,created_at,updated_at)
                       VALUES(?,?,?,?, 'waiting','open','first_touch',
                              'awaiting_email_approval',?,?)""",
                    ("TSK-" + name, "CUS-" + name,
                     "审核官网新客户首封开发邮件", created, created, created),
                )
                conn.execute(
                    """INSERT INTO email_outbox(
                       id,customer_id,task_id,status,approval_status,
                       send_at_beijing,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    ("EML-" + name, "CUS-" + name, "TSK-" + name,
                     mail_status, "approved" if mail_status == "scheduled"
                     else "awaiting_approval", send_time, created, created),
                )
            conn.execute(
                """INSERT INTO tasks(
                   id,customer_id,action,due_date,kind,status,task_type,
                   processing_state,created_at,updated_at)
                   VALUES(?,?,?,?,'follow_up','open','no_reply_followup',
                          'idle',?,?)""",
                ("TSK-CADENCE", "CUS-CADENCE", "正常跟进",
                 "2026-10-26 11:30", "2026-10-22 11:30", "2026-10-22 11:30"),
            )
            conn.commit()
            before = [tuple(r) for r in conn.execute(
                "SELECT id,status,send_at_beijing FROM email_outbox ORDER BY id")]
            wb = Q.workbench(conn, today="2026-10-26")
            today = {r["id"]: r for r in wb["planned_today"]+wb["scheduled_today"]}
            soon = {r["id"]: r for r in wb["scheduled_soon"]}
            self.assertEqual(set(today), {"TSK-SAME", "TSK-OLD", "TSK-CADENCE"})
            self.assertEqual(set(soon), {"TSK-FUTURE"})
            self.assertEqual(wb["counts"]["planned_today"],1)
            self.assertEqual(wb["counts"]["scheduled_today"],2)
            self.assertEqual(today["TSK-SAME"]["plan_due_date"], "2026-10-26 23:00")
            self.assertEqual(today["TSK-OLD"]["plan_due_date"], "2026-10-26 10:00")
            self.assertEqual(today["TSK-OLD"]["effective_processing_state"], "scheduled")
            self.assertNotIn("TSK-PENDING",today)
            self.assertEqual(today["TSK-CADENCE"]["plan_due_date"], "2026-10-26 11:30")
            self.assertEqual(soon["TSK-FUTURE"]["plan_due_date"], "2026-10-27 14:00")
            self.assertEqual(before, [tuple(r) for r in conn.execute(
                "SELECT id,status,send_at_beijing FROM email_outbox ORDER BY id")])
            self.assertEqual(conn.execute(
                "SELECT processing_state FROM tasks WHERE id='TSK-OLD'"
            ).fetchone()[0], "awaiting_email_approval")
        finally:
            conn.close()

    def test_future_followup_is_visible_in_business_plan_without_becoming_human_action(self):
        self._customer("CUS-PLAN", status="已发邮件")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(
                     id,customer_id,action,due_date,kind,status,is_send,task_type,
                     inferred_task_type,auto_policy,requires_approval,processing_state,
                     next_worker_at,worker_state,created_at,updated_at
                   ) VALUES(?,?,?,?,'follow_up','open',1,'no_reply_followup',
                            'no_reply_followup','prepare_followup',1,'idle',?,'pending',?,?)""",
                (
                    "TSK-PLAN", "CUS-PLAN", "第3-5天跟进：确认采购范围",
                    "2026-09-27 10:00", "2026-09-27 10:05", now, now,
                ),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            self.assertNotIn("TSK-PLAN", {x["id"] for x in wb["soon"]})
            self.assertIn("TSK-PLAN", {x["id"] for x in wb["planned_soon"]})
            plan = next(x for x in wb["planned_soon"] if x["id"] == "TSK-PLAN")
            self.assertEqual(plan["task_type"], "no_reply_followup")
            self.assertEqual(plan["inferred_task_type"], "no_reply_followup")
            self.assertEqual(plan["auto_policy"], "prepare_followup")
            self.assertEqual(plan["processing_state"], "idle")
            self.assertEqual(plan["next_worker_at"], "2026-09-27 10:05")
            self.assertEqual(plan["worker_state"], "pending")
            self.assertEqual(plan["requires_approval"], 1)
            self.assertEqual(wb["counts"]["planned_soon"], 1)
            self.assertEqual(wb["counts"]["actionable_customers"], 0)
        finally:
            conn.close()

    def test_non_linkedin_task_is_not_aggregated(self):
        self._customer("CUS-NL", status="已发邮件")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,status,created_at,updated_at)
                   VALUES(?,?,?,?,'follow_up','open',?,?)""",
                ("TSK-NL", "CUS-NL", "检查邮件回复", "2026-09-25 16:00", now, now),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            self.assertNotIn("TSK-NL", {x["id"] for x in wb["linkedin"]})
            main_ids = {x["id"] for name in ("overdue","due_today","soon","undated","ready") for x in wb[name]}
            self.assertNotIn("TSK-NL", main_ids)
        finally:
            conn.close()

    def test_paused_or_excluded_customer_does_not_enter_dynamic_ready(self):
        self._customer("CUS-V3", status="暂停")
        self._customer("CUS-V4", status="待背调", excluded=1)
        conn = db.get_conn()
        try:
            wb = Q.workbench(conn, today="2026-09-25")
            ids = {x["customer_id"] for x in wb["ready"]}
            self.assertNotIn("CUS-V3", ids)
            self.assertNotIn("CUS-V4", ids)
        finally:
            conn.close()

    def test_waiting_manual_linkedin_task_stays_in_linkedin_panel(self):
        self._customer("CUS-LIW", status="已发邮件")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,status,note,created_at,updated_at)
                   VALUES(?,?,?,?,'waiting','open',?,?,?)""",
                ("TSK-LIW", "CUS-LIW", "通过LinkedIn联系采购负责人", "2026-09-25 16:00",
                 "【LinkedIn AI准备】\nLinkedIn：https://www.linkedin.com/in/example-waiting\nAI文案来源=Provider/test-model\n背调依据：官网采购职责\n履历核验：current；依据：当前公开资料确认仍任职目标公司\n连接邀请备注：Hi, I would value connecting regarding sourcing.\n通过后消息：Hi, could you advise who handles sourcing?", now, now),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            self.assertIn("TSK-LIW", {x["id"] for x in wb["linkedin"]})
            main_ids = {x["id"] for name in ("overdue","due_today","soon","undated","ready") for x in wb[name]}
            self.assertNotIn("TSK-LIW", main_ids)
        finally:
            conn.close()

    def test_incomplete_linkedin_task_waits_for_ai_prep_instead_of_action_panel(self):
        self._customer("CUS-LIP", status="已发邮件")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,status,note,created_at,updated_at)
                   VALUES(?,?,?,?,'waiting','open',?,?,?)""",
                ("TSK-LIP", "CUS-LIP", "通过LinkedIn联系采购负责人", "2026-09-25 16:00",
                 "LinkedIn人工发送节点。渠道：https://www.linkedin.com/in/not-ready", now, now),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            self.assertNotIn("TSK-LIP", {x["id"] for x in wb["linkedin"]})
        finally:
            conn.close()

    def test_waiting_linkedin_monitoring_note_does_not_enter_linkedin_panel(self):
        self._customer("CUS-LIM", status="已发邮件")
        conn = db.get_conn()
        try:
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,status,note,created_at,updated_at)
                   VALUES(?,?,?,?,'waiting','open',?,?,?)""",
                ("TSK-LIM", "CUS-LIM", "复核邮件回复", "2026-10-01 15:00",
                 "LinkedIn按用户要求暂停。", now, now),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            self.assertNotIn("TSK-LIM", {x["id"] for x in wb["linkedin"]})
        finally:
            conn.close()

    def test_native_workbench_owner_mailbox_and_assignee_are_independent(self):
        from unittest.mock import patch
        with db.get_conn() as c:
            c.execute("INSERT INTO crm_users(id,username,display_name,role) VALUES('usr_test_iris','iris','iris','sales')")
            c.execute("INSERT INTO crm_users(id,username,display_name,role) VALUES('usr_test_third','third','Alex Li','sales')")
            c.execute("""INSERT INTO channel_accounts(id,company_id,channel,address_normalized)
                VALUES('test-foreign-mail','LANJING','email','foreign@example.test')""")
            c.execute("""INSERT INTO user_channel_bindings(user_id,account_id,permission,active)
                VALUES('usr_test_iris','test-foreign-mail','owner',1)""")
            for cid,owner,display in [('OWN','usr_alex','iris'),('IRIS','usr_test_iris','Alex Li'),
                                     ('THIRD','usr_test_third','Alex Li'),('UNKNOWN',None,'Alex Li')]:
                c.execute("""INSERT INTO customers(id,name,owner_user_id,owner,status)
                    VALUES(?,?,?,?,'待开发')""",('CUS-'+cid,cid,owner,display))
            for tid,cid,assignee,date in [('OWN','OWN',None,'2026-09-25 10:00'),
                ('IRIS','IRIS',None,'2026-09-25 10:00'),('THIRD','THIRD',None,'2026-09-25 10:00'),
                ('UNKNOWN','UNKNOWN',None,'2026-09-25 10:00'),('ASSIGNEE','OWN','usr_test_iris','2026-09-25 10:00'),
                ('FOREIGN-MAIL','OWN',None,'2026-09-26 10:00'),('FOREIGN-ACCOUNT','OWN',None,'2026-09-25 10:00'),
                ('OWN-PENDING','OWN',None,'2026-09-25 10:00'),('OWN-SCHEDULE','OWN',None,'2026-09-25 10:00')]:
                c.execute("""INSERT INTO tasks(id,customer_id,action,assigned_user_id,due_date,kind,status)
                    VALUES(?,?,?,?,?,'action','open')""",('TSK-'+tid,'CUS-'+cid,tid,assignee,date))
            for key,owner,account,state in [('FOREIGN-MAIL','usr_test_iris','test-foreign-mail','awaiting_approval'),
                ('FOREIGN-ACCOUNT','usr_alex','test-foreign-mail','awaiting_approval'),
                ('OWN-PENDING','usr_alex',None,'awaiting_approval'),('OWN-SCHEDULE','usr_alex',None,'scheduled')]:
                c.execute("""INSERT INTO email_outbox(id,customer_id,task_id,sales_owner_user_id,mailbox_account_id,
                    status,approval_status,send_at_beijing,created_at,updated_at)
                    VALUES(?,'CUS-OWN',?,?,?,?,?,'2026-09-25 14:00','2026-09-25 09:00','2026-09-25 09:00')""",
                    ('EML-'+key,'TSK-'+key,owner,account,state,'approved' if state=='scheduled' else 'awaiting_approval'))
            c.execute("""INSERT INTO tasks(id,customer_id,action,kind,status,task_type,processing_state,due_date)
                VALUES('TSK-RESEARCH-IRIS','CUS-IRIS','private research','action','open',
                       'lanjing_existing_contact_replacement','research_due','2026-09-25 09:00')""")
            c.execute("""INSERT INTO tasks(id,customer_id,action,kind,status,task_type,processing_state,due_date)
                VALUES('TSK-RESEARCH-OWN','CUS-OWN','own research','action','open',
                       'lanjing_existing_contact_replacement','research_due','2026-09-25 09:00')""")
            c.commit()
            with patch.dict(os.environ,{'CRM_NATIVE_EMPLOYEE_ROUTING':'1'}):
                w=Q.workbench(c,today='2026-09-25')
                self.assertEqual([r['id'] for r in w['planned_today']],['TSK-OWN'])
                self.assertEqual([r['id'] for r in w['scheduled_today']],['TSK-OWN-SCHEDULE'])
                self.assertEqual(w['counts']['planned_today'],1)
                self.assertEqual(w['counts']['scheduled_today'],1)
                for name in ('reply_pending','overdue','due_today','soon','undated','ready','waiting','info','linkedin','planned_today','planned_soon','processed_today','scheduled_today','scheduled_soon'):
                    self.assertTrue(all(r['customer_id']=='CUS-OWN' for r in w[name]),name)
                    self.assertFalse(any(r['id'] in ('TSK-ASSIGNEE','TSK-FOREIGN-MAIL','TSK-FOREIGN-ACCOUNT') for r in w[name]),name)
                self.assertEqual(w['worker_research_backlog']['total'],1)
                self.assertEqual([r['id'] for r in w['worker_research_backlog']['items']],['TSK-RESEARCH-OWN'])

    def test_compact_preserves_wa_groups_and_counts_without_unused_customer_counters(self):
        import datetime
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        now=datetime.datetime.now(ZoneInfo("Asia/Shanghai"))
        first=(now-datetime.timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
        last=(now-datetime.timedelta(days=8)).strftime("%Y-%m-%d %H:%M:%S")
        with db.get_conn() as c:
            c.execute("INSERT INTO crm_users(id,username,display_name,role) VALUES('usr_test_iris','iris','iris','sales')")
            for key,owner in (("OWN","usr_alex"),("FOREIGN","usr_test_iris")):
                c.execute("""INSERT INTO customers(id,name,owner_user_id,status,country,tz,first_touch_at,last_touch_at)
                    VALUES(?,?,?,'已发邮件','Poland','Europe/Warsaw',?,?)""",
                    ("CUS-"+key,key,owner,first,last))
            c.commit()
            with patch.dict(os.environ,{"CRM_NATIVE_EMPLOYEE_ROUTING":"1"}):
                full=Q.workbench(c,wa_in_hours=False)
                fast=Q.workbench(c,wa_in_hours=False,compact=True)
            self.assertEqual(full["counts"],fast["counts"])
            self.assertEqual(full["wa"]["counts"],fast["wa"]["counts"])
            self.assertTrue(fast["wa"]["items"])
            for group in ("items","no_tz","touched_today","closed"):
                self.assertEqual([r["id"] for r in full["wa"][group]],[r["id"] for r in fast["wa"][group]])
                self.assertTrue(all(r["id"]=="CUS-OWN" for r in fast["wa"][group]))
            self.assertIn("n_events",full["wa"]["items"][0])
            self.assertNotIn("n_events",fast["wa"]["items"][0])

    def test_iris_owned_customer_is_excluded_from_alex_workbench(self):
        self._customer("CUS-IRIS", status="待背调", owner="iris")
        conn = db.get_conn()
        try:
            conn.execute("INSERT INTO crm_users(id,username,display_name,role) VALUES('usr_test_iris','iris','iris','sales')")
            conn.execute("UPDATE customers SET owner_user_id='usr_test_iris' WHERE id='CUS-IRIS'")
            now = db.now_str()
            conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,status,created_at,updated_at)
                   VALUES(?,?,?,?,'action','open',?,?)""",
                ("TSK-IRIS", "CUS-IRIS", "通过LinkedIn联系采购负责人", "2026-09-25 16:00", now, now),
            )
            conn.commit()
            wb = Q.workbench(conn, today="2026-09-25")
            all_ids = {x["customer_id"] for name in ("reply_pending","overdue","due_today","soon","undated","ready","linkedin","waiting") for x in wb[name]}
            self.assertNotIn("CUS-IRIS", all_ids)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
