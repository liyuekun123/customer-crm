"""Regression: archive only fraudulent automatic research-loop completions."""
import os
import tempfile
import unittest

import db
import opportunity_service as OPS
import task_timeline_archive_service as ARCH


class TaskTimelineArchiveTests(unittest.TestCase):
    def setUp(self):
        fd,self.path=tempfile.mkstemp(prefix="task-timeline-archive-",suffix=".db")
        os.close(fd)
        os.unlink(self.path)
        self.conn=db.get_conn(self.path)
        db.init_db(self.conn)
        now=db.now_str()
        self.conn.execute(
            """INSERT INTO customers(id,name,status,created_at,updated_at)
               VALUES('CUS-A','Customer with bad research loop','已回复',?,?)""",
            (now,now),
        )
        self.opp=OPS.create_opportunity(
            self.conn,"CUS-A",title="Real incoming RFQ",
            stage="quote_sample",actor="test",
        )["id"]
        for idx in range(4):
            task_id=f"TSK-LOOP-{idx}"
            self.conn.execute(
                """INSERT INTO tasks(
                    id,customer_id,opportunity_id,task_type,action,status,
                    processing_state,is_send,note,created_at,done_at,updated_at
                   ) VALUES(?, 'CUS-A',?,'opportunity_research_company',
                     '补齐公司与应用背调','done','done',0,?,?,?,?)""",
                (
                    task_id,self.opp,
                    "【V3 Opportunity Task v1】\n"
                    "materializer_version=opportunity-task-materializer-v1\n"
                    "materialized_action=research_company\n",
                    now,now,now,
                ),
            )
            self.conn.execute(
                """INSERT INTO change_log(
                   entity,entity_id,field,old_value,new_value,actor,reason,changed_at
                   ) VALUES('tasks',?,'status','open','done','task_worker',
                   'General Task Worker：客户已真实回复 EVT-OLD，原等待/无回复条件失效',?)""",
                (task_id,now),
            )
        # Invalid-looking task linked to an actual email MUST be preserved.
        self.conn.execute(
            """INSERT INTO email_outbox(
                id,customer_id,task_id,to_addr,subject,status,created_at
               ) VALUES('EML-SAFE','CUS-A','TSK-LOOP-3','buyer@example.com',
                        'Quote','sent',?)""",
            (now,),
        )
        self.conn.execute(
            """INSERT INTO tasks(
               id,customer_id,opportunity_id,task_type,action,status,
               processing_state,created_at,updated_at)
               VALUES('TSK-ACTIVE','CUS-A',?,'opportunity_research_company',
                      '核实新询盘主体','open','needs_human',?,?)""",
            (self.opp,now,now),
        )
        self.conn.execute(
            """INSERT INTO tasks(
               id,customer_id,opportunity_id,task_type,action,status,
               processing_state,created_at,updated_at)
               VALUES('TSK-OTHER','CUS-A',?,'opportunity_wait_reply',
                      '等待采购确认','done','done',?,?)""",
            (self.opp,now,now),
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        if os.path.exists(self.path):
            os.unlink(self.path)

    def test_exact_loop_evidence_archive_is_reversible_and_idempotent(self):
        preview=ARCH.archive(
            self.conn,customer_id="CUS-A",opportunity_id=self.opp
        )
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["eligible"],3)
        self.assertEqual(preview["archived_new"],0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM task_timeline_archive"
        ).fetchone()[0],0)
        result=ARCH.archive(
            self.conn,customer_id="CUS-A",opportunity_id=self.opp,
            dry_run=False,
        )
        self.conn.commit()
        self.assertEqual(result["archived_new"],3)
        self.assertEqual(result["deleted_tasks"],0)
        self.assertFalse(result["sent"])
        original=self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-A'"
        ).fetchone()[0]
        self.assertEqual(original,6)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM change_log WHERE entity='tasks'"
        ).fetchone()[0],4)
        visible=[x["id"] for x in self.conn.execute(
            """SELECT t.id FROM tasks t WHERE t.customer_id='CUS-A'
               AND NOT EXISTS (
                   SELECT 1 FROM task_timeline_archive a WHERE a.task_id=t.id
               ) ORDER BY t.id"""
        )]
        self.assertEqual(visible,["TSK-ACTIVE","TSK-LOOP-3","TSK-OTHER"])
        again=ARCH.archive(
            self.conn,customer_id="CUS-A",opportunity_id=self.opp,dry_run=False
        )
        self.assertEqual(again["archived_new"],0)
        self.assertEqual(again["archived_total"],3)
        # Only archive table needs to be undone, no tasks or audit recreated.
        self.conn.execute(
            "DELETE FROM task_timeline_archive WHERE customer_id='CUS-A'"
        )
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE customer_id='CUS-A'"
        ).fetchone()[0],6)

    def test_wrong_customer_does_not_modify(self):
        with self.assertRaises(ValueError):
            ARCH.archive(self.conn,customer_id="CUS-WRONG",
                         opportunity_id=self.opp,dry_run=False)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM task_timeline_archive"
        ).fetchone()[0],0)


if __name__=="__main__":
    unittest.main()
