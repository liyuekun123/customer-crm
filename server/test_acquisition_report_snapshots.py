import datetime as dt
import fcntl
import os
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import acquisition_report_snapshots as S
import db
import test_m720_iris_shared_prospect_pipeline as SHARED

class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/"synthetic.db"
        self.root=S.root_for(self.path)
        self.conn=sqlite3.connect(self.path)
        self.conn.row_factory=sqlite3.Row
        db.init_db(self.conn)
        self.conn.commit()
        self.addCleanup(self.conn.close)
        self.now=dt.datetime(2026,11,28,10,tzinfo=S.TZ)

    def test_cadences_and_worker_events(self):
        sig={"worker":"r1","research":"h1"}
        t=self.now
        def old(key):
            return {"data":{},"success_epoch":t.timestamp(),"signal":sig.get(S.POLICIES[key][0]),
                    "business_date":t.date().isoformat()}
        for key,minutes in (("conversion-summary",30),("autonomy-audit",60)):
            self.assertFalse(S._due(old(key),key,sig,t+dt.timedelta(minutes=minutes-1)))
            self.assertTrue(S._due(old(key),key,sig,t+dt.timedelta(minutes=minutes)))
        self.assertFalse(S._due(old("cohort"),"cohort",sig,t+dt.timedelta(hours=13)))
        self.assertTrue(S._due(old("cohort"),"cohort",sig,t+dt.timedelta(hours=14)))
        for key,signal in (("qualification","research"),("outcomes","worker")):
            self.assertFalse(S._due(old(key),key,sig,t))
            self.assertTrue(S._due(old(key),key,{**sig,signal:"changed"},t))

    def test_research_change_hash_and_worker_completion(self):
        sig=S._signals(self.conn)
        self.conn.execute("INSERT INTO prospect_candidates(id,company_name) VALUES('PRO-SNAPSHOT','Fictional polymer')")
        self.conn.commit()
        next_sig=S._signals(self.conn)
        self.assertNotEqual(sig["research"],next_sig["research"])
        self.conn.execute("UPDATE prospect_candidates SET company_name='Fictional polymer updated' WHERE id='PRO-SNAPSHOT'")
        self.conn.commit()
        self.assertNotEqual(next_sig["research"],S._signals(self.conn)["research"])
        self.conn.execute("""INSERT INTO worker_orchestrator_runs(id,mode,status,requested_by,started_at,finished_at,created_at,updated_at)
            VALUES('ORC-SNAPSHOT','execute','completed','orchestrator_background','2026-11-28 10:00:00','2026-11-28 10:00:01','2026-11-28 10:00:00','2026-11-28 10:00:01')""")
        self.conn.commit()
        self.assertNotEqual(sig["worker"],S._signals(self.conn)["worker"])

    def test_persistent_success_then_failure_with_retry_cooldown(self):
        def success(conn,key,now):
            self.assertEqual(conn.execute("PRAGMA query_only").fetchone()[0],1)
            return {"synthetic":1}
        with patch.dict(S.POLICIES,{"outcomes":("worker",0)},clear=True):
            a=S.refresh_one(self.path,now=self.now,compute=success)
            self.assertEqual(a["key"],"outcomes")
            self.assertTrue(a["ok"])
            self.assertEqual(S._read(self.root,"outcomes")["data"],{"synthetic":1})
            self.assertEqual(S.refresh_one(self.path,now=self.now,compute=success)["skipped"],"current")
            def fail(*args):raise RuntimeError("private")
            tomorrow=self.now+dt.timedelta(days=1)
            self.assertFalse(S.refresh_one(self.path,now=tomorrow,compute=fail)["ok"])
            old=S._read(self.root,"outcomes")
            self.assertEqual(old["data"],{"synthetic":1})
            self.assertEqual(old["last_error"],"RuntimeError")
            self.assertNotIn("private",str(old))
            self.assertEqual(S.refresh_one(self.path,now=tomorrow+dt.timedelta(seconds=1),compute=success)["skipped"],"current")
            self.assertTrue(S.refresh_one(self.path,now=tomorrow+dt.timedelta(seconds=121),compute=success)["ok"])
            self.assertIsNone(S._read(self.root,"outcomes")["last_error"])

    def test_scope_and_no_synchronous_recompute(self):
        self.conn.execute("""INSERT INTO crm_users(id,username,display_name,role,status)
            VALUES('usr_snap_iris','snap_iris','Fictional Iris','sales','active')""")
        self.conn.commit()
        for key in ("qualification","outcomes","cohort"):
            S._write(self.root,key,{"version":S.VERSION,"key":key,"data":{"sentinel":key},
                "success_epoch":self.now.timestamp(),"updated_at":self.now.isoformat(),
                "business_date":self.now.date().isoformat()})
        a=S.read_results(self.conn,"usr_alex",root=self.root,now=self.now)
        b=S.read_results(self.conn,"usr_snap_iris",root=self.root,now=self.now)
        self.assertIn("cohort",a["reports"])
        self.assertNotIn("cohort",b["reports"])
        self.assertEqual(b["reports"]["qualification"]["status"],"ready")
        self.assertEqual(a["reports"]["source-quality"]["status"],"missing")
        self.assertEqual(S.read_results(self.conn,"usr_alex",root=self.root,now=self.now+dt.timedelta(days=1))["reports"]["cohort"]["status"],"stale")
        with self.assertRaises(PermissionError):
            S.read_results(self.conn,"unknown",root=self.root)

    def test_nonoverlap_and_scoped_readonly_connections(self):
        self.root.mkdir()
        fd=os.open(self.root/".writer.lock",os.O_CREAT|os.O_RDWR,0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.assertEqual(S.refresh_one(self.path,compute=lambda *a:self.fail("must not overlap"))["skipped"],"busy")
        finally:
            os.close(fd)
        with S.SQLITE.report_read_only():
            with closing(S.SQLITE.open_connection(self.path,mode="rw",timeout=1)) as c:
                self.assertEqual(c.execute("PRAGMA query_only").fetchone()[0],1)
                with self.assertRaises(sqlite3.OperationalError):
                    c.execute("DELETE FROM prospect_candidates")
        self.assertFalse(S.SQLITE.is_report_read_only())
        self.assertNotEqual(S.root_for(self.path),S.root_for(self.path.with_name("other.db")))

    def test_all_builders_on_readonly_synthetic_db(self):
        with closing(sqlite3.connect(self.path)) as c:
            c.execute("INSERT INTO prospect_candidates(id,company_name,country,domain,website,buyer_fit,country_validation_status) VALUES('PRO-SYN','Fictional Polymer','Italy','synthetic.invalid','https://synthetic.invalid','target_buyer','confirmed')")
            c.commit()
        import company_runtime_scope as SCOPE
        with S.SQLITE.report_read_only(), closing(S.SQLITE.read_only(self.path,rows=True)) as conn, patch.object(db,"DB_PATH",str(self.path)), patch.object(SCOPE,"LANJING_DB",self.path), patch.dict("os.environ",{"CRM_ACTIVE_COMPANY":"LANJING"}), patch("worker_orchestrator_service.status",return_value={}):
            for key in S.POLICIES:
                with self.subTest(key=key):
                    result=S._compute(conn,key,self.now)
                    self.assertIsInstance(result,dict)

class SnapshotHTTPTests(unittest.TestCase):
    def test_today_owner_bundle_and_restored_review_candidates(self):
        fake=SHARED.SharedProspectPipelineTests("test_today_results_are_persisted_only_and_account_scoped")
        fake.setUp()
        self.addCleanup(fake.doCleanups)
        ui=fake.fake
        path=fake.db.execute("PRAGMA database_list").fetchone()[2]
        root=S.root_for(path)
        now=dt.datetime.now(S.TZ)
        S._write(root,"qualification",{"version":S.VERSION,"key":"qualification",
            "data":{"ids":["PRO-M720-READY","PRO-M720-ALEX","PRO-M720-IRIS","PRO-NOT-FOUND"]},
            "success_epoch":now.timestamp(),"updated_at":now.isoformat(),
            "business_date":now.date().isoformat()})
        S._write(root,"operational-health",{"version":S.VERSION,"key":"operational-health",
            "data":{"synthetic_admin_only":True},"success_epoch":now.timestamp(),
            "updated_at":now.isoformat(),"business_date":now.date().isoformat()})
        with patch("acquisition_report_snapshots._compute",side_effect=AssertionError("must not compute")):
            for uid in ("usr_alex","usr_fake_iris"):
                result=ui.get("/api/daily-acquisition/today-results",uid=uid)
                self.assertEqual(result.status_code,200,result.text)
                review=result.json()["review_candidates"]
                self.assertEqual([r["id"] for r in review["items"]],["PRO-M720-READY"])
                self.assertTrue(review["advisory_only"])
                owner=ui.get("/api/today/owner-work",uid=uid)
                self.assertEqual(owner.status_code,200,owner.text)
                data=owner.json()
                self.assertEqual(data["agent_work"]["scope"],"current_employee_real_intake_jobs_and_private_approvals")
                self.assertEqual(data["task_work"]["scope"],"employee_manual_tasks_with_shared_worker_status")
                if uid=="usr_alex":
                    self.assertTrue(data["health"]["data"]["synthetic_admin_only"])
                else:
                    self.assertIsNone(data["health"])
        self.assertEqual(ui.client.get("/api/today/owner-work").status_code,401)

    def test_authenticated_read_and_no_live_report(self):
        fake=SHARED.SharedProspectPipelineTests("test_today_results_are_persisted_only_and_account_scoped")
        fake.setUp()
        self.addCleanup(fake.doCleanups)
        ui=fake.fake
        url="/api/daily-acquisition/report-snapshots"
        self.assertEqual(ui.client.get(url).status_code,401)
        with patch("acquisition_report_snapshots._compute",side_effect=AssertionError("must not compute")):
            admin=ui.get(url,uid="usr_alex")
            iris=ui.get(url)
        self.assertEqual(admin.status_code,200,admin.text)
        self.assertEqual(iris.status_code,200,iris.text)
        self.assertIn("cohort",admin.json()["reports"])
        self.assertNotIn("cohort",iris.json()["reports"])
        self.assertEqual(admin.json()["reports"]["cohort"]["status"],"missing")
        self.assertEqual(ui.get(url+"?kind=unknown").status_code,400)
