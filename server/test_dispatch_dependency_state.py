"""Synthetic scheduler-dependency tests: no real provider/SMTP/QEV."""
import datetime as dt,json,sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch,Mock
import db
import dispatch_dependency_state as D
import email_followup_sync as SYNC
import ai_mail_validation_log as L
import quickemailverification_service as Q
import lanjing_parallel_named_contact_service as PAR
import worker_orchestrator_service as ORC

class Dependencies(unittest.TestCase):
    def setUp(self):
        d=tempfile.TemporaryDirectory();self.addCleanup(d.cleanup)
        self.root=Path(d.name);self.c=db.get_conn(str(self.root/"test.db"));self.addCleanup(self.c.close)
        db.init_db(self.c);Q.ensure_schema(self.c)
        self.cid="CUS-SYN";self.ctid="CON-SYN";self.tid="TSK-SYN"
        self.c.execute("""INSERT INTO customers(id,name,domain,country,status,owner_user_id,excluded,created_at,updated_at)
           VALUES(?, 'Synthetic Polymer','polymer.example','Germany','已发邮件','usr_alex',0,'2000-01-01','2000-01-01')""",(self.cid,))
        self.c.execute("""INSERT INTO contacts(id,customer_id,name,email,verify_result,email_mx,verified_at,is_do_not_send,source)
           VALUES(?,?,'Buyer','buyer@polymer.example','通过',1,'2000-01-01',0,'Agent官网研究:https://polymer.example')""",(self.ctid,self.cid))
        self.c.execute("""INSERT INTO tasks(id,customer_id,action,kind,is_send,status,processing_state,due_date,created_at,updated_at)
          VALUES(?,?,'Synthetic followup','follow_up',1,'open','idle','2000-01-01 10:00','2000-01-01','2000-01-01')""",(self.tid,self.cid))
        self.c.commit()
    def customer(self):return dict(self.c.execute("SELECT * FROM customers WHERE id=?",(self.cid,)).fetchone())
    def contact(self):return dict(self.c.execute("SELECT * FROM contacts WHERE id=?",(self.ctid,)).fetchone())
    def test_active_exact_task_removed_before_generation_and_idempotent(self):
        self.c.execute("""INSERT INTO email_outbox(id,customer_id,task_id,to_addr,status,approval_status,review_held_at)
          VALUES('EML-SYN',?,?,'buyer@polymer.example','awaiting_approval','awaiting_approval','2000-01-01')""",(self.cid,self.tid))
        self.assertEqual(SYNC.due_candidates(self.c),[])
        self.assertEqual(D.reconcile_tasks(self.c)["awaiting_approval"],1)
        self.assertEqual(D.reconcile_tasks(self.c)["awaiting_approval"],0)
        self.assertEqual(self.c.execute("SELECT processing_state FROM tasks WHERE id=?",(self.tid,)).fetchone()[0],"awaiting_approval")
        self.assertEqual(tuple(self.c.execute("SELECT status,review_held_at FROM email_outbox").fetchone()),("awaiting_approval","2000-01-01"))
    def test_true_superseded_cadence_closed_without_active_draft(self):
        import task_work_service as T
        self.c.execute("UPDATE tasks SET task_type='no_reply_followup',note=? WHERE id=?",("【系统节奏任务 customer-cadence-v2】最近外发：2026-11-17 10:00:00；已记录外发 2 次",self.tid))
        self.c.execute("""INSERT INTO email_followup_generation(id,task_id,customer_id,status,block_reason,input_hash,provider,prompt_version,created_at,updated_at)
          VALUES('FUP-SYN',?,?,'blocked','cadence_superseded_by_new_outbound','fixture','fixture','fixture','2000-01-01','2000-01-01')""",(self.tid,self.cid))
        with patch.object(T,"_is_cadence_task",return_value=True),patch.object(T.CCS,"_outbound_history",return_value={"last_at":"2026-11-26 10:00:00","count":3}),patch.object(T.CCS,"ensure_customer_task",return_value={"created":False,"reason":"fixture"}):
            self.assertEqual(D.reconcile_tasks(self.c)["superseded"],1)
        self.assertEqual(self.c.execute("SELECT status FROM tasks WHERE id=?",(self.tid,)).fetchone()[0],"done")
        self.assertEqual(self.c.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
    def test_qev_wait_then_pass_and_dependency_idempotence(self):
        a,c=self.customer(),self.contact()
        self.c.execute("""INSERT INTO crm_qev_verifications(email,status,updated_at) VALUES('buyer@polymer.example','queued','2000-01-01')""")
        with patch.object(Q,"required",return_value=True):
            w=D.qev_snapshot(self.c,a,c)
            self.assertTrue(w)
            self.assertTrue(D.note_dependency(self.c,c,w["reason"],w["fingerprint"]))
            self.assertFalse(D.note_dependency(self.c,c,w["reason"],w["fingerprint"]))
            self.c.execute("""UPDATE crm_qev_verifications SET status='passed',verdict='valid',checked_at='2026-11-27',safe_to_send=1,accept_all=0,disposable=0,role_email=0 WHERE email=?""",(c["email"],))
            self.assertIsNone(D.qev_snapshot(self.c,a,c))
            self.assertTrue(D.clear_dependency(self.c,c));self.assertFalse(D.clear_dependency(self.c,c))
    def test_parallel_history_and_qev_never_call_writer(self):
        a,c=self.customer(),self.contact()
        with patch.object(PAR.FIRST,"_scope"),patch.object(PAR,"candidates",return_value=[(a,c)]),patch.object(PAR.BUDGET,"check",return_value={"allowed":True}),patch.object(D,"historical_block",return_value=True),patch.object(PAR.OFFICIAL,"_ai_first_touch_copy") as writer:
            PAR.prepare_batch(conn=self.c);PAR.prepare_batch(conn=self.c);writer.assert_not_called()
        self.assertEqual(self.c.execute("SELECT count(*) FROM change_log WHERE actor=?",(D.ACTOR,)).fetchone()[0],1)
        with patch.object(PAR.FIRST,"_scope"),patch.object(PAR,"candidates",return_value=[(a,c)]),patch.object(PAR.BUDGET,"check",return_value={"allowed":True}),patch.object(D,"historical_block",return_value=False),patch.object(D,"qev_snapshot",return_value={"reason":"qev_uncertain","fingerprint":"same"}),patch.object(PAR.OFFICIAL,"_ai_first_touch_copy") as writer:
            PAR.prepare_batch(conn=self.c);PAR.prepare_batch(conn=self.c);writer.assert_not_called()
        self.assertEqual(self.c.execute("SELECT count(*) FROM change_log WHERE actor=?",(D.ACTOR,)).fetchone()[0],2)
    def test_nested_audit_keeps_one_per_attempt(self):
        with patch.object(L,"ROOT",self.root),patch.object(L,"production_enabled",return_value=True):
            @L.audited("verified_first_touch_copy")
            def attempt(conn,customer,contact):
                L.record(conn,lane="objective_email_admission",stage="pre_provider",reasons=["qev_uncertain"],customer_id=customer["id"],contact_id=contact["id"],calls=[])
                return None,None,"qev_uncertain"
            attempt(self.c,self.customer(),self.contact());attempt(self.c,self.customer(),self.contact())
            self.assertEqual(L.snapshot(root=self.root)["total"],2)
    def test_repeat_alert_uses_attempt_not_lines(self):
        now=dt.datetime.now(L.TZ);path=self.root/(now.strftime("%Y%m%d")+".jsonl")
        def row(i):return {"timestamp":now.isoformat(),"stage":"pre_provider","task_id":self.tid,"customer_id":self.cid,"reasons":["active_email_outbox:EML-SYN:awaiting_approval"],"attempt_id":str(i)}
        path.write_text("\n".join(json.dumps(row(i)) for i in [0,0,0,1,1,1])+"\n")
        self.assertEqual(D.repeat_incidents(self.c,root=self.root,now=now,threshold=3)["active"],0)
        with path.open("a") as f:f.write(json.dumps(row(2))+"\n")
        self.assertEqual(D.repeat_incidents(self.c,root=self.root,now=now,threshold=3)["active"],1)
        D.repeat_incidents(self.c,root=self.root,now=now,threshold=3)
        self.assertEqual(self.c.execute("SELECT count(*) FROM crm_notifications WHERE dedupe_key LIKE 'dispatch-repeat:%'").fetchone()[0],1)
    def test_begin_lock_retry_only_before_transaction(self):
        fake=Mock();fake.in_transaction=False;fake.execute.side_effect=[sqlite3.OperationalError("database is locked"),None]
        D.begin_immediate(fake,sleep=lambda x:None);self.assertEqual(fake.execute.call_count,2)
        fake.reset_mock();fake.in_transaction=True;fake.execute.side_effect=sqlite3.OperationalError("database is locked")
        with self.assertRaises(sqlite3.OperationalError):D.begin_immediate(fake,sleep=lambda x:None)
        fake.execute.assert_called_once()
    def test_error_detail_has_stage_and_stack(self):
        try:raise sqlite3.OperationalError("database is locked")
        except Exception as exc:err=D.error_detail(exc,"persist_research_result",self.cid)
        self.assertEqual((err["error"],err["error_detail"],err["phase"],err["customer_id"]),("OperationalError","database is locked","persist_research_result",self.cid))
        self.assertTrue(err["stack"])

class PartialFailure(unittest.TestCase):
    def test_run_keeps_later_steps_and_reports_partial(self):
        from test_worker_orchestrator_service import WorkerOrchestratorTests
        f=WorkerOrchestratorTests();f.setUp();self.addCleanup(f.tearDown)
        calls=[]
        def step(name):
            def run(limit):
                calls.append(name)
                return {"ok":True,"procurement_contact_research":{"ok":False,"error":"OperationalError","error_detail":"database is locked"}} if name=="intake_research" else {"ok":True}
            return run
        ORC._STEP_FUNCS.update({n:step(n) for n in ORC.STEP_ORDER})
        r=ORC.run_once(limit=1,requested_by="test")
        self.assertEqual(calls,list(ORC.STEP_ORDER));self.assertFalse(r["ok"])
        self.assertEqual(r["outcome"],"partial_failure");self.assertEqual(r["completed_steps"],len(calls)-1)
        self.assertEqual(ORC.recent_runs(limit=1)["items"][0]["display_status"],"partial_failure")
        self.assertEqual(ORC.partial_failures({"qev":{"ok":True,"action":"waiting"},"quota":{"ok":False,"dependency_paused":True,"error":"wait"}}),[])
