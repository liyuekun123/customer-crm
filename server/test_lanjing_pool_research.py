"""Historical Lanjing pool leads -> real research calendar, with no outreach."""
import datetime as dt
import os
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import db
import company_runtime_scope as SCOPE
import lanjing_pool_research_service as POOL


class LanjingPoolTests(unittest.TestCase):
    def setUp(self):
        handle, path = tempfile.mkstemp(prefix="lanjing-pool-test-", suffix=".db")
        os.close(handle)
        os.unlink(path)
        self.path = path
        self.previous = db.DB_PATH
        db.DB_PATH = self.path
        self.company = patch.object(SCOPE, "active_company", return_value="LANJING")
        self.dbfile = patch.object(SCOPE, "LANJING_DB", __import__("pathlib").Path(self.path))
        self.real_allowed = POOL._historical_research_allowed
        self.history = patch.object(POOL, "_historical_research_allowed", return_value=True)
        for guard in (self.company,self.dbfile,self.history):guard.start()
        self.conn = db.get_conn()
        db.init_db(self.conn)
        self.conn.execute(
            """CREATE TABLE lanjing_history_links(
                 lanjing_customer_id TEXT PRIMARY KEY,
                 legacy_customer_id TEXT NOT NULL,
                 shared_identity_id TEXT NOT NULL)"""
        )
        for i in range(1, 15):
            state = "待人工审核" if i in (12,13) else "待开发"
            excluded = int(state=="待人工审核")
            self.conn.execute(
                """INSERT INTO customers(id,name,domain,country,customer_type,status,
                        excluded,source_primary,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,'shared_knowledge_luoke',?,?)""",
                (f"CUS-{i:04}",f"Polymer Company {i}",f"company{i}.example",
                 "India","masterbatch",state,excluded,"2026-10-21","2026-10-21"),
            )
            self.conn.execute(
                """INSERT INTO lanjing_history_links(
                       lanjing_customer_id,legacy_customer_id,shared_identity_id)
                   VALUES(?,?,?)""",
                (f"CUS-{i:04}",f"CUS-{i+100:04}",f"LUK-CUS-{i+100:04}"),
            )
        self.conn.commit()
        self.clock=dt.datetime(2026,10,21,19,30,tzinfo=ZoneInfo("Asia/Shanghai"))

    def tearDown(self):
        self.conn.close()
        for guard in (self.history,self.dbfile,self.company):guard.stop()
        db.DB_PATH=self.previous
        if os.path.exists(self.path):os.unlink(self.path)

    def test_automatically_planned_research_is_future_real_internal_work(self):
        first=POOL.plan(self.conn,current=self.clock)
        second=POOL.plan(self.conn,current=self.clock)
        self.assertGreaterEqual(len(first["created"]),8)
        self.assertEqual(second["created"],[])
        tasks=[dict(r) for r in self.conn.execute(
            "SELECT * FROM tasks WHERE task_type='lanjing_pool_research'")]
        self.assertTrue(all(r["is_send"]==0 and r["status"]=="open" for r in tasks))
        self.assertTrue(all(r["kind"]=="action" for r in tasks))
        self.assertTrue(all(r["customer_id"] not in ("CUS-0012","CUS-0013") for r in tasks))
        self.assertTrue(all(r["due_date"][:10]>="2026-10-21" for r in tasks))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM whatsapp_outbox").fetchone()[0],0)
        advanced=POOL.plan(self.conn,current=self.clock+dt.timedelta(minutes=25))
        self.assertEqual(advanced["created"],[])
        import task_work_service as TWS
        self.assertFalse(any(t["task_type"]=="lanjing_pool_research"
            for t in TWS._load_open_tasks(self.conn)))

    def test_p2_weekend_slots_and_existing_monday_queue_rebalance(self):
        saturday = dt.datetime(2026,10,24,10,0,tzinfo=ZoneInfo("Asia/Shanghai"))
        self.assertEqual(POOL._planned_slots(saturday,length=1),["2026-10-24 00:00:00"])
        self.assertEqual(POOL._planned_slots(saturday,length=51)[50],"2026-10-25 00:00:00")
        planned = POOL.plan(self.conn,current=self.clock)
        self.assertTrue(planned["created"])
        self.conn.execute(
            "UPDATE tasks SET due_date='2026-10-26 00:00:00' WHERE task_type='lanjing_pool_research'"
        )
        self.conn.commit()
        result=POOL.rebalance_open_slots(self.conn,current=saturday)
        self.assertGreater(result["changed"],0)
        self.assertGreater(result["today_queue"],0)
        self.assertTrue(all(
            str(r["due_date"]).startswith("2026-10-24")
            for r in self.conn.execute(
                "SELECT due_date FROM tasks WHERE task_type='lanjing_pool_research' AND status='open'"
            )
        ))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)

    def test_live_research_is_audit_only_and_does_not_create_send_queue(self):
        def fake_research(_url, _products):
            return {"website":"https://company1.example","pages":[
                {"url":"https://company1.example/contact","page_type":"contact",
                 "text":"Plastic masterbatch producer with additive research."}],
                "contact_research_status":"no_contact_found","contacts":[],
                "contact_candidates":[],"errors":[]}
        result=POOL.run_once(current=self.clock,research_fn=fake_research)
        self.assertEqual(result["action"],"researched")
        self.assertFalse(result["sent"])
        self.assertFalse(result["outbound_created"])
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_type='lanjing_pool_research' AND processing_state='pool_retry'"
        ).fetchone()[0],1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM whatsapp_outbox").fetchone()[0],0)
        advanced=POOL.plan(self.conn,current=self.clock+dt.timedelta(minutes=35))
        self.assertEqual(advanced["created"],[])

    def test_luoke_company_guard_cannot_plan_work(self):
        with patch.object(SCOPE,"active_company",return_value="LUOKE"):
            with self.assertRaises(RuntimeError):
                POOL.plan(self.conn,current=self.clock)

    def test_legacy_restriction_blocks_research_enqueue(self):
        with patch.object(POOL,"_historical_research_allowed",return_value=False):
            self.assertEqual(POOL.plan(self.conn,current=self.clock)["created"],[])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tasks").fetchone()[0],0)

    def test_real_customer_reply_outranks_generic_masterbatch_label(self):
        customer={"id":"CUS-A","name":"Polymer",
                  "country":"India","domain":"polymer.example",
                  "customer_type":"masterbatch","legacy_customer_id":"CUS-0098"}
        history={"evidence":[
            {"evidence_id":"e1","evidence_kind":"customer_reply","direction":"in",
             "observed_at":"2026-10-20 11:00:00",
             "summary":"Please share the quotation for AO-168 20 ton."},
            {"evidence_id":"e2","evidence_kind":"customer_reply","direction":"in",
             "observed_at":"2026-10-20 11:00:00",
             "summary":"客户回复 | Please share the quotation for AO-168 20 ton."},
        ]}
        with patch.object(POOL.KNOWLEDGE,"history",return_value=history):
            score=POOL._historical_priority(customer)
        self.assertGreater(score["score"],150)
        self.assertEqual(len(score["evidence_refs"]),1,
                         "duplicated CRM copies of one RFQ cannot double score")
        self.assertIn("客户主动询价",score["signals"])
        self.assertFalse(score["contact_authorization"])

    def test_negative_direct_customer_reply_suppresses_research(self):
        with patch.object(POOL,"_historical_research_allowed",self.real_allowed),\
             patch.object(POOL.KNOWLEDGE,"history",return_value={
            "evidence":[{"direction":"in","observed_at":"2026-10-02",
                         "evidence_kind":"customer_reply",
                         "summary":"We buy our needs from the local\nmarket."}],
            "historical_only":{"excluded":False},
            "contact_eligibility":"verify_new_company_contact_rights",
            "restrictions":[],
        }):
            self.assertFalse(POOL._historical_research_allowed("CUS-0205"))

    def test_reprioritize_changes_only_internal_unstarted_tasks(self):
        POOL.plan(self.conn,current=self.clock)
        def priorities(customer):
            value=500 if customer["id"]=="CUS-0011" else 100
            return {"score":value,"signals":["客户主动询价"] if value>100 else [],
                    "evidence_refs":[],"historical_only":True,"contact_authorization":False}
        with patch.object(POOL,"_historical_priority",side_effect=priorities):
            first=POOL.reprioritize_open_plan(self.conn,current=self.clock)
            second=POOL.reprioritize_open_plan(self.conn,current=self.clock)
        self.assertTrue(first["ok"])
        self.assertEqual(first["top_scores"][0]["customer_id"],"CUS-0011")
        self.assertEqual(second["created"],[])
        self.assertEqual(second["cancelled"],[])
        self.assertEqual(second["rescheduled"],[])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM whatsapp_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) FROM tasks WHERE task_type='lanjing_pool_research' AND status='open'"
        ).fetchone()[0],12)

    def test_micro_batch_research_is_bounded_and_excluded_from_human_today(self):
        from queries import workbench
        def fake_research(_url, _products):
            return {"website":"https://company1.example","pages":[],
                    "contact_research_status":"no_contact_found","contacts":[],
                    "contact_candidates":[],"errors":[]}
        result=POOL.run_batch(current=self.clock,research_fn=fake_research)
        self.assertEqual(result["researched"],3)
        self.assertFalse(result["sent"])
        with patch("queries.wa_due",return_value={"items":[],"no_tz":[]}):
            buckets=workbench(self.conn,today="2026-10-21")
        self.assertEqual(buckets["counts"]["due_today"],0)
        self.assertEqual(buckets["counts"]["planned_today"],0)
        self.assertEqual(buckets["counts"]["planned_soon"],0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM whatsapp_outbox").fetchone()[0],0)

    def test_rebalance_legacy_schedule_preserves_completed_daily_quota(self):
        POOL.plan(self.conn,current=self.clock)
        self.conn.execute(
            "UPDATE tasks SET due_date='2026-10-22 10:00:00' "
            "WHERE task_type='lanjing_pool_research' AND status='open'"
        )
        for i in range(6):
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,action,kind,status,task_type,
                       created_at,updated_at)
                   VALUES(?,?,?,'info','done','lanjing_pool_research',?,?)""",
                (f"TSK-OLD-{i}",f"CUS-{i+1:04}","Previous research",
                 "2026-10-21","2026-10-21 10:00:00"),
            )
        self.conn.commit()
        result=POOL.rebalance_open_slots(self.conn,current=self.clock)
        self.assertEqual(result["daily_limit"],50)
        self.assertEqual(result["completed_today"],6)
        self.assertEqual(result["today_queue"],12)
        self.assertEqual(self.conn.execute(
            "SELECT MIN(due_date) FROM tasks WHERE task_type='lanjing_pool_research' "
            "AND status='open'"
        ).fetchone()[0],"2026-10-21 00:06:00")
        again=POOL.rebalance_open_slots(self.conn,current=self.clock)
        self.assertEqual(again["changed"],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM email_outbox").fetchone()[0],0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM whatsapp_outbox").fetchone()[0],0)

    def test_daily_cap_stops_micro_batches(self):
        self.assertEqual(POOL.DAILY_MAX,50)
        self.assertEqual(POOL.PLAN_LIMIT,150)
        slots=POOL._planned_slots(self.clock)
        self.assertEqual(len(slots),150)
        self.assertEqual(sum(x.startswith('2026-10-21 ') for x in slots),50)
        self.assertEqual(sum(x.startswith('2026-10-22 ') for x in slots),50)
        self.assertEqual(slots[49], '2026-10-21 00:49:00')
        for n in range(50):
            self.conn.execute(
                """INSERT INTO tasks(id,customer_id,action,kind,status,task_type,
                         created_at,updated_at)
                   VALUES(?,?,?,'info','done','lanjing_pool_research',?,?)""",
                (f"TSK-CAP-{n}",f"CUS-{n%11+1:04}","Finished research",
                 "2026-10-21","2026-10-21 12:00:00"))
        self.conn.commit()
        result=POOL.run_batch(current=self.clock,research_fn=lambda *_: {})
        self.assertEqual(result["researched"],0)
        self.assertEqual(result["results"][0]["action"],"daily_cap")

    def test_reprioritized_cancel_is_not_permanent_exclusion(self):
        POOL.plan(self.conn,current=self.clock)
        row=self.conn.execute("SELECT * FROM tasks ORDER BY id LIMIT 1").fetchone()
        self.conn.execute("UPDATE tasks SET status='cancelled',processing_state='pool_reprioritized' WHERE id=?",(row["id"],))
        self.conn.commit()
        result=POOL.plan(self.conn,current=self.clock)
        self.assertEqual([x["customer_id"] for x in result["created"]],[row["customer_id"]])
        self.assertEqual(POOL.plan(self.conn,current=self.clock)["created"],[])
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?",(row["id"],)).fetchone()[0],"cancelled")

    def test_human_or_customer_cancel_is_not_requeued(self):
        POOL.plan(self.conn,current=self.clock)
        self.conn.execute("UPDATE tasks SET status='cancelled',processing_state='historical_customer_declined'")
        self.conn.commit()
        self.assertEqual(POOL.plan(self.conn,current=self.clock)["created"],[])

    def test_failed_research_retries_are_bounded_and_not_reported_done(self):
        POOL.plan(self.conn,current=self.clock)
        row=self.conn.execute("SELECT * FROM tasks ORDER BY id LIMIT 1").fetchone()
        self.conn.execute("UPDATE tasks SET status='cancelled' WHERE id<>?",(row["id"],))
        self.conn.commit()
        fake=lambda *_: {"pages":[],"contacts":[],"errors":[{"error":"read timed out"}],
                         "contact_research_status":"needs_manual_review"}
        for attempt,clock in enumerate((self.clock,self.clock+dt.timedelta(hours=7),
                                        self.clock+dt.timedelta(hours=56)),1):
            result=POOL.run_once(current=clock,research_fn=fake)
            state=dict(self.conn.execute("SELECT * FROM tasks WHERE id=?",(row["id"],)).fetchone())
            self.assertEqual(state["status"],"open")
            self.assertEqual(state["kind"],"waiting")
            self.assertEqual(state["attempt_index"],attempt)
            self.assertEqual(state["processing_state"],"pool_retry" if attempt<3 else "pool_evidence_review")
            self.assertFalse(result["sent"])
        self.assertEqual(POOL.run_once(current=self.clock+dt.timedelta(days=28),research_fn=fake)["action"],"future_plan")
        review=POOL.run_once(current=self.clock+dt.timedelta(days=34),research_fn=fake)
        self.assertEqual(review["continuation"]["state"],"pool_evidence_review")
        self.assertEqual(review["continuation"]["attempt"],4)
        self.assertEqual(POOL.run_once(current=self.clock+dt.timedelta(days=35),research_fn=fake)["action"],"future_plan")
        self.assertEqual(self.conn.execute("SELECT count(*) FROM email_outbox").fetchone()[0],0)

    def test_old_false_completion_recovers_once_but_real_suppression_does_not(self):
        import json
        POOL.plan(self.conn,current=self.clock)
        row=self.conn.execute("SELECT * FROM tasks ORDER BY id LIMIT 1").fetchone()
        self.conn.execute("UPDATE tasks SET status='done',processing_state='completed',note=? WHERE id=?",
                          ("官网背调结果："+json.dumps({"status":"needs_manual_review","errors":[{"error":"timeout"}]}),row["id"]))
        self.conn.commit()
        with patch.object(POOL,"_historical_research_allowed",return_value=False):
            self.assertEqual(POOL.recover_unfinished_research(self.conn,current=self.clock)["count"],0)
        dry=POOL.recover_unfinished_research(self.conn,current=self.clock)
        self.assertEqual(dry["count"],1)
        self.assertEqual(self.conn.execute("SELECT status FROM tasks WHERE id=?",(row["id"],)).fetchone()[0],"done")
        self.assertEqual(POOL.recover_unfinished_research(self.conn,current=self.clock,apply=True)["count"],1)
        self.assertEqual(POOL.recover_unfinished_research(self.conn,current=self.clock,apply=True)["count"],0)

    def test_later_mx_failure_reopens_research_without_resetting_attempts(self):
        import json
        POOL.plan(self.conn,current=self.clock)
        row=self.conn.execute("SELECT * FROM tasks ORDER BY id LIMIT 1").fetchone()
        self.conn.execute("UPDATE tasks SET status='done',processing_state='completed',attempt_index=3,note=? WHERE id=?",
                          ("官网背调结果："+json.dumps({"status":"actionable_contact_found","created_contacts":1}),row["id"]))
        self.conn.execute("INSERT INTO contacts(id,customer_id,email,verify_result,is_do_not_send) VALUES('BAD',?,'bad@example.com','无MX',1)",
                          (row["customer_id"],))
        self.conn.commit()
        self.assertEqual(POOL.recover_unfinished_research(self.conn,current=self.clock,apply=True)["count"],1)
        task=dict(self.conn.execute("SELECT * FROM tasks WHERE id=?",(row["id"],)).fetchone())
        self.assertEqual(task["attempt_index"],3)
        self.assertEqual(task["processing_state"],"pool_evidence_review")
        self.assertEqual(task["due_date"],"2026-11-20 19:30:00")

    def test_stale_research_wait_reuses_saved_same_domain_email(self):
        POOL.plan(self.conn,current=self.clock)
        task=self.conn.execute(
            "SELECT * FROM tasks ORDER BY id LIMIT 1").fetchone()
        domain=self.conn.execute(
            "SELECT domain FROM customers WHERE id=?",
            (task['customer_id'],)).fetchone()[0]
        self.conn.execute("""UPDATE tasks SET processing_state='pool_evidence_review',
            attempt_index=3,due_date='2026-12-01 08:00:00'
            WHERE id=?""",(task['id'],))
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,email,source,verify_result,is_do_not_send)
            VALUES('SAVED',?,?,
            'LUOKE_SAVED_CONTACT:OLD','待核验',0)""",
            (task['customer_id'],'info@'+domain))
        self.conn.commit()
        result=POOL.reconcile_existing_contact_candidates(self.conn,
                                                        current=self.clock)
        self.assertEqual(result['count'],1)
        state=dict(self.conn.execute(
            "SELECT * FROM tasks WHERE id=?",(task['id'],)).fetchone())
        self.assertEqual((state['status'],state['processing_state']),
                         ('done','completed'))
        self.assertIn('previously_saved_candidate',state['note'])
        self.assertEqual(POOL.reconcile_existing_contact_candidates(
            self.conn,current=self.clock)['count'],0)
        self.assertEqual(self.conn.execute(
            'SELECT count(*) FROM email_outbox').fetchone()[0],0)
        self.conn.execute("""UPDATE contacts SET verify_result='无MX',
            is_do_not_send=1 WHERE id='SAVED'""")
        self.conn.commit()
        recovered=POOL.recover_unfinished_research(self.conn,
            current=self.clock,apply=True)
        self.assertEqual(recovered['count'],1)

    def test_stale_research_wait_does_not_accept_other_company_domain(self):
        POOL.plan(self.conn,current=self.clock)
        task=self.conn.execute(
            "SELECT * FROM tasks ORDER BY id LIMIT 1").fetchone()
        self.conn.execute("""INSERT INTO contacts
            (id,customer_id,email,source,verify_result,is_do_not_send)
            VALUES('WRONG',?,'info@unrelated.example',
            'LUOKE_SAVED_CONTACT:OLD','待核验',0)""",(task['customer_id'],))
        self.conn.commit()
        result=POOL.reconcile_existing_contact_candidates(self.conn,
                                                         current=self.clock)
        self.assertEqual(result['count'],0)

    def test_official_generic_referral_opt_in_preserves_verification_hold(self):
        import crm_contact_research_service as R
        cust=dict(self.conn.execute("SELECT * FROM customers WHERE id='CUS-0001'").fetchone())
        candidate={"email":"info@company1.example","source_url":"https://company1.example/contact",
                   "source_type":"company_contact_page","role_type":"general",
                   "source_text":"Contact: info@company1.example"}
        research={"contacts":[candidate]}
        self.assertEqual(R.persist_candidates(self.conn,cust,research)["created"],[])
        result=R.persist_candidates(self.conn,cust,research,allow_official_referral=True)
        self.assertEqual(len(result["created"]),1)
        row=dict(self.conn.execute("SELECT * FROM contacts WHERE id=?",(result["created"][0]["id"],)).fetchone())
        # Pending technical verification is not a genuine opt-out.
        self.assertEqual(row["is_do_not_send"],0)
        self.assertEqual(row["verify_result"],"待核验")
        self.assertEqual(row["is_primary"],0)
        self.assertNotEqual(row["role_class"],"采购")
        self.assertEqual(R.persist_candidates(self.conn,cust,research,allow_official_referral=True)["created"],[])
        other={"contacts":[{**candidate,"email":"info@unrelated.example","source_url":"https://unrelated.example/contact"}]}
        self.assertEqual(R.persist_candidates(self.conn,cust,other,allow_official_referral=True)["created"],[])



if __name__=="__main__":
    unittest.main()
