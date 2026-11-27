import os
import tempfile
import unittest

import db
import task_rule_migration as TRM


class TaskRuleMigrationTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="task-rule-migration-", suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        now = "2026-10-01 08:00:00"
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-MIG','Migration Test','跟进中',?,?)""",
            (now, now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def add_task(self, tid, action, *, note="", kind="waiting", is_send=0):
        now = "2026-10-01 08:00:00"
        self.conn.execute(
            """INSERT INTO tasks(
                 id,customer_id,action,due_date,kind,priority,note,status,
                 created_at,updated_at,is_send
               ) VALUES(?,?,?,?,?,'A',?,'open',?,?,?)""",
            (
                tid, "CUS-MIG", action, "2026-10-02 10:00", kind, note,
                now, now, is_send,
            ),
        )
        self.conn.commit()

    def seed_cases(self):
        self.add_task(
            "TSK-NR", "若无回复，准备一次简短邮件跟进",
            kind="follow_up", is_send=1,
        )
        self.add_task("TSK-WAIT", "等待客户回复后再判断", kind="waiting")
        self.add_task("TSK-IR", "内部复核是否出现新项目", kind="waiting")
        self.add_task(
            "TSK-PAUSE", "内部复核：仍无回复则暂停并安静收尾", kind="waiting"
        )
        self.add_task("TSK-COMPLEX", "整理一下这个事项", kind="action")
        self.add_task(
            "TSK-WEAK", "普通历史发送任务", kind="follow_up", is_send=1
        )

    def test_phase_a_snapshot_is_read_only_and_only_marks_high_confidence(self):
        self.seed_cases()
        before = [tuple(r) for r in self.conn.execute(
            "SELECT id,task_type,policy_json,migration_version FROM tasks ORDER BY id"
        )]
        snap = TRM.migration_snapshot(conn=self.conn)
        after = [tuple(r) for r in self.conn.execute(
            "SELECT id,task_type,policy_json,migration_version FROM tasks ORDER BY id"
        )]
        self.assertEqual(before, after)
        self.assertEqual(snap["legacy_open"], 6)
        self.assertEqual(snap["candidate_count"], 4)
        self.assertEqual(
            snap["candidate_counts"],
            {
                "internal_review": 1,
                "no_reply_followup": 1,
                "pause_if_no_reply": 1,
                "waiting_reply": 1,
            },
        )
        by_id = {x["id"]: x for x in snap["items"]}
        self.assertFalse(by_id["TSK-COMPLEX"]["eligible"])
        self.assertFalse(by_id["TSK-WEAK"]["eligible"])

    def test_phase_b_migrates_metadata_only_and_preserves_human_fields(self):
        self.seed_cases()
        before_customer = dict(self.conn.execute(
            "SELECT * FROM customers WHERE id='CUS-MIG'"
        ).fetchone())
        before = {
            r["id"]: (r["action"], r["note"], r["status"])
            for r in self.conn.execute("SELECT * FROM tasks")
        }
        out = TRM.apply_high_confidence(conn=self.conn)
        self.conn.commit()
        self.assertEqual(out["migrated_count"], 4)
        self.assertFalse(out["customer_status_changed"])
        for tid in ("TSK-NR", "TSK-WAIT", "TSK-IR", "TSK-PAUSE"):
            row = dict(self.conn.execute(
                "SELECT * FROM tasks WHERE id=?", (tid,)
            ).fetchone())
            self.assertEqual(row["migration_version"], TRM.MIGRATION_VERSION)
            self.assertEqual(row["rule_version"], "task-rule-v1")
            self.assertEqual(row["worker_state"], "migrated_pending")
            self.assertEqual((row["action"], row["note"], row["status"]), before[tid])
        self.assertEqual(
            self.conn.execute("SELECT task_type FROM tasks WHERE id='TSK-NR'").fetchone()[0],
            "no_reply_followup",
        )
        self.assertEqual(
            self.conn.execute("SELECT task_type FROM tasks WHERE id='TSK-PAUSE'").fetchone()[0],
            "pause_if_no_reply",
        )
        self.assertIsNone(
            self.conn.execute("SELECT task_type FROM tasks WHERE id='TSK-COMPLEX'").fetchone()[0]
        )
        self.assertEqual(
            dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-MIG'").fetchone()),
            before_customer,
        )

    def test_rollback_restores_untouched_migrated_tasks_to_legacy(self):
        self.seed_cases()
        TRM.apply_high_confidence(conn=self.conn)
        self.conn.commit()
        out = TRM.rollback_migration(conn=self.conn)
        self.conn.commit()
        self.assertEqual(out["rolled_back_count"], 4)
        for tid in ("TSK-NR", "TSK-WAIT", "TSK-IR", "TSK-PAUSE"):
            row = self.conn.execute(
                "SELECT task_type,policy_json,migration_version,worker_state FROM tasks WHERE id=?",
                (tid,),
            ).fetchone()
            self.assertEqual(tuple(row), (None, None, None, None))

    def test_rollback_refuses_task_that_structured_worker_has_advanced(self):
        self.add_task("TSK-NR", "若无回复，准备一次简短跟进", kind="follow_up", is_send=1)
        TRM.apply_high_confidence(conn=self.conn)
        self.conn.execute(
            "UPDATE tasks SET worker_state='running' WHERE id='TSK-NR'"
        )
        self.conn.commit()
        out = TRM.rollback_migration(conn=self.conn)
        self.assertEqual(out["rolled_back"], [])
        self.assertEqual(out["blocked"], ["TSK-NR"])
        self.assertEqual(
            self.conn.execute("SELECT task_type FROM tasks WHERE id='TSK-NR'").fetchone()[0],
            "no_reply_followup",
        )


if __name__ == "__main__":
    unittest.main()
