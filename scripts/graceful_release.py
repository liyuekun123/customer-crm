#!/usr/bin/env python3
"""Operator-owned release coordinator; runs outside both target services.

No queue edits, database writes, auto-retry, provider calls or send authority.
First installation deliberately requires a separately controlled reload.
"""
from __future__ import annotations
import argparse
import contextlib
import datetime
import fcntl
import json
import os
import re
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
import uuid

PROJECT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(PROJECT/"server"))
import release_drain as DRAIN

LABELS={"crm":"com.luoke.customercrm","hub":"com.lanjing.crm.unified.emailhub"}
PORTS={"crm":4180,"hub":4193}
HEALTH={"crm":"/api/health","hub":"/health"}

class ReleaseError(RuntimeError):pass

def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()

def read_http(service,path):
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:"+str(PORTS[service])+path,timeout=5) as r:
        return json.loads(r.read(200000))

def capability(service):
    data=read_http(service,"/__release_drain_health")
    if data.get("version")!=DRAIN.VERSION or data.get("service")!=service or not data.get("pid"):
        raise ReleaseError(service+": incompatible drain capability")
    return data

def healthy(service):
    data=read_http(service,HEALTH[service])
    return data.get("ok") is True

def hub_policy_health():
    """503 is a useful authenticated-local health diagnosis, not success."""
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open("http://127.0.0.1:4193/health",timeout=5) as r:
            data=json.loads(r.read(200000))
    except urllib.error.HTTPError as e:
        if e.code!=503:raise
        with e:data=json.loads(e.read(200000))
    if data.get("service")!="lanjing-unified-email-hub" or data.get("account_isolated") is not True:
        raise ReleaseError("hub identity could not be verified")
    return data

def business_status(service):
    """Real local business health, including a structured HTTP 503."""
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url="http://127.0.0.1:"+str(PORTS[service])+HEALTH[service]
    try:
        response=opener.open(url,timeout=5)
    except urllib.error.HTTPError as exc:
        response=exc
    with response as r:
        status=r.code
        data=json.loads(r.read(200000))
    if not isinstance(data,dict):
        raise ReleaseError(service+": invalid business health body")
    flags=("runtime_policy_current","scheduler_paused_for_policy_reload",
           "smtp_automatically_enabled","unified_scheduler_running",
           "signed_control_ready")
    identified=(service!="hub" or (data.get("service")=="lanjing-unified-email-hub"
                and data.get("account_isolated") is True))
    ready=bool(status==200 and data.get("ok") is True and identified
               and (service!="hub" or data.get("runtime_policy_current") is True))
    return {"http_status":status,"healthy":ready,
            **{k:data[k] for k in flags if isinstance(data.get(k),bool)}}

def service_status(service,*,root=DRAIN.ROOT,probe=None,business=None,pid=None):
    """Never use drain acknowledgement as a substitute for business readiness."""
    probe=probe or capability
    business=business or business_status
    pid=pid or launch_pid
    out={"ok":False,"capable":False,"drain_capability_ok":False,
         "process_alive":False,"hold":DRAIN.holding(service,root),
         "bg_hold":DRAIN.bg_holding(service,root),
         "business_health":{"healthy":False,"http_status":None}}
    try:
        current=pid(service)
        out.update(process_alive=bool(current),launchd_pid=current)
    except Exception as exc:
        out["process_check_error"]=type(exc).__name__
    try:
        live=probe(service)
        out.update({k:live[k] for k in ("pid","version","service","draining","bg_draining","bg_drain_supported","active_background_units") if k in live})
        matched=bool(out.get("launchd_pid") and live.get("pid")==out["launchd_pid"])
        out.update(capable=True,drain_capability_ok=matched)
    except Exception as exc:
        out["capability_error"]=type(exc).__name__
    try:
        out["business_health"]=business(service)
    except Exception as exc:
        out["business_health"]["error_kind"]=type(exc).__name__
    out["ok"]=bool(out["drain_capability_ok"] and out["business_health"].get("healthy") is True
                   and not out["hold"] and not out["bg_hold"] and not out.get("draining"))
    return out

def launch_pid(service):
    out=subprocess.run(["launchctl","list"],capture_output=True,text=True,check=True,timeout=10).stdout
    for line in out.splitlines():
        parts=line.split()
        if len(parts)==3 and parts[2]==LABELS[service] and parts[0].isdigit():
            return int(parts[0])
    return None

def terminate(service):
    # SIGTERM, not kickstart -k or SIGKILL; launchd KeepAlive reloads the
    # service after uvicorn's normal lifespan teardown and child cleanup.
    subprocess.run(["launchctl","kill","SIGTERM",f"gui/{os.getuid()}/{LABELS[service]}"],
                   check=True,timeout=10)

class SourcePromotion:
    """Install an already tested code-only revision ONLY inside dual holds.

    Operator must separately review migration/startup effects and tests.
    No fetch, force checkout, reset, rollback, or unreviewed merge.
    """
    def __init__(self, project, base, target):
        if not all(re.fullmatch(r"[0-9a-f]{40}",x or "") for x in (base,target)):
            raise ReleaseError("full exact commit SHAs required")
        self.project=Path(project).resolve()
        self.base=base
        self.target=target

    def git(self,*args):
        return subprocess.check_output(["git","-C",str(self.project),*args],
                text=True,stderr=subprocess.PIPE,timeout=60).strip()

    def check_tree(self, expected):
        if self.git("symbolic-ref","--short","HEAD")!="main":
            raise ReleaseError("production checkout must be on main")
        if self.git("rev-parse","HEAD")!=expected:
            raise ReleaseError("production source SHA mismatch")
        if self.git("status","--porcelain","--untracked-files=normal"):
            raise ReleaseError("production worktree not clean")

    def preflight(self):
        self.check_tree(self.base)
        if self.git("rev-parse",self.target+"^{commit}")!=self.target:
            raise ReleaseError("target not an exact local commit")
        if self.base==self.target:
            raise ReleaseError("source promotion requires a new revision")
        self.git("merge-base","--is-ancestor",self.base,self.target)

    def apply(self):
        self.preflight()
        self.git("-c","core.hooksPath=/dev/null","merge","--ff-only","--no-edit",self.target)
        self.verify()

    def verify(self):
        self.check_tree(self.target)


class Controller:
    def __init__(self,root=DRAIN.ROOT,*,probe=capability,health=healthy,pid=launch_pid,
                 stop=terminate,clock=time.monotonic,sleep=time.sleep,hub_policy=None):
        self.root=Path(root)
        self.probe=probe; self.health=health; self.pid=pid; self.stop=stop
        self.clock=clock; self.sleep=sleep; self.hub_policy=hub_policy
        self.state={}
        self.owned=[]
        self.owned_bg=[]
        self.fds=[]
        self.changed=False

    @contextlib.contextmanager
    def _signal_guard(self):
        """Convert SIGTERM/SIGHUP into SystemExit so except BaseException always releases pre-restart holds."""
        if threading.current_thread() is not threading.main_thread():
            yield
            return
        prev={}
        def _handle(signum, _frame):
            raise SystemExit(f"release interrupted by signal {signum}")
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                prev[sig]=signal.getsignal(sig)
                signal.signal(sig,_handle)
            except (OSError, ValueError):
                pass
        try:
            yield
        finally:
            for sig,old in prev.items():
                try:signal.signal(sig,old)
                except (OSError, ValueError):pass

    def record(self,phase,**fields):
        self.state.update(phase=phase,updated_at=now(),**fields)
        tmp=self.root/"state.tmp"
        tmp.write_text(json.dumps(self.state,ensure_ascii=False,indent=2))
        os.chmod(tmp,0o600)
        tmp.replace(self.root/"state.json")
        with (self.root/"history.jsonl").open("a") as f:
            f.write(json.dumps(self.state,ensure_ascii=False)+"\n")
        print(json.dumps(self.state,ensure_ascii=False),flush=True)

    @contextlib.contextmanager
    def serialized(self):
        fd=DRAIN.open_lock(self.root/"controller.lock")
        try:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:raise ReleaseError("another release is running")
            yield
        finally:os.close(fd)

    def hold_background(self,service,deadline):
        """Stage 1: drain long-running background workers while HTTP UI remains 100% online."""
        marker,lock=DRAIN.bg_paths(service,self.root)
        fd=os.open(marker,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
        self.owned_bg.append(service)
        try:os.write(fd,self.state["request_id"].encode())
        finally:os.close(fd)
        self.record("draining_background",service=service)
        fd=DRAIN.open_lock(lock)
        self.fds.append(fd)
        last_diag=self.clock()
        while True:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);break
            except BlockingIOError:
                now_c=self.clock()
                if now_c>=deadline:
                    units=[]
                    try:units=self.probe(service).get("active_background_units") or []
                    except Exception:pass
                    detail=f" ({units[:3]})" if units else ""
                    raise ReleaseError(f"{service}: background drain timeout{detail}")
                if (now_c-last_diag)>=15:
                    last_diag=now_c
                    try:
                        units=self.probe(service).get("active_background_units") or []
                        if units:
                            print(json.dumps({"phase":"waiting_background_drain","service":service,"active_background_units":units},ensure_ascii=False),flush=True)
                    except Exception:pass
                self.sleep(1)
        self.record("drained_background",service=service)

    def hold(self,service,deadline):
        marker,lock=DRAIN.paths(service,self.root)
        fd=os.open(marker,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600)
        self.owned.append(service)
        try:os.write(fd,self.state["request_id"].encode())
        finally:os.close(fd)
        self.record("draining",service=service)
        fd=DRAIN.open_lock(lock)
        self.fds.append(fd)
        while True:
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);break
            except BlockingIOError:
                if self.clock()>=deadline:raise ReleaseError(service+": drain timeout")
                self.sleep(1)
        # Verify old service acknowledged the hold, and is the same process.
        live=self.probe(service)
        if not live.get("draining") or live["pid"]!=self.pid(service):
            raise ReleaseError(service+": drain acknowledgement/PID mismatch")
        self.record("drained",service=service)

    def release_holds(self):
        for service in reversed(self.owned):
            marker,_=DRAIN.paths(service,self.root)
            if marker.read_text()!=self.state["request_id"]:
                raise ReleaseError("maintenance hold ownership changed")
            marker.unlink()
        self.owned.clear()
        for service in reversed(self.owned_bg):
            marker,_=DRAIN.bg_paths(service,self.root)
            if marker.exists():
                if marker.read_text()!=self.state["request_id"]:
                    raise ReleaseError("background maintenance hold ownership changed")
                marker.unlink()
        self.owned_bg.clear()

    def restart(self,target,timeout=900,source=None):
        # Hub-only also drains CRM callers first; CRM-only keeps 4193 running.
        with self.serialized(), self._signal_guard():
            # Auto-clear any orphaned pre-restart drain hold left by a SIGKILL'd prior controller.
            DRAIN.clear_orphaned_draining_holds(self.root,controller_locked=True)
            self.state={"request_id":uuid.uuid4().hex,"target":target,"requested_target":target,"old_pids":{},"new_pids":{}}
            try:
                if any(DRAIN.holding(s,self.root) or DRAIN.bg_holding(s,self.root) for s in DRAIN.SERVICES):
                    raise ReleaseError("existing maintenance hold; inspect/recover first")
                if source is not None:
                    source.preflight()
                    target="both"
                    self.state.update(target=target,source_base=source.base,
                                      source_target=source.target,
                                      dependency_reload_reason="reviewed_source_promotion")
                if self.hub_policy and target!="both":
                    policy=self.hub_policy()
                    if (policy.get("runtime_policy_current") is False
                            and policy.get("scheduler_paused_for_policy_reload") is True):
                        target="both"
                        self.state.update(target=target,dependency_reload_reason="hub_runtime_policy_stale")
                    elif policy.get("ok") is not True:
                        raise ReleaseError("hub unhealthy; explicit dual-service recovery required")
                restart_order=("hub","crm") if target=="both" else (target,)
                drain_order=("crm","hub") if "hub" in restart_order else ("crm",)
                bg_supported={}
                for service in drain_order:
                    live=self.probe(service)
                    if live["pid"]!=self.pid(service):
                        raise ReleaseError(service+": launchd PID differs")
                    self.state["old_pids"][service]=live["pid"]
                    bg_supported[service]=bool(live.get("bg_drain_supported"))
                self.record("preflight_passed")
                deadline=self.clock()+timeout
                # Stage 1: drain long-running background workers first with ZERO HTTP 503 downtime.
                for service in drain_order:
                    if bg_supported.get(service):
                        self.hold_background(service,deadline)
                # Stage 2: brief HTTP barrier only after background workers are idle.
                for service in drain_order:self.hold(service,deadline)
                if source is not None:
                    # Both old processes are drained and fenced. The first
                    # source mutation is a point of no automatic resume.
                    source.preflight()
                    self.changed=True
                    self.record("applying_source")
                    source.apply()
                    self.record("source_applied")
                for service in restart_order:
                    if source is not None:source.verify()
                    self.record("restarting",service=service)
                    self.changed=True
                    self.stop(service)
                    boot_deadline=self.clock()+120
                    while True:
                        try:
                            live=self.probe(service)
                            pid=self.pid(service)
                            if (pid and pid!=self.state["old_pids"][service] and
                                live["pid"]==pid and live.get("draining") and self.health(service)):
                                break
                        except Exception:pass
                        if self.clock()>=boot_deadline:
                            raise ReleaseError(service+": new process health/PID timeout")
                        self.sleep(2)
                    self.state["new_pids"][service]=pid
                    self.record("healthy",service=service)
                # Recheck all drained processes, including non-restarted CRM
                # on a hub-only release, before admitting traffic again.
                for service in drain_order:
                    live=self.probe(service)
                    if not live.get("draining") or live["pid"]!=self.pid(service) or not self.health(service):
                        raise ReleaseError(service+": final health failed")
                # CRM-only must not report success while a shared safety
                # dependency has made the independent 4193 process stale.
                if self.hub_policy:
                    policy=self.hub_policy()
                    if policy.get("ok") is not True or policy.get("runtime_policy_current") is not True:
                        raise ReleaseError("hub policy/health changed during release; hold retained")
                if source is not None:source.verify()
                self.release_holds()
                self.record("completed",service=None)
                return self.state
            except BaseException as e:
                # Before any restart, no process was disturbed: safely resume.
                # After a restart attempt, keep maintenance closed on error.
                if not self.changed and (self.owned or self.owned_bg):self.release_holds()
                self.record("failed_held" if self.changed else "aborted",error=str(e)[:300])
                raise
            finally:
                for fd in self.fds:os.close(fd)
                self.fds.clear()

    def recover(self):
        """Explicit operator recovery; never clears a live controller's hold."""
        with self.serialized():
            held=[s for s in DRAIN.SERVICES if DRAIN.holding(s,self.root)]
            held_bg=[s for s in DRAIN.SERVICES if DRAIN.bg_paths(s,self.root)[0].exists() or DRAIN.bg_paths(s,self.root)[0].is_symlink()]
            if not held and not held_bg:return {"phase":"nothing_to_recover"}
            # A crashed coordinator may have been in the middle of a unit.
            # Only resume if both processes are healthy and all held units drained.
            for s in DRAIN.SERVICES:
                live=self.probe(s)
                if live["pid"]!=self.pid(s) or not self.health(s):
                    raise ReleaseError(s+": unhealthy; hold retained")
            with contextlib.ExitStack() as stack:
                for s in held:
                    _,lock=DRAIN.paths(s,self.root)
                    fd=DRAIN.open_lock(lock)
                    stack.callback(os.close,fd)
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                for s in held_bg:
                    _,lock=DRAIN.bg_paths(s,self.root)
                    fd=DRAIN.open_lock(lock)
                    stack.callback(os.close,fd)
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                for s in held:
                    try:DRAIN.paths(s,self.root)[0].unlink()
                    except FileNotFoundError:pass
                for s in held_bg:
                    try:DRAIN.bg_paths(s,self.root)[0].unlink()
                    except FileNotFoundError:pass
            self.state={"request_id":uuid.uuid4().hex,"target":"recovery"}
            self.record("operator_recovered")
            return self.state

def main():
    p=argparse.ArgumentParser()
    p.add_argument("action",choices=["status","restart","recover","deploy"])
    p.add_argument("--target",choices=["crm","hub","both"],default="both")
    p.add_argument("--timeout",type=int,default=900)
    p.add_argument("--expected-base")
    p.add_argument("--commit")
    p.add_argument("--reviewed-code-only",action="store_true",
                   help="confirm tested revision and reviewed no production migration")
    a=p.parse_args()
    if not 1<=a.timeout<=7200:p.error("timeout must be 1..7200 seconds")
    if a.action=="deploy" and not (a.expected_base and a.commit and a.reviewed_code_only):
        p.error("deploy requires --expected-base, --commit, --reviewed-code-only")
    if a.action!="deploy" and (a.expected_base or a.commit or a.reviewed_code_only):
        p.error("source arguments are deploy-only")
    c=Controller(hub_policy=hub_policy_health)
    if a.action=="status":
        out={}
        for s in DRAIN.SERVICES:
            out[s]=service_status(s,root=c.root)
        if (c.root/"state.json").exists():out["last_release"]=json.loads((c.root/"state.json").read_text())
        print(json.dumps(out,ensure_ascii=False,indent=2));return
    try:
        if a.action=="recover":c.recover()
        elif a.action=="deploy":
            c.restart("both",a.timeout,source=SourcePromotion(PROJECT,a.expected_base,a.commit))
        else:c.restart(a.target,a.timeout)
    except Exception as e:
        print("RELEASE REFUSED/FAILED:",e,file=sys.stderr)
        raise SystemExit(1)

if __name__=="__main__":main()
