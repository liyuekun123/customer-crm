"""Synthetic-only cleanup: keep history, preserve active correspondence."""
import tempfile
import unittest
from pathlib import Path

import db
import lanjing_obsolete_identity_cleanup as CLEAN
import lanjing_existing_remediation_service as REM
import lanjing_retained_task_scheduler as SCHED


class ObsoletePreSalesIdentityCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.conn=db.get_conn(str(Path(self.tmp.name)/"crm.sqlite"))
        self.addCleanup(self.conn.close)
        db.init_db(self.conn)
        for cid in ("CUS-CLEAN","CUS-OTHER"):
            self.conn.execute(
                """INSERT INTO customers(id,name,status,created_at,updated_at)
                   VALUES(?,?,'已回复','2026-10-29','2026-10-29')""",
                (cid,"Synthetic "+cid))
        self._task("TSK-COUNTRY","lanjing_existing_country_research",
                   "核实存量客户所在国家及法律主体（官网/官方登记证据）",
                   status="open",processing="research_retry")
        self._task("TSK-ENTITY","lanjing_existing_entity_check",
                   "核实洛可历史合并主体与澜晶主档对应关系",
                   status="open",processing="research_due")
        self._task("TSK-OPPGATE","opportunity_commercial_identity_gate",
                   "核实企业主体、目的地与采购方，解除报价商机阻塞",
                   status="cancelled",note="【V3 Opportunity Task v1】\nmaterialized_action=verify_commercial_identity")
        self._task("TSK-AI","opportunity_research_company",
                   "核实新询盘AI背调：企业主体与最终目的地",
                   status="done",note="【V3 Opportunity Task v1】\nmaterialized_action=research_company")
        self._task("TSK-LOOP","opportunity_research_company",
                   "补齐公司与应用背调",status="cancelled",
                   note="【V3 Opportunity Task v1】\nmaterialized_action=research_company")
        self._task("TSK-FOLLOW","opportunity_follow_quote_sample",
                   "跟进已真实发送报价的客户反馈",status="open",send=1)
        self._task("TSK-CONTACT","lanjing_existing_contact_replacement",
                   "查找新联系人",status="open",processing="research_due")
        self.conn.commit()

    def _task(self,tid,kind,action,*,status="open",processing="idle",note="",send=0):
        self.conn.execute(
            """INSERT INTO tasks(id,customer_id,task_type,action,kind,
              status,processing_state,worker_state,created_at,updated_at,
              due_date,note,is_send)
              VALUES(?,'CUS-CLEAN',?,?,'action',?,?,'pending',
                     '2026-10-29','2026-10-29','2026-10-29',?,?)""",
            (tid,kind,action,status,processing,note,send))

    def test_background_cleanup_hides_only_obsolete_presales_chatter(self):
        result=CLEAN.apply(self.conn)
        self.conn.commit()
        self.assertEqual(result["cancelled"],2)
        self.assertEqual(result["archived"],5)
        self.assertEqual(result["deleted"],0)
        self.assertFalse(result["sent"])
        for tid in ("TSK-COUNTRY","TSK-ENTITY"):
            row=self.conn.execute("SELECT status FROM tasks WHERE id=?",(tid,)).fetchone()
            self.assertEqual(row["status"],"cancelled")
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM task_timeline_archive").fetchone()[0],5)
        visible=[x["id"] for x in self.conn.execute(
            """SELECT id FROM tasks t WHERE NOT EXISTS
               (SELECT 1 FROM task_timeline_archive a WHERE a.task_id=t.id)""")]
        self.assertEqual(set(visible),{"TSK-FOLLOW","TSK-CONTACT"})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],7)
        self.assertFalse(CLEAN.apply(self.conn)["changed"])

    def test_owner_touched_or_in_flight_task_is_never_silently_cancelled(self):
        self.conn.execute(
            """INSERT INTO change_log(id,entity,entity_id,field,old_value,
               new_value,actor,reason,changed_at)
               VALUES(910001,'tasks','TSK-COUNTRY','note','old','new',
                      'web','owner update','2026-10-29 08:00:00')""")
        self.conn.execute(
            "UPDATE tasks SET claimed_by='worker',worker_state='running' WHERE id='TSK-ENTITY'")
        result=CLEAN.apply(self.conn)
        self.assertEqual(result["cancelled"],0)
        self.assertEqual(result["archived"],3)
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-COUNTRY'").fetchone()[0],"open")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM tasks WHERE id='TSK-ENTITY'").fetchone()[0],"open")

    def test_future_planner_and_scheduler_never_create_legal_identity_jobs(self):
        rows=REM.candidates(self.conn)
        self.assertFalse(any(x[1] in (REM.COUNTRY,REM.IDENTITY) for x in rows))
        selected=SCHED.choose(self.conn,now="2026-10-30 10:00:00",limit=20,
                              history_signals={})
        self.assertFalse(any(x["task_type"] in (REM.COUNTRY,REM.IDENTITY)
                             for x in selected))


if __name__=="__main__":
    unittest.main()
