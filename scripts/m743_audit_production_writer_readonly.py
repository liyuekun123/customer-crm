#!/usr/bin/env python3
"""M743 safe read-only production blocker audit, never a cutover action.

Fixed LANJING CRM & Alex legacy local 4192 health; no arbitrary URL or path
arguments, mail body/attachment/secret access, SMTP, queues, writes or restarts.
A health HTTP success alone NEVER proves the writer is fenced.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.request import build_opener, ProxyHandler

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
sys.path.insert(0,str(ROOT/"server"))
import m739_audit_dual_owner_shadow_routes_readonly as M739
import m741_audit_legacy_alex_pending_readonly as M741


class LiveCutoverEvidenceError(ValueError):
    pass


def _old_4192_health()->dict:
    # Explicit no-proxy local read-only GET, no external endpoints or creds.
    try:
        opener=build_opener(ProxyHandler({}))
        with opener.open("http://127.0.0.1:4192/health",timeout=4) as resp:
            if resp.status!=200:
                raise LiveCutoverEvidenceError("legacy_health_http_failed")
            raw=resp.read(8193)
            if len(raw)>8192:
                raise LiveCutoverEvidenceError("legacy_health_oversized")
            data=json.loads(raw)
        if (not isinstance(data,dict) or data.get("ok") is not True
            or data.get("company_id")!="LANJING"
            or data.get("mailbox_id")!="alex@lanjingchemical.com"
            or type(data.get("outbound_enabled")) is not bool
            or type(data.get("scheduler_running")) is not bool):
            raise LiveCutoverEvidenceError("legacy_health_identity_unproven")
        return {"known":True,
                "outbound_enabled":data["outbound_enabled"],
                "scheduler_running":data["scheduler_running"]}
    except (OSError,ValueError,TypeError):
        return {"known":False,"outbound_enabled":None,
                "scheduler_running":None}


def summarize(shadow:dict,old:dict,health:dict)->dict:
    if (not isinstance(shadow,dict) or shadow.get("ok") is not True
        or not isinstance(old,dict) or old.get("ok") is not True
        or not isinstance(health,dict)):
        raise LiveCutoverEvidenceError("Read-only audit evidence missing")
    if shadow.get("can_send") is not False or old.get("can_send") is not False:
        raise LiveCutoverEvidenceError("Safe-mode invariant violated")
    history=old["historical_sent_breakdown"]
    counts=old["snapshot"]["classifications"]
    if not isinstance(counts,dict) or not isinstance(history,dict):
        raise LiveCutoverEvidenceError("Legacy evidence malformed")
    outstanding=int(old["physical_pending_snapshot"])
    unknown=int(old["physical_sent_unproven"])
    blockers=[
        "live_4192_writer_not_instrumented_with_shared_fence",
        "real_old_worker_stopped_signed_ack_unavailable",
        "cross_database_atomic_approval_and_submission_not_commissioned",
        "real_dual_owner_smtp_worker_not_commissioned",
        "real_send_and_rollback_authorization_not_issued",
    ]
    if health.get("known") is not True:
        blockers.append("4192_health_unavailable_no_assumption_of_stop")
    elif health.get("outbound_enabled") is True or health.get("scheduler_running") is True:
        blockers.append("4192_is_still_active_sender")
    if outstanding:
        blockers.append("legacy_in_flight_messages_preserve_old_worker")
    if unknown:
        blockers.append("legacy_sent_history_unproven_no_replay")
    if (old.get("observations_stable") is not True or
        shadow.get("legacy_snapshots_stable") is not True):
        blockers.append("legacy_snapshot_changed")
    return {
        "ok":True,"phase":"m743_live_readonly_cutover_blockers",
        "legacy_health":health,
        "legacy_in_flight":outstanding,
        "historical_sent":int(history["physical_sent"]),
        "historical_exact":int(history["exact_strong_match"]),
        "historical_missing_formal_owner":int(history["missing_formal_owner"]),
        "historical_no_formal_crm_job":int(history["no_formal_crm_job"]),
        "historical_sent_unproven":unknown,
        "old_pending_evidence_exception_count":int(old["pending_legacy_exception_count"]),
        "old_snapshot_stable":bool(old["observations_stable"]),
        "writer_ack_signature_proven":False,
        "exclusive_writer_generation_acquired":False,
        "production_duplicate_barrier_implemented":False,
        "production_switch_ready":False,
        "can_stop_4192":False,"can_send":False,
        "smtp_messages_sent":0,"crm_writes":0,"queue_writes":0,
        "blockers":sorted(set(blockers)),
    }


def audit()->dict:
    # Existing M739 / M741 scripts use explicit read-only SQLite connections.
    shadow=M739.audit(ROOT)
    old=M741.audit(ROOT)
    health=_old_4192_health()
    return summarize(shadow,old,health)


if __name__=="__main__":
    try:
        if len(sys.argv)!=1:
            raise LiveCutoverEvidenceError("No production arguments allowed")
        print(json.dumps(audit(),sort_keys=True,ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        raise SystemExit(2)
