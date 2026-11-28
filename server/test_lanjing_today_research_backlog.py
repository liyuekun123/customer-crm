"""Retained research backlog versus real Today plan: isolated, no email creation."""
import os
import tempfile
import unittest
import datetime
from unittest.mock import patch
import db
import queries as Q
import task_work_service as T

TYPES=(
 "lanjing_existing_contact_replacement",
 "lanjing_existing_country_research",
 "lanjing_existing_entity_check",
 "lanjing_existing_product_application_research",
)

class ResearchTodayQueueTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="retained-today-",suffix=".db")
        os.close(fd);os.unlink(self.path)
        self.previous=db.DB_PATH
        db.DB_PATH=self.path
        db.init_db()
        self.conn=db.get_conn(self.path)
        for cid in ("CUS-QUEUE","CUS-HUMAN","CUS-APPROVE"):
            self.conn.execute(
                """INSERT INTO customers(id,name,country,status,created_at,updated_at)
                   VALUES(?,?, '德国','待开发','now','now')""",(cid,cid))
        for n,typ in enumerate(TYPES):
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,
                   status,is_send,task_type,auto_policy,processing_state,
                   created_at,updated_at)
                   VALUES(?,?,?,'2026-10-27 07:15:30','action','A',
                          'open',0,?,'human_review',?,'now','now')""",
                ("TSK-QUEUE-"+str(n),"CUS-QUEUE","Internal official research",
                 typ,"research_retry" if n==1 else "research_due"))
        self.conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,
                   status,task_type,processing_state,worker_state,created_at,updated_at)
                   VALUES('TSK-HUMAN','CUS-HUMAN','Identity decision',
                   '2026-10-27 08:00:00','action','open',
                   'lanjing_existing_entity_check','needs_human','needs_human','now','now')""")
        self.conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,kind,
                   status,task_type,processing_state,created_at,updated_at)
                   VALUES('TSK-APPROVE','CUS-APPROVE','Review outbound email',
                   '2026-10-27 09:00:00','waiting','open',
                   'first_touch','awaiting_email_approval','now','now')""")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        db.DB_PATH=self.previous
        if os.path.exists(self.path):os.unlink(self.path)

    def test_research_is_real_backlog_but_not_customer_overdue(self):
        wb=Q.workbench(self.conn,today="2026-10-27")
        self.assertEqual(wb["worker_research_backlog"]["total"],2)
        self.assertEqual(wb["worker_research_backlog"]["waiting_retry"],0)
        self.assertEqual(wb["worker_research_backlog"]["not_started"],2)
        ids={x["id"] for key in ("planned_today","due_today","overdue")
             for x in wb[key]}
        self.assertFalse(any(x.startswith("TSK-QUEUE") for x in ids))
        self.assertIn("TSK-HUMAN",ids)
        self.assertNotIn("TSK-APPROVE",ids)
        self.assertEqual(wb["counts"]["worker_research_backlog"],2)

    def test_today_total_includes_eligible_autonomous_work_without_overdue(self):
        wb=Q.workbench(self.conn,today="2026-10-27")
        self.assertEqual(
            wb["counts"]["today_work_plan_total"],
            wb["counts"]["planned_today"]+wb["worker_research_backlog"]["due_now"])
        self.assertEqual(wb["counts"]["today_work_plan_auto"],2)
        self.assertEqual(wb["today_work_plan"]["auto_research_eligible"],2)
        self.assertEqual(len(wb["today_work_plan"]["auto_priority_preview"]),2)
        self.assertTrue(wb["today_work_plan"]["read_only"])
        self.assertEqual(wb["counts"]["overdue"],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_contact_research_processed_without_result_is_reported_separately(self):
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,kind,status,task_type,
                 processing_state,last_worker_at,created_at,updated_at)
               VALUES('TSK-PROCESSED','CUS-QUEUE','Research',
                 '2026-10-30 10:00','waiting','open','contact_research',
                 'idle','2026-10-27 12:34:00','now','now')"""
        )
        self.conn.execute(
            """INSERT INTO change_log(entity,entity_id,field,old_value,new_value,
                 actor,reason,changed_at)
               VALUES('tasks','TSK-PROCESSED','due_date',
                 '2026-10-27 11:00','2026-10-30 10:00','task_worker',
                 'General Task Worker：联系人研究顺延；non_actionable_contact_only',
                 '2026-10-27 12:34:00')"""
        )
        self.conn.commit()
        wb = Q.workbench(self.conn, today="2026-10-27")
        self.assertEqual(wb["counts"]["processed_today"], 1)
        row = wb["processed_today"][0]
        self.assertEqual(row["id"], "TSK-PROCESSED")
        self.assertEqual(row["processing_result"], "non_actionable_contact_only")
        self.assertEqual(row["due_date"], "2026-10-30 10:00")
        self.assertNotIn("TSK-PROCESSED", {t["id"] for t in wb["planned_today"]})
        self.assertEqual(self.conn.execute(
            "SELECT processing_state FROM tasks WHERE id='TSK-PROCESSED'"
        ).fetchone()["processing_state"], "idle")

    def test_excluded_customer_never_counts_as_research_to_execute(self):
        self.conn.execute(
            "INSERT INTO customers(id,name,country,status,excluded,created_at,updated_at) "
            "VALUES('CUS-EXCLUDED','No Work','德国','待开发',1,'now','now')")
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,action,due_date,kind,priority,
              status,is_send,task_type,auto_policy,processing_state,created_at,updated_at)
              VALUES('TSK-EXCLUDED','CUS-EXCLUDED','Wrongly queued research',
              '2026-10-27 07:00:00','action','A','open',0,?,
              'human_review','research_due','now','now')""",(TYPES[0],))
        self.conn.commit()
        w=Q.workbench(self.conn,today="2026-10-27")
        self.assertEqual(w["worker_research_backlog"]["total"],2)
        self.assertEqual(w["counts"]["today_work_plan_auto"],2)
        self.assertNotIn("TSK-EXCLUDED",{
            x["id"] for x in w["today_work_plan"]["auto_priority_preview"]})
        self.assertFalse(any(r["id"]=="TSK-EXCLUDED" for r in Q.retained_research_backlog(
            self.conn,as_of="2026-10-27 10:30:00")["items"]))

    def test_paused_and_cooldown_research_never_appear_as_human_due(self):
        self.conn.execute("UPDATE tasks SET processing_state='research_paused_no_new_evidence' WHERE id='TSK-QUEUE-0'")
        self.conn.execute("UPDATE tasks SET processing_state='contact_verify_cooldown' WHERE id='TSK-QUEUE-3'")
        self.conn.commit()
        w=Q.workbench(self.conn,today="2026-10-27")
        for k in ('due_today','overdue','planned_today','soon','undated'):
            self.assertFalse(any(r['id'] in ('TSK-QUEUE-0','TSK-QUEUE-3') for r in w.get(k,[])),k)
        backlog=Q.retained_research_backlog(self.conn,as_of="2026-10-27 10:13:00")
        self.assertEqual(backlog['paused_evidence_watch'],1)
        self.assertEqual(backlog['periodic_recheck_due'],1)
        self.assertIn('TSK-HUMAN',{r['id'] for r in w['due_today']})
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id='TSK-QUEUE-0'").fetchone()[0],'open')

    def test_internal_research_is_not_human_worklist(self):
        with patch.object(T,"queue_snapshot",wraps=T.queue_snapshot):
            result=T.task_work_overview(conn=self.conn,limit=35,
                now=datetime.datetime(2026,10,27,10,13))
        ids={x["task_id"] for x in result["human"]}
        self.assertFalse(any(x.startswith("TSK-QUEUE") for x in ids))
        self.assertIn("TSK-HUMAN",ids)

    def test_backlog_counts_due_and_future_without_mutating(self):
        before=self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        past=Q.retained_research_backlog(self.conn,as_of="2026-10-27 06:00:00")
        due=Q.retained_research_backlog(self.conn,as_of="2026-10-27 10:13:00")
        self.assertEqual((past["total"],past["due_now"]), (2,0))
        self.assertEqual((due["total"],due["due_now"]),(2,2))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

if __name__=="__main__":unittest.main()
