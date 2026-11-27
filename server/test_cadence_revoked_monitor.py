"""M6-11 cancelled/revoked cadence tasks: no provider, no writes, time-specific health."""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import db
import cadence_revoked_monitor as MONITOR
import router_task_work as API


class RevokedCadenceHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix="cadence_monitor_fake_")
        self.path=Path(self.tmp.name)/"fake.db"
        self.c=sqlite3.connect(self.path)
        self.c.row_factory=sqlite3.Row
        db.init_db(self.c)
        for suffix in ("b","c"):
            self.c.execute(
                """INSERT INTO crm_users(id,username,display_name,role,status)
                   VALUES(?,?,?,'sales','active')""",
                ("usr_"+suffix,"sales"+suffix,"Fake "+suffix),
            )
            self.c.execute(
                """INSERT INTO customers(id,name,owner_user_id)
                   VALUES(?,?,?)""",
                ("CUS-"+suffix,"Fake "+suffix+" Buyer","usr_"+suffix),
            )
            self.c.execute(
                """INSERT INTO tasks(id,customer_id,status,task_type,due_date,
                                      next_worker_at,auto_policy,processing_state)
                   VALUES(?,?,'open','no_reply_followup','2026-11-02 10:00',
                          '2026-11-02 10:00','prepare_followup','idle')""",
                ("TASK-"+suffix,"CUS-"+suffix),
            )
            self.c.execute(
                """INSERT INTO email_outbox(id,task_id,customer_id,
                   status,approval_status,created_at,updated_at)
                   VALUES(?, ?,?,'cancelled','revoked',
                          '2026-10-29 13:13:52','2026-10-29 13:13:52')""",
                ("OLD-"+suffix,"TASK-"+suffix,"CUS-"+suffix),
            )
        self.c.commit()

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def test_future_replacement_and_overdue_are_distinct_read_only_states(self):
        base=self.c.total_changes
        before=MONITOR.snapshot(self.c,as_of="2026-10-29 14:00")
        self.assertEqual(before["counts"]["future"],2)
        self.assertEqual(before["needs_attention"],0)
        self.assertEqual(before["checked"],2)
        self.assertEqual(self.c.total_changes,base)
        later=MONITOR.snapshot(self.c,as_of="2026-11-02 12:00")
        self.assertEqual(later["counts"]["overdue_without_replacement"],2)
        self.assertEqual(later["needs_attention"],2)
        self.c.execute(
            """INSERT INTO email_outbox(
                id,task_id,customer_id,status,approval_status,created_at,updated_at)
               VALUES('NEW-b','TASK-b','CUS-b','awaiting_approval','awaiting_approval',
                      '2026-11-02 11:00','2026-11-02 11:00')"""
        )
        self.c.execute("UPDATE tasks SET status='done' WHERE id='TASK-c'")
        self.c.commit()
        changed=MONITOR.snapshot(self.c,as_of="2026-11-02 12:00")
        self.assertEqual(changed["counts"]["replacement_active"],1)
        self.assertEqual(changed["counts"]["task_closed_or_paused"],1)
        self.assertEqual(changed["needs_attention"],0)

    def test_owner_scoping_cannot_read_other_employee_task(self):
        b=MONITOR.snapshot(self.c,as_of="2026-10-29 14:00",owner_user_id="usr_b")
        c=MONITOR.snapshot(self.c,as_of="2026-10-29 14:00",owner_user_id="usr_c")
        self.assertEqual([i["task_id"] for i in b["items"]],["TASK-b"])
        self.assertEqual([i["task_id"] for i in c["items"]],["TASK-c"])

    def test_task_work_health_reports_counts_without_provider_or_task_mutation(self):
        request=SimpleNamespace(state=SimpleNamespace(crm_user_id="usr_b",
                                                       crm_user_role="sales"))
        actual_snapshot=MONITOR.snapshot
        def open_conn():
            conn=sqlite3.connect(self.path)
            conn.row_factory=sqlite3.Row
            return conn
        with (patch.dict(os.environ,{"CRM_MULTI_USER_AUTH":"1"}),
              patch.object(API,"get_conn",side_effect=open_conn),
              patch.object(API.TWS,"queue_snapshot",return_value={"counts":{},"total_open":2}),
              patch.object(API.TWS,"service_status",return_value={"ok":True}),
              patch.object(API.TWSYNC,"status",return_value={"ok":True}),
              patch.object(API.REVOKED_MONITOR,'snapshot',
                  side_effect=lambda conn,**kwargs:actual_snapshot(
                      conn,as_of='2026-10-29 14:00',**kwargs))):
            report=API.get_task_work_status(request=request)
        health=report["revoked_followup_health"]
        self.assertEqual(health["checked"],1)
        self.assertEqual(health["counts"]["future"],1)
        self.assertTrue(health["read_only"])
        self.assertEqual(self.c.execute(
            "SELECT status FROM tasks WHERE id='TASK-b'").fetchone()[0],"open")


if __name__=="__main__":
    unittest.main()
