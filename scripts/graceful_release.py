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
from pathlib import Path
import subprocess
import sys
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

class Controller:
    def __init__(self,root=DRAIN.ROOT,*,probe=capability,health=healthy,pid=launch_pid,
                 stop=terminate,clock=time.monotonic,sleep=time.sleep,hub_policy=None):
        self.root=Path(root)
        self.probe=probe; self.health=health; self.pid=pid; self.stop=stop
        self.clock=clock; self.sleep=sleep; self.hub_policy=hub_policy
        self.state={}
        self.owned=[]
        self.fds=[]
        self.changed=False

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

    def restart(self,target,timeout=900):
        # Hub-only also drains CRM callers first; CRM-only keeps 4193 running.
        with self.serialized():
            self.state={"request_id":uuid.uuid4().hex,"target":target,"requested_target":target,"old_pids":{},"new_pids":{}}
            try:
                if any(DRAIN.holding(s,self.root) for s in DRAIN.SERVICES):
                    raise ReleaseError("existing maintenance hold; inspect/recover first")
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
                for service in drain_order:
                    live=self.probe(service)
                    if live["pid"]!=self.pid(service):
                        raise ReleaseError(service+": launchd PID differs")
                    self.state["old_pids"][service]=live["pid"]
                self.record("preflight_passed")
                deadline=self.clock()+timeout
                for service in drain_order:self.hold(service,deadline)
                for service in restart_order:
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
                self.release_holds()
                self.record("completed",service=None)
                return self.state
            except BaseException as e:
                # Before any restart, no process was disturbed: safely resume.
                # After a restart attempt, keep maintenance closed on error.
                if not self.changed and self.owned:self.release_holds()
                self.record("failed_held" if self.changed else "aborted",error=str(e)[:300])
                raise
            finally:
                for fd in self.fds:os.close(fd)
                self.fds.clear()

    def recover(self):
        """Explicit operator recovery; never clears a live controller's hold."""
        with self.serialized():
            held=[s for s in DRAIN.SERVICES if DRAIN.holding(s,self.root)]
            if not held:return {"phase":"nothing_to_recover"}
            # A crashed coordinator may have been in the middle of a unit.
            # Only resume if both processes are healthy and all held units drained.
            for s in DRAIN.SERVICES:
                live=self.probe(s)
                if live["pid"]!=self.pid(s) or not self.health(s):
                    raise ReleaseError(s+": unhealthy; hold retained")
            with contextlib.ExitStack() as stack:
                for s in held:
                    marker,lock=DRAIN.paths(s,self.root)
                    fd=DRAIN.open_lock(lock)
                    stack.callback(os.close,fd)
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                for s in held:DRAIN.paths(s,self.root)[0].unlink()
            self.state={"request_id":uuid.uuid4().hex,"target":"recovery"}
            self.record("operator_recovered")
            return self.state

def main():
    p=argparse.ArgumentParser()
    p.add_argument("action",choices=["status","restart","recover"])
    p.add_argument("--target",choices=["crm","hub","both"],default="both")
    p.add_argument("--timeout",type=int,default=900)
    a=p.parse_args()
    if not 1<=a.timeout<=7200:p.error("timeout must be 1..7200 seconds")
    c=Controller(hub_policy=hub_policy_health)
    if a.action=="status":
        out={}
        for s in DRAIN.SERVICES:
            try:out[s]=capability(s)
            except Exception as e:out[s]={"capable":False,"error":str(e)[:160]}
            out[s]["hold"]=DRAIN.holding(s)
        if (c.root/"state.json").exists():out["last_release"]=json.loads((c.root/"state.json").read_text())
        print(json.dumps(out,ensure_ascii=False,indent=2));return
    try:
        if a.action=="recover":c.recover()
        else:c.restart(a.target,a.timeout)
    except Exception as e:
        print("RELEASE REFUSED/FAILED:",e,file=sys.stderr)
        raise SystemExit(1)

if __name__=="__main__":main()
