"""M748: immutable-looking file fingerprints are diagnostics, not loaded code proof.

Strict read-only source/process snapshots. No production send or cutover API.
"""
from __future__ import annotations
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
import m747_audit_writer_process_coverage_readonly as M747

MAX_BYTES=2_000_000
SOURCE_FILES=M747.SOURCE_FILES

def file_inventory(base):
    base=Path(base).resolve()
    out={}
    for name in SOURCE_FILES:
        path=base/name
        if path.is_symlink() or not path.is_file() or path.stat().st_size>MAX_BYTES:
            out[name]={"known":False}
            continue
        raw=path.read_bytes()
        out[name]={"known":True,"sha256":hashlib.sha256(raw).hexdigest(),
                   "mtime_ns":path.stat().st_mtime_ns,
                   "bytes":len(raw)}
    return out

def assess(coverage,inventory,*,process_start_utc=None):
    if not isinstance(coverage,dict) or not isinstance(inventory,dict):
        raise ValueError("Invalid evidence")
    blockers=list(coverage.get("blockers",[]))
    if set(inventory)!=set(SOURCE_FILES) or any(
        not isinstance(v,dict) or v.get("known") is not True
        or not isinstance(v.get("sha256"),str) or len(v["sha256"])!=64
        for v in inventory.values()
    ):
        blockers.append("source_fingerprint_incomplete")
    for name in ("alex_4192","iris_4193"):
        svc=coverage.get("services",{}).get(name,{})
        starts=svc.get("process_start_times",[])
        if len(starts)!=1:
            blockers.append(f"{name}_start_time_not_unique")
            continue
        try:
            start=datetime.strptime(starts[0],"%a %b %d %H:%M:%S %Y")
            # lstart is local, not UTC. Only compare if caller supplied an
            # independently resolved timezone-aware process start.
            start_utc=(process_start_utc or {}).get(name)
            if not isinstance(start_utc,datetime) or start_utc.tzinfo is None:
                blockers.append(f"{name}_start_timezone_unverified")
                continue
            start_ns=int(start_utc.timestamp()*1e9)
            if any(v.get("known") and v["mtime_ns"]>start_ns
                   for v in inventory.values()):
                blockers.append(f"{name}_source_changed_after_process_start")
        except (ValueError,TypeError,KeyError,OverflowError):
            blockers.append(f"{name}_start_time_unparseable")
    blockers.extend(("runtime_imported_module_hash_unproven",
                     "process_binary_code_signature_unproven",
                     "process_identity_credential_binding_unproven",
                     "all_smtp_entrypoints_runtime_coverage_unproven",
                     "cross_process_fence_exclusivity_unproven"))
    return {"ok":True,"phase":"m748_readonly_source_fingerprint",
            "source_fingerprints":inventory,
            "process_code_loaded_proven":False,
            "all_writer_processes_covered":False,
            "production_switch_ready":False,
            "can_stop_4192":False,"can_send":False,
            "crm_writes":0,"queue_writes":0,"smtp_messages_sent":0,
            "blockers":sorted(set(blockers))}

def audit():
    coverage=M747.audit()
    return assess(coverage,file_inventory(M747.LEGACY))

if __name__=="__main__":
    if len(sys.argv)!=1:
        raise SystemExit("No arguments permitted")
    print(json.dumps(audit(),sort_keys=True))
