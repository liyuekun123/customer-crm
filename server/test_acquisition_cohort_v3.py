import sqlite3
import unittest
import db
import acquisition_cohort_v3 as C

class CohortTests(unittest.TestCase):
    def setUp(self):
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.addCleanup(self.conn.close)
        for rid,origin in [("R","daily_acquisition"),("M","manual_api")]:
            self.conn.execute("INSERT INTO discovery_runs(id,created_by,status) VALUES(?,?,'completed')",(rid,origin))
        for cid,pid,when,rid in [("C1","P1","2026-10-01 00:00:00","R"),("C2","P2","2026-10-29 00:00:00","R"),("C3","P3","2026-10-01 00:00:00","M")]:
            self.conn.execute("INSERT INTO customers(id,name,created_at,source_ref) VALUES(?,?,?,?)",(cid,cid,"2026-10-02 00:00:00" if cid!="C2" else "2026-10-30 00:00:00",pid))
            self.conn.execute("INSERT INTO prospect_candidates(id,company_name,discovery_run_id,crm_customer_id,created_at,discovery_status) VALUES(?,?,?,?,?,'promoted_to_crm')",(pid,pid,rid,cid,when))
        for eid,when in [("E1","2026-10-03 00:00:00"),("E2","2026-10-04 00:00:00"),("E3","2026-11-02 00:00:00")]:
            self.conn.execute("INSERT INTO email_outbox(id,customer_id,created_at,approved_at,sent_at) VALUES(?,'C1',?,?,?)",(eid,when,when,when))
        for eid,intent,when in [("V1","自动回复","2026-10-04 00:00:00"),("V2","询价","2026-10-20 00:00:00")]:
            self.conn.execute("INSERT INTO events(id,customer_id,channel,direction,event_type,intent,occurred_at_bj) VALUES(?,'C1','email','in','客户回复',?,?)",(eid,intent,when))
    def test_maturity_dedup_and_reply(self):
        before=self.conn.total_changes
        self.conn.execute("PRAGMA query_only=ON")
        r=C.report(self.conn,start="2026-10-01",end="2026-11-01",as_of="2026-11-01")
        self.assertEqual(r["origins"],{"daily_acquisition":2,"manual_api":1})
        self.assertEqual(r["windows"]["D7"]["mature_candidates"],1)
        self.assertEqual(r["windows"]["D7"]["metrics"]["sent"]["numerator"],1)
        self.assertEqual(r["windows"]["D7"]["metrics"]["replied"]["numerator"],0)
        self.assertEqual(r["windows"]["D30"]["metrics"]["replied"]["numerator"],1)
        self.assertEqual(r["windows"]["D60"]["metrics"]["sent"]["rate"],None)
        self.assertEqual(self.conn.total_changes,before)
    def test_unproven_promotion(self):
        self.conn.execute("UPDATE customers SET source_ref='wrong' WHERE id='C1'")
        r=C.report(self.conn,start="2026-10-01",end="2026-11-01",as_of="2026-11-01")
        self.assertEqual(r["data_gaps"]["unproven_promotion_link"],1)
        self.assertEqual(r["windows"]["D30"]["metrics"]["sent"]["numerator"],0)
    def test_invalid_window(self):
        with self.assertRaises(ValueError):
            C.report(self.conn,start="2026-11-01",end="2026-12-01",as_of="2026-11-01")

    def test_exact_background_lineage_and_conflict(self):
        import json
        for oid,actor in [("O1","orchestrator_background"),("O2","web")]:
            self.conn.execute("INSERT INTO worker_orchestrator_runs(id,mode,status,requested_by,started_at,created_at,updated_at) VALUES(?,'execute','completed',?,'2026-10-01','2026-10-01','2026-10-01')",(oid,actor))
        def step(oid):
            self.conn.execute("INSERT INTO worker_orchestrator_steps(id,run_id,step_index,step_name,status,result_json,created_at,updated_at) VALUES(?,?,1,'daily_acquisition','completed',?,'2026-10-01','2026-10-01')",("S"+oid,oid,json.dumps({"discovery_run_id":"R"})))
        step("O1")
        kwargs=dict(start="2026-10-01",end="2026-11-01",as_of="2026-11-01")
        r=C.report(self.conn,**kwargs)
        self.assertEqual(r["controller_trigger_counts"],{"background_verified":2})
        self.assertEqual(r["windows"]["D30"]["trigger_metrics"]["background_verified"]["metrics"]["sent"]["numerator"],1)
        step("O2")
        r=C.report(self.conn,**kwargs)
        self.assertEqual(r["controller_trigger_counts"],{"ambiguous":2})
        self.assertNotIn("background_verified",r["windows"]["D30"]["trigger_metrics"])
