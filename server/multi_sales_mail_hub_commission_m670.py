"""M6-70 production READ-ONLY 4193 commissioning audit.

Unlike prior fictional worker tests this inspects the actual formal CRM
registry, installed launchd *source* and bound loopback service health.
There is NO Keychain read, IMAP, SMTP, queue creation, process launch,
service restart, network request outside 127.0.0.1 or outbound grant.
"""
from __future__ import annotations

import plistlib
import sqlite3
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME

IRIS_SERVICE="com.lanjing.crm.iris.emailmcp"
IRIS="iris@lanjingchemical.com"
LEGACY_ALEX="alex@lanjingchemical.com"


class CommissionAuditError(ValueError):
    pass


def _file_contract(project_root:Path)->dict:
    """Analyze source, not the mutable state of running process."""
    root=Path(project_root).resolve()
    plist=root/"scripts/com.lanjing.crm.iris.emailmcp.plist"
    startup=root/"scripts/start_iris_email_mcp.py"
    bridge=root/"server/iris_email_bridge.py"
    try:
        with plist.open("rb") as stream:
            data=plistlib.load(stream)
        start=startup.read_text(encoding="utf-8")
        impl=bridge.read_text(encoding="utf-8")
    except (OSError,ValueError,TypeError,plistlib.InvalidFileException):
        raise CommissionAuditError("Installed service source unavailable") from None
    program=data.get("ProgramArguments")
    if (data.get("Label")!=IRIS_SERVICE or
        not isinstance(program,list) or len(program)!=2 or
        Path(program[1]).resolve()!=startup or
        Path(data.get("WorkingDirectory","")).resolve()!=root/"server"):
        raise CommissionAuditError("4193 launchd source identity mismatch")
    guards=(
        '"IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"0"' in start,
        '"LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED":"0"' in start,
        '"IRIS_PRIVATE_ENQUEUE_RELEASE_ENABLED":"1"' in start,
        '"LANJING_MAILHUB_M670_SMTP_RELEASE_ENABLED":"1"' in start,
        "if not _send_release_ready():" in impl,
        'and os.environ.get(SMTP_RELEASE_ENV)=="1"' in impl,
        "and _crm_state())" in impl,
    )
    return {
        "source_service":data["Label"],
        "source_entrypoint":"scripts/start_iris_email_mcp.py",
        "source_release_flags_explicitly_off":bool(guards[0] and guards[1]),
        "source_release_flags_explicitly_on":bool(guards[2] and guards[3]),
        "source_physical_send_gate_defined":bool(all(guards[4:])),
        "source_iris_specific":True,
        "source_multiplexes_independent_workers":False,
    }


def audit_account(database:Path,runtime_root:Path,project_root:Path,
                  actor:str,account_id:str,*,health_reader)->dict:
    """Read actual account and loopback health, fail closed on ambiguity."""
    if not callable(health_reader):
        raise CommissionAuditError("Bound health reader required")
    try:
        account=HUB.inspect_readonly(database,actor,account_id)
        state=RUNTIME.inspect_runtime(database,actor,account_id,runtime_root)
        source=_file_contract(project_root)
        health=health_reader(4193)
        if not isinstance(health,dict):
            raise CommissionAuditError("4193 health response not trusted")
    except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError,
            OSError,sqlite3.Error,ValueError):
        raise CommissionAuditError("CRM mailbox audit unavailable") from None

    problems=[]
    sender=account["mailbox_id"]
    if sender==LEGACY_ALEX:
        problems.append("alex_4192_migration_not_authorized")
    if sender!=IRIS:
        problems.append("running_4193_is_iris_only")
    if not account["current_transport_is_4193"]:
        problems.append("account_not_routed_to_4193")
    if state["runtime_state"]!="provisioned_inactive":
        problems.append("per_account_runtime_not_provisioned")
    if state["worker_process_running"]:
        problems.append("unexpected_new_worker_state")
    if not (source["source_release_flags_explicitly_off"] or
            source["source_release_flags_explicitly_on"]):
        problems.append("startup_release_flags_inconsistent")
    if not source["source_physical_send_gate_defined"]:
        problems.append("source_final_smtp_gate_missing")
    if health.get("mailbox_id")!=IRIS or health.get("port")!=4193:
        problems.append("live_4193_identity_mismatch")
    if health.get("outbound_enabled") is not False or health.get("read_only") is not True:
        problems.append("live_4193_not_locked")
    if health.get("ok") is not True:
        problems.append("live_4193_not_healthy")

    # These are blockers for any prospective real multi-account worker.
    problems.extend(("real_per_account_keychain_unenrolled",
                     "new_multi_account_smtp_not_deployed",
                     "live_physical_send_boundary_not_certified",
                     "cross_database_revocation_race_not_resolved",
                     "no_user_release_approval"))
    version_attested=(health.get("mail_gate_version")==
                      "m671-iris-dual-release-locked-v1" and
                      health.get("m671_enqueue_release_enabled") is False and
                      health.get("m670_smtp_release_enabled") is False and
                      health.get("outbound_enabled") is False)
    return {
        "account_id":account_id,
        "owner_user_id":actor,
        "mailbox_id":sender,
        "transport_is_4193":bool(account["current_transport_is_4193"]),
        "runtime_state":state["runtime_state"],
        "live_4193_mailbox_id":health.get("mailbox_id"),
        "live_4193_outbound_enabled":health.get("outbound_enabled"),
        "live_4193_read_only":health.get("read_only"),
        "source_contract":source,
        "source_not_yet_restarted_or_attested":not version_attested,
        "m671_runtime_dual_lock_attested":version_attested,
        "release_blockers":sorted(set(problems)),
        "can_release_real_send":False,
        "commissioned":False,
        "real_mail_actions":0,"keychain_reads":0,
        "crm_business_mutations":0,
    }


def exact_owner_account(database:Path,email:str)->tuple[str,str]:
    """Resolve a known mailbox without dumping the staff/customer registry."""
    if email not in (IRIS,LEGACY_ALEX):
        raise CommissionAuditError("Only known Lanjing mailbox audit")
    try:
        with sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as conn:
            conn.execute("PRAGMA query_only=ON")
            rows=conn.execute("""SELECT u.id,c.id FROM crm_users u
               JOIN user_channel_bindings b
                    ON b.user_id=u.id AND b.permission='owner' AND b.active=1
               JOIN channel_accounts c ON c.id=b.account_id
               WHERE u.status='active'
                 AND c.address_normalized=? AND c.company_id='LANJING'
                 AND c.channel='email' LIMIT 3""",(email,)).fetchall()
    except (sqlite3.Error,OSError):
        raise CommissionAuditError("Formal CRM account unavailable") from None
    if len(rows)!=1:
        raise CommissionAuditError("Mailbox does not have one current owner")
    return rows[0]
