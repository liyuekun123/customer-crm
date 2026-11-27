import os
import tempfile
import unittest

import db
import prospect_research_task_backfill_v2 as BACKFILL


class BackfillTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix='research-backfill-v2-', suffix='.db')
        os.close(fd)
        os.unlink(self.path)
        self.conn = db.get_conn(self.path)
        db.init_db(self.conn)
        self.conn.execute(
            "INSERT INTO customers(id,name,status,source_primary,created_at,updated_at) "
            "VALUES('CUS-SYN','Synthetic Buyer','待背调','Prospect Discovery',?,?)",
            (db.now_str(), db.now_str()),
        )

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_preview_and_idempotent_recovery_without_outbound(self):
        self.assertEqual(BACKFILL.recover(self.conn)['eligible_count'], 1)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 0)
        out = BACKFILL.recover(self.conn, apply=True)
        self.assertEqual(out['created'], 1)
        task = self.conn.execute('SELECT action,status,due_date FROM tasks').fetchone()
        self.assertTrue(task['action'].startswith('背调：'))
        self.assertEqual(task['status'], 'open')
        self.assertIsNotNone(task['due_date'])
        self.assertEqual(BACKFILL.recover(self.conn, apply=True)['created'], 0)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM email_outbox').fetchone()[0], 0)

    def test_other_source_and_in_progress_customer_are_untouched(self):
        self.conn.execute("UPDATE customers SET source_primary='Website' WHERE id='CUS-SYN'")
        self.assertEqual(BACKFILL.recover(self.conn, apply=True)['created'], 0)
        self.conn.execute("UPDATE customers SET source_primary='Prospect Discovery',status='已发邮件' WHERE id='CUS-SYN'")
        self.assertEqual(BACKFILL.recover(self.conn, apply=True)['created'], 0)

    def test_exact_legacy_migration_preserves_completed_contact_research(self):
        for i in range(24):
            cid = f'CUS-MIG-{i:02d}'
            tid = f'TSK-{1166+i}'
            self.conn.execute(
                "INSERT INTO customers(id,name,status,source_primary,created_at) "
                "VALUES(?,?,'待背调','Prospect Discovery',?)",
                (cid, 'Synthetic '+cid, db.now_str()),
            )
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,action,due_date,status,task_type,
                   processing_state,created_at) VALUES(?,?,?,?,?,NULL,'idle',?)""",
                (tid,cid,BACKFILL.ACTION,'2026-12-22',
                 'done' if i < 5 else 'open',db.now_str()),
            )
        before = BACKFILL.migrate_legacy_backfill(self.conn)
        self.assertEqual(before['to_convert'], 19)
        self.assertEqual(before['to_create'], 5)
        out = BACKFILL.migrate_legacy_backfill(self.conn, apply=True)
        self.assertEqual(out['converted'], 19)
        self.assertEqual(out['created'], 5)
        self.assertEqual(BACKFILL.migrate_legacy_backfill(self.conn, apply=True)['created'], 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE id BETWEEN 'TSK-1166' AND 'TSK-1170' "
            "AND status='done'").fetchone()[0], 5)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_type=? AND status='open'",
            (BACKFILL.V2_TASK_TYPE,)).fetchone()[0], 24)
