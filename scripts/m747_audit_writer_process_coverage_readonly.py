#!/usr/bin/env python3
"""M747 production writer process coverage, read-only, NEVER grants cutover.

OS process listing and fixed loopback health only. PID, command and source
mtime are diagnostics, not authenticated proof of executable code loaded.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.request import build_opener, ProxyHandler

ROOT=Path(__file__).resolve().parents[1]
LEGACY=ROOT.parent/"luoke-email-mcp"
SERVICES={
    "alex_4192":{"port":4192,"entry":"lanjing_read_bridge:app",
                 "mailbox":"alex@lanjingchemical.com"},
    "iris_4193":{"port":4193,"entry":"start_iris_email_mcp.py",
                 "mailbox":None},
}
SOURCE_FILES=("scheduler.py","email_service.py","mailsmtp.py",
              "lanjing_writer_fence_m744.py","lanjing_read_bridge.py")

class CoverageError(ValueError):pass

def _ps():
    proc=subprocess.run(["/bin/ps","-axo","pid=,ppid=,lstart=,command="],
                        capture_output=True,text=True,timeout=5,check=True)
    if len(proc.stdout)>2_000_000:
        raise CoverageError("Process list oversized")
    rows=[]
    for line in proc.stdout.splitlines():
        m=re.match(r"^\s*(\d+)\s+(\d+)\s+(.{24})\s+(.*)$",line)
        if m:
            rows.append({"pid":int(m.group(1)),"ppid":int(m.group(2)),
                         "started":m.group(3).strip(),"command":m.group(4)})
    return rows

def _health(port):
    opener=build_opener(ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health",timeout=3) as r:
            if r.status!=200:raise CoverageError("Non-200 health")
            raw=r.read(8193)
        if len(raw)>8192:raise CoverageError("Oversized health")
        data=json.loads(raw)
        if not isinstance(data,dict) or data.get("ok") is not True:
            raise CoverageError("Invalid health")
        return {"known":True,"company_id":data.get("company_id"),
                "mailbox_id":data.get("mailbox_id"),
                "outbound_enabled":data.get("outbound_enabled"),
                "scheduler_running":data.get("scheduler_running"),
                "writer_fence":data.get("writer_fence")}
    except (OSError,ValueError,TypeError):
        return {"known":False}

def summarize(processes,health,source_stats):
    if not isinstance(processes,list) or not isinstance(health,dict):
        raise CoverageError("Invalid observation")
    result={}
    blockers=[]
    for name,svc in SERVICES.items():
        matching=[r for r in processes if svc["entry"] in r["command"]
                  and ("python" in r["command"] or "uvicorn" in r["command"])]
        observed=health.get(name,{"known":False})
        if len(matching)!=1:
            blockers.append(f"{name}_process_identity_ambiguous")
        if observed.get("known") is not True:
            blockers.append(f"{name}_health_unavailable")
        if svc["mailbox"] and (observed.get("company_id")!="LANJING"
                               or observed.get("mailbox_id")!=svc["mailbox"]):
            blockers.append(f"{name}_mailbox_unverified")
        fence=observed.get("writer_fence")
        if not isinstance(fence,dict) or fence.get("armed") is not True:
            blockers.append(f"{name}_production_fence_not_attested")
        if observed.get("outbound_enabled") is True:
            blockers.append(f"{name}_outbound_still_enabled")
        if observed.get("scheduler_running") is True:
            blockers.append(f"{name}_scheduler_still_running")
        result[name]={"process_count":len(matching),
                      "pids":[r["pid"] for r in matching],
                      "process_start_times":[r["started"] for r in matching],
                      "health":observed,
                      "runtime_source_version_authenticated":False,
                      "os_process_cryptographically_authenticated":False,
                      "exclusive_generation_held":False}
    if not source_stats or any(v is None for v in source_stats.values()):
        blockers.append("legacy_source_inventory_incomplete")
    blockers.extend(["unlisted_writer_processes_cannot_be_excluded_by_ps",
                     "production_shared_flock_and_stop_ack_unavailable",
                     "cross_queue_atomicity_not_proven",
                     "human_cutover_authorization_not_issued"])
    return {"ok":True,"phase":"m747_readonly_writer_process_coverage",
            "services":result,
            "legacy_source_file_mtimes_utc":source_stats,
            "all_writer_processes_covered":False,
            "loaded_code_hash_proven":False,
            "os_process_identity_proven":False,
            "production_switch_ready":False,
            "can_stop_4192":False,"can_send":False,
            "smtp_messages_sent":0,"crm_writes":0,"queue_writes":0,
            "blockers":sorted(set(blockers))}

def audit():
    files={f:(p.stat().st_mtime if p.is_file() and not p.is_symlink() else None)
           for f in SOURCE_FILES for p in (LEGACY/f,)}
    return summarize(_ps(),{name:_health(svc["port"])
                            for name,svc in SERVICES.items()},files)

if __name__=="__main__":
    try:
        if len(sys.argv)!=1:raise CoverageError("No arguments permitted")
        print(json.dumps(audit(),ensure_ascii=False,sort_keys=True))
    except Exception as e:
        print(json.dumps({"ok":False,"error_type":type(e).__name__}))
        raise SystemExit(2)
