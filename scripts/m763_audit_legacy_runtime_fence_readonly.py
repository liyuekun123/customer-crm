"""M763 production old writer runtime gap assessment; strictly read-only."""
import json,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
import m747_audit_writer_process_coverage_readonly as M747
import m748_audit_writer_fingerprint_readonly as M748
def assess(coverage,inventory):
    if not isinstance(coverage,dict) or not isinstance(inventory,dict):
        raise ValueError("Invalid read-only inputs")
    out={}
    blockers=[]
    for name in ("alex_4192","iris_4193"):
        svc=coverage.get("services",{}).get(name,{})
        health=svc.get("health",{})
        count=svc.get("process_count",0)
        fence=health.get("writer_fence")
        armed=isinstance(fence,dict) and fence.get("armed") is True
        healthy=health.get("known") is True
        out[name]={"process_count":count,"health_known":healthy,
                   "outbound_enabled":health.get("outbound_enabled"),
                   "scheduler_running":health.get("scheduler_running"),
                   "writer_fence_armed_reported":armed,
                   "runtime_loaded_code_proven":False,
                   "shared_exclusive_lock_proven":False}
        if count!=1:blockers.append(name+"_process_identity_unverified")
        if not healthy:blockers.append(name+"_health_unverified")
        if not armed:blockers.append(name+"_fence_not_armed")
        if health.get("outbound_enabled") is True:blockers.append(name+"_legacy_outbound_active")
    source_complete=all(isinstance(v,dict) and v.get("known") is True for v in inventory.values()) and len(inventory)==len(M747.SOURCE_FILES)
    if not source_complete:blockers.append("legacy_source_inventory_incomplete")
    blockers+=["runtime_loaded_code_unattested","cross_process_shared_lock_unattested",
               "legacy_new_worker_exclusion_unproven","cutover_not_authorized"]
    return {"phase":"m763_readonly_runtime_gap","services":out,
            "source_inventory_complete":source_complete,
            "iris_historical_approved_send_user_confirmed":False,
            "iris_empty_queue_expected":True,
            "loaded_code_authenticated":False,"cross_process_lock_proven":False,
            "production_switch_ready":False,"can_send":False,"can_stop_4192":False,
            "crm_writes":0,"queue_writes":0,"smtp_messages_sent":0,
            "blockers":sorted(set(blockers))}
def audit():
    coverage=M747.audit()
    inventory=M748.file_inventory(M747.LEGACY)
    return assess(coverage,inventory)
if __name__=="__main__":
    if len(sys.argv)!=1:raise SystemExit(2)
    print(json.dumps(audit(),sort_keys=True))
