import json
import os
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import orchestrator_log_lifecycle as life
import orchestrator_log_codec as codec
import orchestrator_cold_store as cold
import backup


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.d=tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.path=Path(self.d.name)/"synthetic.db"
        self.db=sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
        CREATE TABLE worker_orchestrator_runs(id TEXT PRIMARY KEY,status TEXT,finished_at TEXT,error TEXT,stopped_after TEXT,result_json TEXT);
        CREATE TABLE worker_orchestrator_steps(id TEXT PRIMARY KEY,run_id TEXT,step_index INTEGER,step_name TEXT,status TEXT,finished_at TEXT,error TEXT,result_json TEXT);
        """)
        self.now=datetime(2026,11,27,12)
        self.data={"ok":True,"today":"合成"+("synthetic"*4000)}
        self.raw=json.dumps(self.data,ensure_ascii=False)
        self.testmode=patch.dict(os.environ,{"CRM_TEST_MODE":"1"})
        self.testmode.start()
        self.addCleanup(self.testmode.stop)
        self.add_run("01","2026-10-01 12:00:00")
        self.add_run("02","2026-11-01 12:00:00")
        self.add_run("03","2026-10-01 12:00:00",status="failed")
        self.add_run("04","2026-08-01 12:00:00",status="failed")
        self.add_run("05","2026-10-01 12:00:00",name="daily_acquisition")
        self.add_run("06","2026-10-01 12:00:00",status="running")
        self.add_run("07","2026-10-01 12:00:00",stopped_after="general_task_worker")
        self.add_run("08","2026-10-01 12:00:00",failed_step=True)

    def add_run(self,rid,ts,status="completed",name="recalculate_today",stopped_after=None,failed_step=False):
        payload={"ok":status=="completed","steps":[{"index":1,"name":name,"result":self.data}]}
        self.db.execute("INSERT INTO worker_orchestrator_runs VALUES(?,?,?,?,?,?)",
                        (rid,status,ts,None,stopped_after,json.dumps(payload)))
        self.db.execute("INSERT INTO worker_orchestrator_steps VALUES(?,?,?,?,?,?,?,?)",
                        (rid+":01",rid,1,name,"completed",ts,None,self.raw))
        if failed_step:
            self.db.execute("INSERT INTO worker_orchestrator_steps VALUES(?,?,?,?,?,?,?,?)",
                            (rid+":02",rid,2,"general_task_worker","failed",ts,"mock","{}"))
        compact=codec.encode(self.db,rid,payload)
        self.db.execute("UPDATE worker_orchestrator_runs SET result_json=? WHERE id=?",(compact,rid))
        self.db.commit()

    def test_policy_report_and_no_writes(self):
        before=self.db.total_changes
        self.assertEqual([r[0] for r in life.eligible(self.db,now=self.now)],["01:01","04:01"])
        report=life.report(self.db,now=self.now)
        self.assertEqual(report["eligible"],2)
        self.assertEqual(report["cold_refs"],0)
        self.assertEqual(self.db.total_changes,before)
        self.assertFalse(cold.root_for(self.db).exists())

    def test_roundtrip_idempotence_and_dedup(self):
        runraw=dict(self.db.execute("SELECT id,result_json FROM worker_orchestrator_runs"))
        before={rid:codec.decode(self.db,rid,raw) for rid,raw in runraw.items()}
        self.assertEqual(life.archive_test_batch(self.db,now=self.now)["archived"],2)
        self.assertEqual(life.archive_test_batch(self.db,now=self.now)["archived"],0)
        self.assertEqual(life.report(self.db,now=self.now)["cold_refs"],2)
        self.assertEqual(len(list(cold.root_for(self.db).glob("*.json.gz"))),1)
        for rid,raw in runraw.items():
            self.assertEqual(codec.decode(self.db,rid,raw),before[rid])
        self.assertEqual(self.db.execute("SELECT count(*) FROM worker_orchestrator_steps").fetchone()[0],9)

    def test_missing_or_corrupt_archive_fails_closed(self):
        life.archive_test_batch(self.db,now=self.now)
        ref=self.db.execute("SELECT result_json FROM worker_orchestrator_steps WHERE id='01:01'").fetchone()[0]
        obj=next(cold.root_for(self.db).glob("*.json.gz"))
        obj.write_bytes(b"not gzip")
        with self.assertRaises(ValueError):
            codec.decode_step("recalculate_today",ref,conn=self.db)
        obj.unlink()
        with self.assertRaises(ValueError):
            codec.decode_step("recalculate_today",ref,conn=self.db)

    def test_archive_write_failure_and_cas_rollback(self):
        with patch.object(cold,"put",side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                life.archive_test_batch(self.db,now=self.now)
        self.assertEqual(life.report(self.db,now=self.now)["cold_refs"],0)
        self.db.execute("CREATE TRIGGER abort_archive BEFORE UPDATE ON worker_orchestrator_steps BEGIN SELECT RAISE(ABORT,'mock'); END")
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            life.archive_test_batch(self.db,now=self.now)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(life.report(self.db,now=self.now)["cold_refs"],0)

    def test_backup_self_contained_and_archive_unchanged(self):
        life.archive_test_batch(self.db,now=self.now)
        src_raw=self.db.execute("SELECT result_json FROM worker_orchestrator_runs WHERE id='01'").fetchone()[0]
        want=codec.decode(self.db,"01",src_raw)
        # Existing backup utility must hydrate external refs before rotation.
        with patch.object(backup,"DB_PATH",str(self.path)),patch.object(backup,"BACKUP_DIR",self.d.name+"/backups"),patch.object(backup,"get_conn",side_effect=lambda:sqlite3.connect(self.path)):
            saved=backup.make_backup(keep=2)
        with closing(sqlite3.connect(Path(saved["dir"])/saved["file"])) as restored:
            self.assertEqual(codec.decode(restored,"01",src_raw),want)
            self.assertEqual(life.report(restored,now=self.now)["cold_refs"],0)
            self.assertFalse(cold.root_for(restored).exists())
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone()[0],"ok")
        self.assertEqual(life.report(self.db,now=self.now)["cold_refs"],2)

    def test_production_apply_disabled(self):
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(PermissionError):
                life.archive_test_batch(self.db,now=self.now)

    def test_failed_archive_backup_does_not_rotate_old_verified_snapshot(self):
        life.archive_test_batch(self.db,now=self.now)
        obj=next(cold.root_for(self.db).glob("*.json.gz"))
        obj.unlink()
        dest=Path(self.d.name)/"backups"
        dest.mkdir()
        previous=dest/"luoke_crm-20260101-000000.db"
        previous.write_bytes(b"synthetic previous snapshot")
        with patch.object(backup,"DB_PATH",str(self.path)),patch.object(backup,"BACKUP_DIR",str(dest)),patch.object(backup,"get_conn",side_effect=lambda:sqlite3.connect(self.path)):
            with self.assertRaises(ValueError):
                backup.make_backup(keep=1)
        self.assertEqual(list(dest.iterdir()),[previous])
        self.assertEqual(previous.read_bytes(),b"synthetic previous snapshot")

    def test_cold_objects_are_instance_local(self):
        life.archive_test_batch(self.db,now=self.now)
        ref=self.db.execute("SELECT result_json FROM worker_orchestrator_steps WHERE id='01:01'").fetchone()[0]
        other_path=Path(self.d.name)/"other.db"
        with closing(sqlite3.connect(other_path)) as other:
            self.assertNotEqual(cold.root_for(other),cold.root_for(self.db))
            with self.assertRaises(ValueError):
                codec.decode_step("recalculate_today",ref,conn=other)
            cold.put(other,"recalculate_today",self.raw)
            self.assertEqual(codec.decode_step("recalculate_today",ref,conn=other),self.raw)

    def test_daily_preview_runs_once_and_never_hot_loops_on_error(self):
        clock=[100]
        job=life.DailyPreview(clock=lambda:clock[0],interval=60)
        with patch.object(life,"report",return_value={"mode":"read_only","eligible":2}) as report:
            def connect():
                return sqlite3.connect(self.path)
            self.assertEqual(job.maybe_run(connect)["eligible"],2)
            self.assertIsNone(job.maybe_run(connect))
            self.assertEqual(report.call_count,1)
            clock[0]+=61
            self.assertEqual(job.maybe_run(connect)["eligible"],2)
            self.assertEqual(report.call_count,2)
        clock[0]+=61
        with patch.object(life,"report",side_effect=sqlite3.OperationalError("synthetic")):
            self.assertFalse(job.maybe_run(connect)["ok"])
            self.assertIsNone(job.maybe_run(connect))
        self.assertFalse(cold.root_for(self.db).exists())

    def test_preview_connection_is_read_only_and_instance_scoped(self):
        import db
        with patch.object(db,"DB_PATH",str(self.path)):
            with closing(life.open_preview_connection()) as c:
                with self.assertRaises(sqlite3.OperationalError):
                    c.execute("DELETE FROM worker_orchestrator_steps")
                self.assertEqual(c.execute("SELECT count(*) FROM worker_orchestrator_steps").fetchone()[0],9)

    def test_preview_retry_only_transient_and_bounded(self):
        clock=[100]
        job=life.DailyPreview(clock=lambda:clock[0],interval=86400,retry_interval=300,max_retries=2)
        interrupted=sqlite3.OperationalError("interrupted")
        interrupted.sqlite_errorcode=sqlite3.SQLITE_INTERRUPT
        interrupted.sqlite_errorname="SQLITE_INTERRUPT"
        def connect():
            return sqlite3.connect(self.path)
        with patch.object(life,"report",side_effect=interrupted) as report:
            for i in range(3):
                result=job.maybe_run(connect)
                self.assertEqual(result["sqlite_errorname"],"SQLITE_INTERRUPT")
                self.assertEqual(result["retry_scheduled"],i<2)
                self.assertIsNone(job.maybe_run(connect))
                clock[0]+=300
            self.assertIsNone(job.maybe_run(connect))
            self.assertEqual(report.call_count,3)

    def test_preview_success_resets_retry_budget(self):
        clock=[100]
        job=life.DailyPreview(clock=lambda:clock[0],retry_interval=300,max_retries=1)
        locked=sqlite3.OperationalError("synthetic")
        locked.sqlite_errorcode=sqlite3.SQLITE_BUSY
        locked.sqlite_errorname="SQLITE_BUSY"
        def connect():
            return sqlite3.connect(self.path)
        with patch.object(life,"report",side_effect=[locked,{"mode":"read_only","eligible":2},locked]):
            self.assertTrue(job.maybe_run(connect)["retry_scheduled"])
            clock[0]+=300
            self.assertEqual(job.maybe_run(connect)["eligible"],2)
            clock[0]+=86400
            self.assertTrue(job.maybe_run(connect)["retry_scheduled"])
