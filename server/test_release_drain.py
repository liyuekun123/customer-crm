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


class ZeroDeadlockTwoStageDrainTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def test_two_stage_drain_keeps_http_online_while_background_drains(self):
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient

        async def ok_handler(_req):
            return JSONResponse({"ok":True})
        app=D.BarrierASGI(Starlette(routes=[Route("/api/test",ok_handler),Route("/",ok_handler)]),"crm",self.root)
        client=TestClient(app)

        pids={"crm":100}
        stops=[]
        t=[0]
        http_status_during_bg_drain=[]

        bg_lock=D.open_lock(D.bg_paths("crm",self.root)[1])
        fcntl.flock(bg_lock,fcntl.LOCK_SH)
        bg_released=[]

        def probe(s):
            return {
                "pid":pids[s],
                "draining":D.holding(s,self.root),
                "bg_draining":D.bg_holding(s,self.root),
                "bg_drain_supported":True,
                "active_background_units":[{"service":s,"unit":"worker_orchestrator.run_once","elapsed_s":12.0}] if not bg_released else [],
            }
        def stop(s):
            self.assertTrue(D.holding(s,self.root))
            self.assertTrue(D.bg_holding(s,self.root))
            stops.append(s)
            pids[s]+=1
        def sleep(n):
            t[0]+=n
            if not bg_released:
                # During Stage 1 background drain, HTTP traffic MUST stay 200 OK!
                http_status_during_bg_drain.append(client.get("/api/test").status_code)
                self.assertFalse(D.holding("crm",self.root))
                self.assertTrue(D.bg_holding("crm",self.root))
                os.close(bg_lock)
                bg_released.append(True)

        ctl=C.Controller(self.root,probe=probe,health=lambda s:True,pid=lambda s:pids[s],
                         stop=stop,clock=lambda:t[0],sleep=sleep)
        res=ctl.restart("crm",10)
        self.assertEqual(res["phase"],"completed")
        self.assertEqual(http_status_during_bg_drain,[200])
        self.assertEqual(stops,["crm"])
        self.assertFalse(D.holding("crm",self.root))
        self.assertFalse(D.bg_holding("crm",self.root))

    def test_html_browser_gets_auto_refresh_503_while_api_gets_json(self):
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse
        from starlette.routing import Route
        from starlette.testclient import TestClient

        async def ok_handler(_req):
            return JSONResponse({"ok":True})
        app=D.BarrierASGI(Starlette(routes=[Route("/",ok_handler),Route("/api/approvals",ok_handler)]),"crm",self.root)
        client=TestClient(app)
        D.paths("crm",self.root)[0].write_text("hold")
        html_r=client.get("/",headers={"Accept":"text/html,application/xhtml+xml"})
        self.assertEqual(html_r.status_code,503)
        self.assertIn("text/html",html_r.headers["content-type"])
        self.assertIn('http-equiv="refresh"',html_r.text.replace("'","\""))
        api_r=client.get("/api/approvals",headers={"Accept":"text/html,application/json"})
        self.assertEqual(api_r.status_code,503)
        self.assertEqual(api_r.json()["status"],"release_draining")

    def test_orphaned_pre_restart_draining_hold_auto_recovers_when_controller_dead(self):
        req_id="a1b2c3d4e5f60718293a4b5c6d7e8f90"
        D.paths("crm",self.root)[0].write_text(req_id)
        D.bg_paths("crm",self.root)[0].write_text(req_id)
        (self.root/"state.json").write_text(json.dumps({
            "request_id":req_id,"phase":"draining","service":"crm"
        }))
        # controller.lock is NOT held -> dead controller in pre-restart draining phase -> MUST auto-clear!
        self.assertFalse(D.holding("crm",self.root))
        self.assertFalse(D.bg_holding("crm",self.root))
        st=json.loads((self.root/"state.json").read_text())
        self.assertEqual(st["phase"],"auto_recovered_dead_controller")
        self.assertIn("crm",st["cleared_holds"])

    def test_live_controller_or_post_mutation_hold_is_never_auto_cleared(self):
        req_id="b1b2c3d4e5f60718293a4b5c6d7e8f91"
        D.paths("crm",self.root)[0].write_text(req_id)
        (self.root/"state.json").write_text(json.dumps({
            "request_id":req_id,"phase":"draining","service":"crm"
        }))
        # Hold controller.lock exclusively -> live controller -> MUST NOT clear!
        ctrl_fd=D.open_lock(self.root/"controller.lock")
        try:
            fcntl.flock(ctrl_fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.assertEqual(D.clear_orphaned_draining_holds(self.root),[])
            self.assertTrue(D.holding("crm",self.root))
        finally:
            os.close(ctrl_fd)

        # Post-mutation failed_held -> dead controller -> STILL MUST NOT clear!
        (self.root/"state.json").write_text(json.dumps({
            "request_id":req_id,"phase":"failed_held","service":"crm"
        }))
        self.assertEqual(D.clear_orphaned_draining_holds(self.root),[])
        self.assertTrue(D.holding("crm",self.root))

    def test_sigterm_during_drain_releases_both_holds(self):
        import signal as _sig
        pids={"crm":100}
        bg_lock=D.open_lock(D.bg_paths("crm",self.root)[1])
        fcntl.flock(bg_lock,fcntl.LOCK_SH)
        try:
            def probe(s):
                return {"pid":pids[s],"draining":D.holding(s,self.root),"bg_drain_supported":True}
            def trigger_sigterm(_n):
                os.kill(os.getpid(),_sig.SIGTERM)
            ctl=C.Controller(self.root,probe=probe,health=lambda s:True,pid=lambda s:pids[s],
                             stop=lambda s:None,clock=lambda:0,sleep=trigger_sigterm)
            with self.assertRaises(SystemExit):
                ctl.restart("crm",10)
            self.assertFalse(D.holding("crm",self.root))
            self.assertFalse(D.bg_holding("crm",self.root))
            self.assertEqual(json.loads((self.root/"state.json").read_text())["phase"],"aborted")
        finally:
            os.close(bg_lock)

    def test_background_thread_sees_bg_hold_via_holding(self):
        with D.bg_admission("crm",root=self.root,label="unit_test") as ok:
            self.assertTrue(ok)
            self.assertTrue(any(x["unit"]=="unit_test" for x in D.active_background_units("crm")))
            D.bg_paths("crm",self.root)[0].write_text("hold")
            self.assertTrue(D.bg_holding("crm",self.root))
            self.assertFalse(D.holding("crm",self.root))  # explicit root= stays HTTP-only
        self.assertEqual(D.active_background_units("crm"),[])
