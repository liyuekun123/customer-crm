import asyncio
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock
import release_drain as D

spec=importlib.util.spec_from_file_location("graceful_release",Path(__file__).resolve().parents[1]/"scripts/graceful_release.py")
C=importlib.util.module_from_spec(spec);spec.loader.exec_module(C)

class BarrierTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
    def test_admission_stops_new_units_and_waits_for_old(self):
        marker,lock=D.paths("crm",self.root)
        with D.admission("crm",root=self.root) as ok:
            self.assertTrue(ok)
            marker.write_text("owner")
            with D.admission("crm",root=self.root) as second:self.assertFalse(second)
            fd=D.open_lock(lock)
            try:
                with self.assertRaises(BlockingIOError):fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            finally:os.close(fd)
        fd=D.open_lock(lock)
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        finally:os.close(fd)
        marker.unlink()
        with D.admission("crm",root=self.root) as ok:self.assertTrue(ok)
    def test_service_isolation_and_marker_race(self):
        marker,lock=D.paths("hub",self.root)
        fd=D.open_lock(lock)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with D.admission("hub",root=self.root) as ok:self.assertFalse(ok)
            with D.admission("crm",root=self.root) as ok:self.assertTrue(ok)
        finally:os.close(fd)
    def test_http_not_executed_while_held_and_health_available(self):
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient
        touched=[]
        async def handler(request):
            touched.append(request.method)
            return JSONResponse({"ok":True})
        app=D.BarrierASGI(Starlette(routes=[Route("/business",handler,methods=["POST"]),Route("/health",handler)]),"hub",self.root)
        client=TestClient(app)
        self.assertEqual(client.post("/business").status_code,200)
        D.paths("hub",self.root)[0].write_text("hold")
        self.assertEqual(client.post("/business").status_code,503)
        self.assertTrue(client.get("/__release_drain_health").json()["draining"])
        self.assertEqual(touched,["POST"])
        self.assertEqual(client.get("/health").status_code,200)

class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.pids={"crm":100,"hub":200};self.stops=[];self.t=0
        def probe(s):return {"pid":self.pids[s],"draining":D.holding(s,self.root)}
        def stop(s):self.stops.append(s);self.pids[s]+=1
        def sleep(n):self.t+=n
        self.ctl=C.Controller(self.root,probe=probe,health=lambda s:True,pid=lambda s:self.pids[s],stop=stop,clock=lambda:self.t,sleep=sleep)
    def test_both_drained_in_order_and_hub_restarts_first(self):
        r=self.ctl.restart("both",10)
        self.assertEqual(r["phase"],"completed")
        self.assertEqual(self.stops,["hub","crm"])
        self.assertEqual(r["new_pids"],{"hub":201,"crm":101})
        self.assertFalse(any(D.holding(s,self.root) for s in D.SERVICES))
    def test_hub_only_never_restarts_crm(self):
        self.ctl.restart("hub",10)
        self.assertEqual(self.stops,["hub"])
    def test_busy_timeout_no_kill_and_hold_removed(self):
        with D.admission("crm",root=self.root) as ok:
            self.assertTrue(ok)
            with self.assertRaisesRegex(C.ReleaseError,"timeout"):self.ctl.restart("crm",2)
        self.assertEqual(self.stops,[])
        self.assertFalse(D.holding("crm",self.root))
    def test_failed_new_health_retains_hold_no_second_restart(self):
        self.ctl.health=lambda s:False
        with self.assertRaisesRegex(C.ReleaseError,"timeout"):self.ctl.restart("both",10)
        self.assertEqual(self.stops,["hub"])
        self.assertTrue(D.holding("crm",self.root))
        self.assertTrue(D.holding("hub",self.root))
        self.assertEqual(json.loads((self.root/"state.json").read_text())["phase"],"failed_held")
    def test_legacy_process_refuses_before_hold_or_restart(self):
        self.ctl.probe=Mock(side_effect=C.ReleaseError("not capable"))
        with self.assertRaises(C.ReleaseError):self.ctl.restart("both",10)
        self.assertEqual(self.stops,[])
        self.assertFalse(any(D.holding(s,self.root) for s in D.SERVICES))
    def test_existing_hold_not_deleted(self):
        D.paths("hub",self.root)[0].write_text("prior")
        with self.assertRaises(C.ReleaseError):self.ctl.restart("both",10)
        self.assertEqual(D.paths("hub",self.root)[0].read_text(),"prior")
    def test_operator_recovery_requires_health(self):
        D.paths("hub",self.root)[0].write_text("prior")
        self.ctl.health=lambda s:False
        with self.assertRaises(C.ReleaseError):self.ctl.recover()
        self.assertTrue(D.holding("hub",self.root))
        self.ctl.health=lambda s:True
        self.assertEqual(self.ctl.recover()["phase"],"operator_recovered")
        self.assertFalse(D.holding("hub",self.root))

    def test_restart_waits_until_admitted_unit_releases(self):
        # Independent descriptor stands in for a still-running SMTP/AI unit.
        lock=D.open_lock(D.paths("crm",self.root)[1])
        fcntl.flock(lock,fcntl.LOCK_SH)
        released=[]
        def release_on_poll(n):
            self.t+=n
            self.assertEqual(self.stops,[])
            self.assertTrue(D.holding("crm",self.root))
            if not released:
                os.close(lock)
                released.append(True)
        self.ctl.sleep=release_on_poll
        result=self.ctl.restart("crm",5)
        self.assertTrue(released)
        self.assertEqual(result["phase"],"completed")
        self.assertEqual(self.stops,["crm"])

    def test_crm_only_promotes_to_both_for_stale_shared_policy(self):
        self.ctl.hub_policy=lambda: ({"ok":True,"runtime_policy_current":True} if self.stops
            else {"ok":False,"runtime_policy_current":False,"scheduler_paused_for_policy_reload":True})
        r=self.ctl.restart("crm",10)
        self.assertEqual(self.stops,["hub","crm"])
        self.assertEqual(r["requested_target"],"crm")
        self.assertEqual(r["target"],"both")
        self.assertEqual(r["dependency_reload_reason"],"hub_runtime_policy_stale")
    def test_healthy_hub_preserves_crm_only_release(self):
        self.ctl.hub_policy=lambda:{"ok":True,"runtime_policy_current":True}
        self.ctl.restart("crm",10)
        self.assertEqual(self.stops,["crm"])
    def test_non_policy_hub_failure_refuses_before_holds(self):
        self.ctl.hub_policy=lambda:{"ok":False,"runtime_policy_current":True}
        with self.assertRaisesRegex(C.ReleaseError,"hub unhealthy"):self.ctl.restart("crm",10)
        self.assertEqual(self.stops,[])
        self.assertFalse(any(D.holding(s,self.root) for s in D.SERVICES))
    def test_policy_changes_during_crm_only_release_retains_hold(self):
        self.ctl.hub_policy=lambda:{"ok":not self.stops,"runtime_policy_current":not self.stops}
        with self.assertRaisesRegex(C.ReleaseError,"changed during release"):self.ctl.restart("crm",10)
        self.assertEqual(self.stops,["crm"])
        self.assertTrue(D.holding("crm",self.root))


class StatusTests(unittest.TestCase):
    def test_live_process_with_stale_policy_is_not_business_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            r=C.service_status("hub",root=Path(tmp),pid=lambda s:200,
                probe=lambda s:{"ok":True,"pid":200,"draining":False},
                business=lambda s:{"healthy":False,"http_status":503,
                    "runtime_policy_current":False,"scheduler_paused_for_policy_reload":True})
            self.assertTrue(r["process_alive"])
            self.assertTrue(r["drain_capability_ok"])
            self.assertEqual(r["business_health"]["http_status"],503)
            self.assertFalse(r["ok"])

    def test_ready_held_and_pid_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            kwargs=dict(root=root,pid=lambda s:200,
                probe=lambda s:{"pid":200,"draining":False},
                business=lambda s:{"healthy":True,"http_status":200})
            self.assertTrue(C.service_status("hub",**kwargs)["ok"])
            D.paths("hub",root)[0].write_text("hold")
            self.assertFalse(C.service_status("hub",**kwargs)["ok"])
            D.paths("hub",root)[0].unlink()
            kwargs["pid"]=lambda s:201
            self.assertFalse(C.service_status("hub",**kwargs)["ok"])

    def test_business_probe_failure_is_not_green(self):
        with tempfile.TemporaryDirectory() as tmp:
            r=C.service_status("hub",root=Path(tmp),pid=lambda s:200,
                probe=lambda s:{"pid":200,"draining":False},
                business=Mock(side_effect=TimeoutError("synthetic")))
            self.assertFalse(r["ok"])
            self.assertEqual(r["business_health"]["error_kind"],"TimeoutError")

    def test_real_http_503_body_and_identity(self):
        import io
        import urllib.error
        from unittest.mock import patch
        body={"ok":False,"service":"lanjing-unified-email-hub","account_isolated":True,
              "runtime_policy_current":False,"scheduler_paused_for_policy_reload":True,
              "smtp_automatically_enabled":False,"private":"never emit"}
        error=urllib.error.HTTPError("http://localhost/health",503,"unavailable",{},io.BytesIO(json.dumps(body).encode()))
        opener=Mock()
        opener.open.side_effect=error
        with patch.object(C.urllib.request,"build_opener",return_value=opener):
            r=C.business_status("hub")
        self.assertEqual(r["http_status"],503)
        self.assertFalse(r["healthy"])
        self.assertTrue(r["scheduler_paused_for_policy_reload"])
        self.assertNotIn("private",r)


class SourcePromotionTests(unittest.TestCase):
    def setUp(self):
        import subprocess
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.project=Path(self.tmp.name)/"repo"
        self.project.mkdir()
        self.git=lambda *a:subprocess.check_output(["git","-C",str(self.project),*a],text=True,stderr=subprocess.PIPE).strip()
        self.git("init","-b","main")
        self.git("config","user.email","fixture@example.invalid")
        self.git("config","user.name","Synthetic")
        self.file=self.project/"synthetic.py"
        self.file.write_text("VERSION=1\n")
        self.git("add","synthetic.py")
        self.git("commit","-m","base")
        self.base=self.git("rev-parse","HEAD")
        self.git("switch","-c","development")
        self.file.write_text("VERSION=2\n")
        self.git("commit","-am","next")
        self.target=self.git("rev-parse","HEAD")
        self.git("switch","main")
        self.source=C.SourcePromotion(self.project,self.base,self.target)

    def test_promotion_after_both_holds_before_any_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);pids={"crm":10,"hub":20};stops=[]
            def stop(s):
                self.assertTrue(all(D.holding(x,root) for x in D.SERVICES))
                self.assertEqual(self.git("rev-parse","HEAD"),self.target)
                self.assertEqual(self.file.read_text(),"VERSION=2\n")
                stops.append(s);pids[s]+=1
            ctl=C.Controller(root,probe=lambda s:{"pid":pids[s],"draining":D.holding(s,root)},
                health=lambda s:True,pid=lambda s:pids[s],stop=stop)
            self.assertEqual(ctl.restart("crm",10,source=self.source)["phase"],"completed")
            self.assertEqual(stops,["hub","crm"])
            self.assertFalse(any(D.holding(x,root) for x in D.SERVICES))

    def test_dirty_source_and_wrong_base_are_refused(self):
        self.file.write_text("DIRTY\n")
        with self.assertRaisesRegex(C.ReleaseError,"not clean"):
            self.source.preflight()
        self.git("restore","synthetic.py")
        with self.assertRaisesRegex(C.ReleaseError,"SHA mismatch"):
            C.SourcePromotion(self.project,self.target,self.base).preflight()
        self.assertEqual(self.git("rev-parse","HEAD"),self.base)

    def test_source_failure_after_mutation_keeps_both_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);pids={"crm":10,"hub":20};stops=[]
            real=self.source.apply
            def broken():
                real()
                raise RuntimeError("synthetic failure")
            self.source.apply=broken
            ctl=C.Controller(root,probe=lambda s:{"pid":pids[s],"draining":D.holding(s,root)},
                health=lambda s:True,pid=lambda s:pids[s],stop=stops.append)
            with self.assertRaisesRegex(RuntimeError,"synthetic"):
                ctl.restart("both",10,source=self.source)
            self.assertEqual(stops,[])
            self.assertTrue(all(D.holding(x,root) for x in D.SERVICES))
            self.assertEqual(ctl.state["phase"],"failed_held")
