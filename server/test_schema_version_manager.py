"""Isolated version history, drift, rollback and rehearsal boundary tests."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import schema_version_manager as M
import sqlite_connection_policy as P


class VersionManagerTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(prefix="crm-schema-rehearsal-")
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"fixture.db"
        self.addCleanup(patch.stopall)
        patch.dict(os.environ,{"CRM_TEST_MODE":"1","CRM_DB":str(self.path)}).start()
        with closing(sqlite3.connect(self.path)) as c:
            c.executescript("CREATE TABLE customers(id TEXT PRIMARY KEY,name TEXT); INSERT INTO customers VALUES('F1','Fixture');")
        self.registry=(M.Migration(1,"add_note",b"ALTER TABLE customers ADD COLUMN note TEXT DEFAULT 'a;b';"),
                       M.Migration(2,"add_audit",b"CREATE TABLE review_log(id INTEGER PRIMARY KEY,customer_id TEXT REFERENCES customers(id)); CREATE INDEX review_idx ON review_log(customer_id);"))

    def audit(self):
        with closing(P.read_only(self.path)) as c:return M.audit(c)

    def plan(self,registry=None):
        with closing(P.read_only(self.path)) as c:return M.plan(c,self.registry if registry is None else registry)

    def apply(self,registry=None,**kw):
        items=self.registry if registry is None else registry
        kw.setdefault("expected_plan_sha256",self.plan(items)["plan_sha256"])
        return M.apply_rehearsal(self.path,items,**kw)

    def test_dry_run_apply_repeat_and_fixture_data(self):
        before=self.audit()
        dry=self.apply(dry_run=True)
        self.assertEqual(self.audit(),before)
        applied=self.apply()
        self.assertEqual(applied["schema_sha256"],dry["schema_sha256"])
        self.assertEqual(applied["applied_versions"],[1,2])
        self.assertEqual([r["version"] for r in self.audit()["history"]],[0,1,2])
        self.assertEqual(self.apply()["applied_versions"],[])
        with closing(P.read_only(self.path)) as c:
            self.assertEqual(tuple(c.execute("SELECT id,name,note FROM customers").fetchone()),("F1","Fixture","a;b"))

    def test_baseline_adoption_does_not_claim_historical_execution(self):
        before=self.audit()
        self.apply(())
        result=self.audit()
        self.assertEqual(before["schema_sha256"],result["schema_sha256"])
        self.assertEqual(len(result["history"]),1)
        self.assertEqual(result["history"][0]["name"],M.BASELINE_NAME)
        self.assertEqual(self.apply()["applied_versions"],[1,2])

    def test_atomic_rollback_second_migration_failure(self):
        bad=(self.registry[0],M.Migration(2,"broken",b"CREATE TABLE extra(id INTEGER); CREATE INDEX bad_idx ON absent(x);"))
        before=self.audit()
        with self.assertRaises((sqlite3.Error,M.MigrationRefused)):self.apply(bad)
        self.assertEqual(self.audit(),before)

    def test_rollback_preserves_already_applied_prefix(self):
        self.apply(self.registry[:1]);before=self.audit()
        bad=(self.registry[0],M.Migration(2,"broken",b"CREATE TABLE extra(id INTEGER); DROP TABLE customers;"))
        with self.assertRaises(M.MigrationRefused):self.apply(bad)
        self.assertEqual(self.audit(),before)

    def test_changed_script_or_missing_version_rejected(self):
        self.apply()
        with self.assertRaises(M.MigrationRefused):
            self.plan((M.Migration(1,"add_note",self.registry[0].sql+b" -- edited"),self.registry[1]))
        with self.assertRaises(M.MigrationRefused):self.plan(self.registry[:1])
        with self.assertRaises(M.MigrationRefused):self.plan(self.registry[::-1])

    def test_untracked_schema_drift_and_bad_ledger(self):
        self.apply()
        with closing(sqlite3.connect(self.path)) as c:c.execute("CREATE TABLE unmanaged(id)")
        with self.assertRaisesRegex(M.MigrationRefused,"drift"):self.plan()
        with closing(sqlite3.connect(self.path)) as c:
            c.execute("DROP TABLE unmanaged")
            c.execute("UPDATE crm_schema_migrations SET checksum=? WHERE version=1",("0"*64,))
            c.commit()
        with self.assertRaisesRegex(M.MigrationRefused,"checksum"):self.plan()

    def test_stale_plan_and_existing_object_refused(self):
        old=self.plan()["plan_sha256"]
        with closing(sqlite3.connect(self.path)) as c:c.execute("CREATE TABLE unmanaged(id)")
        with self.assertRaisesRegex(M.MigrationRefused,"Plan changed"):self.apply(expected_plan_sha256=old)
        before=self.audit()
        with self.assertRaisesRegex(M.MigrationRefused,"pre-existing"):
            self.apply((M.Migration(1,"overlap",b"CREATE TABLE IF NOT EXISTS unmanaged(id);"),))
        self.assertEqual(self.audit(),before)

    def test_disallowed_statements_leave_no_ledger_or_data_changes(self):
        before=self.audit()
        for sql in (b"DELETE FROM customers;",b"COMMIT;",b"PRAGMA writable_schema=ON;",
                    b"ATTACH DATABASE ':memory:' AS extra;",b"CREATE TABLE stolen AS SELECT * FROM customers;",
                    b"CREATE TABLE crm_schema_migrations(id);",b"CREATE TEMP TABLE x(id);",
                    b"CREATE INDEX stolen ON crm_schema_migrations(version);",b"ALTER TABLE customers RENAME TO stolen;",
                    b"CREATE TABLE missing_semicolon(id)"):
            with self.subTest(sql=sql):
                with self.assertRaises((M.MigrationRefused,sqlite3.Error)):
                    self.apply((M.Migration(1,"forbidden",sql),))
                self.assertEqual(self.audit(),before)

    def test_fk_violation_refused_without_ledger(self):
        with closing(sqlite3.connect(self.path)) as c:
            c.execute("CREATE TABLE orphan(id REFERENCES customers(id))")
            c.execute("INSERT INTO orphan VALUES('missing')")
            c.commit()
        before=self.audit()
        with self.assertRaisesRegex(M.MigrationRefused,"foreign key"):self.apply()
        self.assertEqual(self.audit(),before)

    def test_apply_outside_private_sandbox_refused(self):
        with tempfile.TemporaryDirectory(prefix="not-rehearsal-") as tmp:
            p=Path(tmp)/"fixture.db"
            with closing(sqlite3.connect(p)):pass
            with self.assertRaises(M.MigrationRefused):
                M.apply_rehearsal(p,(),expected_plan_sha256="not-reviewed")
        link=self.path.parent/"alias.db";link.symlink_to(self.path)
        with self.assertRaises(M.MigrationRefused):
            M.apply_rehearsal(link,(),expected_plan_sha256="not-reviewed")
        with patch.dict(os.environ,{"CRM_TEST_MODE":"0"}):
            with self.assertRaises(M.MigrationRefused):self.apply()

    def test_concurrent_same_plan_only_one_commit(self):
        expected=self.plan()["plan_sha256"]
        code="""import sys
from pathlib import Path
import schema_version_manager as M
try:
 M.apply_rehearsal(Path(sys.argv[1]),(M.Migration(1,'add_note',b"ALTER TABLE customers ADD COLUMN note TEXT DEFAULT 'a;b';"),M.Migration(2,'add_audit',b"CREATE TABLE review_log(id INTEGER PRIMARY KEY,customer_id TEXT REFERENCES customers(id)); CREATE INDEX review_idx ON review_log(customer_id);")),expected_plan_sha256=sys.argv[2])
except M.MigrationRefused:
 print('refused');sys.exit(2)
print('applied')
"""
        env=dict(os.environ,PYTHONPATH=str(Path(M.__file__).parent))
        ps=[subprocess.Popen([sys.executable,"-c",code,str(self.path),expected],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) for _ in range(2)]
        try:
            reports=[p.communicate(timeout=15) for p in ps]
            self.assertEqual(sorted(p.returncode for p in ps),[0,2],reports)
            self.assertEqual(len(self.audit()["history"]),3)
        finally:
            for p in ps:
                if p.poll() is None:p.kill();p.wait()

    def test_process_exit_mid_migration_recovers_atomically(self):
        before=self.audit()
        expected=self.plan()["plan_sha256"]
        code="""import os,sys
from pathlib import Path
import schema_version_manager as M
original=M._exec_additive
def crash(conn,sql):
 original(conn,sql)
 os._exit(77)
M._exec_additive=crash
M.apply_rehearsal(Path(sys.argv[1]),(M.Migration(1,'add_note',b"ALTER TABLE customers ADD COLUMN note TEXT DEFAULT 'a;b';"),M.Migration(2,'add_audit',b"CREATE TABLE review_log(id INTEGER PRIMARY KEY,customer_id TEXT REFERENCES customers(id)); CREATE INDEX review_idx ON review_log(customer_id);")),expected_plan_sha256=sys.argv[2])
"""
        # Test WAL recovery as used by the CRM. SQLite itself recovers the
        # abandoned transaction; no destructive reverse migration.
        with closing(sqlite3.connect(self.path)) as c:c.execute("PRAGMA journal_mode=WAL")
        env=dict(os.environ,PYTHONPATH=str(Path(M.__file__).parent))
        result=subprocess.run([sys.executable,"-c",code,str(self.path),expected],env=env,capture_output=True,timeout=15)
        self.assertEqual(result.returncode,77,result.stderr)
        with closing(P.open_connection(self.path,mode="rw",timeout=5)) as c:
            self.assertEqual(c.execute("PRAGMA quick_check").fetchone()[0],"ok")
        self.assertEqual(self.audit(),before)
        self.assertEqual(self.apply()["applied_versions"],[1,2])

    def test_legacy_production_cli_refuses_before_opening_connection(self):
        import migrate
        import db
        for path in (db.LANJING_PRODUCTION_DB_PATH,db.PRODUCTION_DB_PATH):
            with patch.object(migrate,"DB_PATH",path),patch.object(migrate,"get_conn") as connect,patch.object(sys,"argv",["migrate.py"]):
                with self.assertRaisesRegex(SystemExit,"Production legacy migrate refused"):
                    migrate.main()
                connect.assert_not_called()

    def test_registry_pins_actual_historical_file_bytes(self):
        root,raw=M._registry_document()
        self.assertEqual(len(M.rehearsal_registry()),2)
        self.assertEqual(M.production_registry(),())
        bad=dict(raw["legacy_replay_files"][0],sha256="0"*64)
        with self.assertRaisesRegex(M.MigrationRefused,"checksum"):
            M._load_files(root,[bad])
        with self.assertRaises(M.MigrationRefused):
            M._load_files(root,[dict(bad,file="../schema.sql")])

    def test_read_only_legacy_check_does_not_create_missing_database(self):
        absent=self.path.parent/"missing.db"
        env=dict(os.environ,CRM_DB=str(absent),PYTHONPATH=str(Path(M.__file__).parent))
        r=subprocess.run([sys.executable,str(Path(M.__file__).with_name("migrate.py")),"--check"],env=env,capture_output=True,timeout=15)
        self.assertNotEqual(r.returncode,0)
        self.assertFalse(absent.exists())
