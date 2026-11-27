import sys
import sqlite3
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import db_log_vacuum_maintenance as v


class VacuumTests(unittest.TestCase):
    def test_reclaim_preserves_data_and_rejects_running(self):
        with tempfile.TemporaryDirectory() as d:
            with sqlite3.connect(Path(d)/"test.db") as c:
                c.executescript("""
                CREATE TABLE worker_orchestrator_runs(id TEXT PRIMARY KEY,status TEXT);
                CREATE TABLE customers(id TEXT PRIMARY KEY,n TEXT);
                INSERT INTO customers VALUES('fake','synthetic');
                CREATE TABLE logs(id INTEGER PRIMARY KEY,payload TEXT);
                INSERT INTO worker_orchestrator_runs VALUES('fake','running');
                """)
                c.executemany("INSERT INTO logs(payload) VALUES(?)", [("x"*8000,)]*100)
                c.execute("DELETE FROM logs")
                c.commit()
                with self.assertRaisesRegex(RuntimeError,"Active orchestrator"):
                    v.reclaim(c)
                c.execute("UPDATE worker_orchestrator_runs SET status='completed'")
                c.commit()
                before=v.fingerprint(c)
                result=v.reclaim(c)
                self.assertLess(result["after_bytes"],result["before_bytes"])
                self.assertEqual(v.fingerprint(c),before)

    def test_holds_owned_and_released(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);pids={"crm":1,"hub":2}
            c=v.RELEASE.Controller(root,probe=lambda s:{"pid":pids[s],"draining":v.RELEASE.DRAIN.holding(s,root)},pid=lambda s:pids[s],health=lambda s:True)
            def op():
                self.assertTrue(all(v.RELEASE.DRAIN.holding(s,root) for s in pids))
                return {"ok":True}
            self.assertEqual(v.run_held(c,op),{"ok":True})
            self.assertFalse(any(v.RELEASE.DRAIN.holding(s,root) for s in pids))

    def test_wait_without_hold_and_bounded_timeout(self):
        now=[0]; observations=iter((True,True,False))
        v.wait_for_idle(lambda:next(observations),seconds=10,clock=lambda:now[0],sleep=lambda n:now.__setitem__(0,now[0]+n))
        self.assertEqual(now[0],4)
        now[0]=0
        with self.assertRaisesRegex(RuntimeError,"No idle window"):
            v.wait_for_idle(lambda:True,seconds=4,clock=lambda:now[0],sleep=lambda n:now.__setitem__(0,now[0]+n))
