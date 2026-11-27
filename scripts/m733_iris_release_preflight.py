#!/usr/bin/env python3
"""M733: side-effect-free Iris 4193 release readiness evidence.

Does NOT create the maintenance hold, drain leases, manipulate launchctl,
read mailbox credentials, send messages, or authorize any release. This
only diagnoses conditions for the existing M722 controlled restart script.
The exact runtime authorization is evaluated separately by the host.
"""
from __future__ import annotations

import ast
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
M715_MARKER="m715-alex-4192-signed-v1"
SOURCES=(
    "server/iris_email_bridge.py",
    "server/multi_sales_mail_hub_commission_preflight_m730.py",
    "server/multi_sales_mail_hub_cutover_fence_m731.py",
    "server/multi_sales_mailbox_enable_history_m732.py",
    "server/multi_sales_mail_hub_worker_m725.py",
    "server/multi_sales_mail_hub_supervisor_m726.py",
)


def _readonly(db:Path):
    if db.is_symlink() or not db.is_file():
        raise ValueError("Expected SQLite file is not a regular file")
    conn=sqlite3.connect(db.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)
    conn.execute("PRAGMA query_only=ON")
    return conn


def assess(root:Path=ROOT,*,flags:dict[str,str]|None=None)->dict:
    """One instantaneous snapshot; not a lock, a drain or a release grant."""
    root=Path(root).resolve()
    flags=os.environ if flags is None else flags
    blockers=[]
    source_status={}
    for name in SOURCES:
        source=root/name
        if source.is_symlink() or not source.is_file():
            source_status[name]="missing_or_symlink"
            blockers.append("release_source_missing_or_symlink")
            continue
        try:
            ast.parse(source.read_text(encoding="utf-8"),filename=name)
        except (SyntaxError,UnicodeError,OSError):
            source_status[name]="python_syntax_error"
            blockers.append("release_source_syntax_error")
        else:
            source_status[name]="parse_ok"

    db=root/"server/data/lanjing_crm.db"
    queue=root/"runtime/iris_email_outbox.db"
    queue_count=None
    active_leases=None
    ongoing=None
    database_integrity=None
    queue_integrity=None
    try:
        with closing(_readonly(db)) as c:
            database_integrity=c.execute("PRAGMA quick_check").fetchone()[0]
            active_leases=int(c.execute(
                """SELECT count(*) FROM email_account_sync_leases
                   WHERE lease_token IS NOT NULL
                   AND lease_expires_at>strftime('%s','now')"""
            ).fetchone()[0])
            ongoing=int(c.execute(
                """SELECT count(*) FROM worker_orchestrator_runs
                   WHERE status IN ('running','processing','queued')"""
            ).fetchone()[0])
        with closing(_readonly(queue)) as c:
            queue_integrity=c.execute("PRAGMA quick_check").fetchone()[0]
            queue_count=int(c.execute(
                "SELECT count(*) FROM outbox").fetchone()[0])
        if database_integrity!="ok" or queue_integrity!="ok":
            blockers.append("sqlite_integrity_not_ok")
    except (sqlite3.Error,OSError,ValueError,TypeError):
        blockers.append("release_sqlite_evidence_unavailable")

    hold=root/"runtime/crm_inbound_release_hold_m716"
    if hold.exists() or hold.is_symlink():
        blockers.append("existing_maintenance_hold")
    marker=root/"runtime/alex_inbound_cutover_m715.active"
    try:
        if (marker.is_symlink() or not marker.is_file()
                or marker.read_text(encoding="ascii").strip()!=M715_MARKER):
            blockers.append("signed_m715_cutover_marker_missing_or_invalid")
    except (OSError,UnicodeError):
        blockers.append("signed_m715_cutover_marker_missing_or_invalid")
    if active_leases is not None and active_leases>0:
        blockers.append("live_signed_inbound_leases")
    if ongoing is not None and ongoing>0:
        blockers.append("active_or_queued_orchestrations")
    if queue_count is not None and queue_count>0:
        blockers.append("iris_physical_queue_not_empty")
    if flags.get("LANJING_M722_SHADOW_IMAP_ENABLED")=="1":
        blockers.append("shadow_imap_enable_flag_in_current_process")
    if flags.get("LANJING_M726_AUDIT_SUPERVISOR_ENABLED")=="1":
        blockers.append("supervisor_enable_flag_in_current_process")

    # Check the source of the approved release procedure, not permissions
    # or actual launchd process state. Those need an authorized operator.
    script=root/"scripts/restart_iris_bridge_m722_disabled_only.sh"
    if script.is_symlink() or not script.is_file():
        blockers.append("approved_release_script_missing")
    else:
        script_body=script.read_text(encoding="utf-8")
        if not all(token in script_body for token in (
            "M722_DRAIN_", "launchctl kickstart -k",
            "crm_inbound_release_hold_m716",
            "LANJING_M726_AUDIT_SUPERVISOR_ENABLED",
        )):
            blockers.append("approved_release_script_safety_gate_missing")

    stable_observation_only=(len(blockers)==0)
    return {
        "ok":True,
        "mode":"diagnostic_readonly_no_runtime_control",
        "source_parse_status":source_status,
        "crm_quick_check":database_integrity,
        "iris_queue_quick_check":queue_integrity,
        "active_signed_inbound_leases":active_leases,
        "ongoing_or_queued_orchestrations":ongoing,
        "iris_physical_queue_jobs":queue_count,
        "blocking_conditions":sorted(set(blockers)),
        "single_snapshot_preflight_clear":stable_observation_only,
        "three_consecutive_drain_checks_completed":False,
        "launchd_status_verified":False,
        "effective_launchd_flags_verified":False,
        "host_release_permission_verified":False,
        "live_4193_code_reload_verified":False,
        "production_db_mutations":0,
        "mailbox_credentials_read":False,
        "smtp_operations":0,
        "imap_operations":0,
        "can_restart_4193":False,
        "can_retire_4192":False,
    }


if __name__=="__main__":
    try:
        print(json.dumps(assess(),ensure_ascii=False,sort_keys=True))
    except Exception as exc:
        print(json.dumps({"ok":False,"error_type":type(exc).__name__}))
        sys.exit(2)
