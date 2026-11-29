import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
import test_stop_development_reason as BASE
import test_multi_sales_original_ui_contract as UI
import lanjing_existing_remediation_service as WORK
import lanjing_open_customer_guard as GUARD
import stopped_retained_research_cleanup as STOP
import db

class StopResearchTests(unittest.TestCase):
    def test_manual_stop_cancels_only_unlinked_research_and_is_idempotent(self):
        f=BASE.StopDevelopmentReasonTests("test_closure_requires_a_valid_reason_and_preserves_audited_record")
        f.setUp();self.addCleanup(f.doCleanups)
        with db.get_conn(f.path) as c:
            for tid,kind,state,claim in (
                ("TSK-STOP","lanjing_existing_contact_replacement","needs_human",None),
                ("TSK-CLAIM","lanjing_existing_contact_replacement","claimed","worker"),
                ("TSK-OTHER","manual_review","needs_human",None)):
                c.execute("""INSERT INTO tasks(id,customer_id,action,status,kind,task_type,
                    processing_state,is_send,requires_approval,claimed_by,note)
                    VALUES(?,'CUS-STOP-TEST','Synthetic','open','action',?,?,0,0,?,'original evidence')""",
                    (tid,kind,state,claim))
        f.update({"status":"不再开发","stop_reason":"行业不匹配"},human_approval=True)
        with db.get_conn(f.path) as c:
            rows={r["id"]:dict(r) for r in c.execute("SELECT * FROM tasks")}
            self.assertEqual(rows["TSK-STOP"]["status"],"cancelled")
            self.assertEqual(rows["TSK-STOP"]["processing_state"],"cancelled_by_owner")
            self.assertIn("original evidence",rows["TSK-STOP"]["note"])
            self.assertEqual(rows["TSK-CLAIM"]["status"],"open")
            self.assertEqual(rows["TSK-OTHER"]["status"],"open")
            self.assertEqual(STOP.retire(c),[])
            self.assertEqual(c.execute("SELECT count(*) FROM change_log WHERE entity_id='TSK-STOP' AND field='status' AND new_value='cancelled'").fetchone()[0],1)

    def test_stopped_owner_work_excluded_even_before_cleanup_and_no_reopen(self):
        f=UI.OriginalUIContractTests("test_approval_waiting_followups_and_technical_research_are_not_manual_overdue")
        f.setUp();self.addCleanup(f.doCleanups)
        c=f.conn
        GUARD.install(c)
        stamp=datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d 00:00:00")
        for tid,cid,uid,state in (
            ("TSK-STOP","CUS-IRIS","usr_fake_iris","needs_human"),
            ("TSK-PAUSED","CUS-IRIS","usr_fake_iris","research_paused_no_new_evidence"),
            ("TSK-ACTIVE","CUS-FAKE","usr_alex","needs_human")):
            c.execute("""INSERT INTO tasks(id,customer_id,action,status,kind,task_type,processing_state,
                  assigned_user_id,is_send,requires_approval,due_date,last_worker_at,policy_json)
                  VALUES(?,?,'Synthetic','open','action',?,?,?,0,0,?,'2026-01-01 00:00:00',?)""",
                (tid,cid,WORK.CONTACT,state,uid,stamp,'{"retained_research_source_hash":"old"}'))
        approval=GUARD.approve_human(c,"CUS-IRIS","close",actor="web",reason="Synthetic stop")
        c.execute("UPDATE customers SET status='不再开发',updated_at=? WHERE id='CUS-IRIS'",(stamp,))
        GUARD.consume(c,approval);c.commit()
        for path in ("/api/today/owner-work","/api/workbench","/api/task-work/overview"):
            r=f.get(path);self.assertEqual(r.status_code,200,r.text)
            self.assertNotIn("TSK-STOP",str(r.json()))
        self.assertIn("TSK-ACTIVE",str(f.get("/api/today/owner-work",uid="usr_alex").json()))
        self.assertEqual(WORK.resume_paused_on_source_change(c,owner_user_id="usr_fake_iris")["resumed"],0)
        WORK._recover_new_contact_evidence(c)
        self.assertEqual(c.execute("SELECT processing_state FROM tasks WHERE id='TSK-STOP'").fetchone()[0],"needs_human")
        self.assertEqual(set(STOP.retire(c,owner_user_id="usr_fake_iris")),{"TSK-STOP","TSK-PAUSED"})
        self.assertEqual(c.execute("SELECT status FROM tasks WHERE id='TSK-ACTIVE'").fetchone()[0],"open")
