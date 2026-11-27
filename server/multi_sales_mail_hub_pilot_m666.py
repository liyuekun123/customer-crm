"""M6-66 read-only pilot readiness and synthetic rollback drill.

Never enables real 4193 sending or touches 4192. Rollback *simulation*
may write only the private example.test queue/control under system temp.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_mail_hub_keychain_m666 as KEYS


class PilotGateError(ValueError):
    pass


def assess_readonly(database:Path,spec:RUNTIME.RuntimeSpec)->dict:
    """Read ground truth; never trust caller-provided readiness booleans."""
    reasons=[]
    try:
        actual=HUB.inspect_readonly(database,spec.owner_user_id,spec.account_id)
        expected=RUNTIME.spec_for(actual,spec.control_path.parent.parent.parent)
        if expected!=spec:
            raise PilotGateError("Account owner or transport changed")
        if not actual["current_transport_is_4193"]:
            reasons.append("transport_not_4193")
        if actual["migration_required"]:
            reasons.append("legacy_4192_migration_not_approved")
        with sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro",
                             uri=True,timeout=5) as crm:
            crm.row_factory=sqlite3.Row
            crm.execute("PRAGMA query_only=ON")
            records=crm.execute("""SELECT c.enabled,c.verification_status,
              p.status FROM channel_accounts c JOIN mailbox_transport_profiles p
              ON p.mailbox_account_id=c.id WHERE c.id=?""",
              (spec.account_id,)).fetchall()
            if len(records)!=1 or tuple(records[0])!=(1,"verified","ready"):
                reasons.append("mail_channel_not_ready")
            # A canary is never activated while old handoffs are unsettled.
            if crm.execute("""SELECT count(*) FROM personal_email_handoff_intents
                  WHERE mailbox_account_id=? AND state NOT IN
                    ('cancelled')""",(spec.account_id,)).fetchone()[0]:
                reasons.append("crm_handoff_needs_reconciliation")
    except (HUB.MailHubRegistryError,RUNTIME.RuntimeIsolationError,
            sqlite3.Error,OSError,PilotGateError):
        raise PilotGateError("Mailbox CRM readiness cannot be verified") from None
    runtime_state=RUNTIME._read_control(spec)
    if runtime_state!="provisioned_inactive":
        reasons.append("isolated_runtime_not_commissioned")
    try:
        epochs=KEYS.policy_readonly(spec)
        active=[epoch for epoch,state in epochs.items() if state=="active"]
    except KEYS.SigningKeyError:
        active=[]
        reasons.append("signing_key_policy_not_commissioned")
    q=spec.queue_path
    if RUNTIME._unsafe_path(q) or not q.is_file():
        reasons.append("isolated_queue_missing")
    else:
        try:
            with sqlite3.connect(q.resolve().as_uri()+"?mode=ro",
                                 uri=True,timeout=5) as queue:
                queue.execute("PRAGMA query_only=ON")
                if queue.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                    reasons.append("isolated_queue_corrupt")
                elif queue.execute("""SELECT count(*) FROM m664_offline_handoffs
                         WHERE slot<>? OR state IN
                         ('queued','delivery_unknown')""",
                         (spec.slot,)).fetchone()[0]:
                    reasons.append("private_queue_unsettled_or_cross_account")
        except (sqlite3.Error,OSError):
            reasons.append("isolated_queue_unreadable")
    return {"account_id":spec.account_id,"owner_user_id":spec.owner_user_id,
            "slot":spec.slot,"runtime_state":runtime_state,
            "active_key_epoch":active[0] if len(active)==1 else None,
            "readiness_reasons":sorted(set(reasons)),
            "diagnostic_prerequisites_passed":not reasons,
            # M6-66 does not commission the physical SMTP interception or
            # real account Keychain credentials; no shadow state grants mail.
            "physical_smtp_gate_live":False,
            "real_keychain_checked":False,"can_send":False,
            "outbound_enabled":False,"production_release_authorized":False}


PILOT_SCHEMA="""CREATE TABLE IF NOT EXISTS m666_pilot_drill(
 slot TEXT PRIMARY KEY,
 account_id TEXT NOT NULL,
 owner_user_id TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('diagnostic','disabled')),
 generation INTEGER NOT NULL CHECK(generation>=1)
)"""


def _test_gate(spec,test_mode):
    temp=Path(tempfile.gettempdir()).resolve()
    if (not test_mode or os.environ.get("CRM_TEST_MODE")!="1"
        or not spec.sender.endswith("@example.test")
        or temp not in spec.control_path.resolve().parents
        or temp not in spec.queue_path.resolve().parents
        or RUNTIME._read_control(spec)!="provisioned_inactive"
        or RUNTIME._unsafe_path(spec.queue_path)):
        raise PilotGateError("Production pilot controls cannot be modified")


def simulate_diagnostic(database:Path,spec:RUNTIME.RuntimeSpec,*,test_mode=False):
    _test_gate(spec,test_mode)
    report=assess_readonly(database,spec)
    if not report["diagnostic_prerequisites_passed"]:
        raise PilotGateError("Mailbox pilot prerequisites are not met")
    with sqlite3.connect(spec.control_path,timeout=5) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(PILOT_SCHEMA)
        current=conn.execute("SELECT generation FROM m666_pilot_drill WHERE slot=?",
                             (spec.slot,)).fetchone()
        generation=current[0]+1 if current else 1
        conn.execute("""INSERT INTO m666_pilot_drill VALUES(?,?,?,?,?)
           ON CONFLICT(slot) DO UPDATE SET state='diagnostic',
                 generation=excluded.generation""",
           (spec.slot,spec.account_id,spec.owner_user_id,
            "diagnostic",generation))
        conn.commit()
    return {"state":"diagnostic","generation":generation,
            "smtp_send_enabled":False,"production_release_authorized":False}


def simulate_rollback(spec:RUNTIME.RuntimeSpec,*,test_mode=False)->dict:
    """Fail safe: first quarantine queued jobs, then turn diagnostic off.

    If process crashes between the two SQLite commits, private jobs are
    already cancelled and physically cannot be submitted by this worker.
    Unknown delivery must remain unknown and be reconciled externally.
    """
    _test_gate(spec,test_mode)
    try:
        with sqlite3.connect(spec.queue_path,timeout=10,
                             isolation_level=None) as queue:
            queue.execute("BEGIN IMMEDIATE")
            if queue.execute("""SELECT count(*) FROM m664_offline_handoffs
                      WHERE slot<>?""",(spec.slot,)).fetchone()[0]:
                raise PilotGateError("Cross-account queue contamination")
            unknown=queue.execute("""SELECT count(*) FROM m664_offline_handoffs
                      WHERE slot=? AND state='delivery_unknown'""",
                      (spec.slot,)).fetchone()[0]
            quarantined=queue.execute("""UPDATE m664_offline_handoffs
                      SET state='cancelled',revision=revision+1
                      WHERE slot=? AND state='queued'""",
                      (spec.slot,)).rowcount
            queue.commit()
        with sqlite3.connect(spec.control_path,timeout=10) as control:
            control.execute("BEGIN IMMEDIATE")
            control.execute(PILOT_SCHEMA)
            previous=control.execute("""SELECT generation,account_id,owner_user_id
                   FROM m666_pilot_drill WHERE slot=?""",
                   (spec.slot,)).fetchone()
            if previous and previous[1:]!=(spec.account_id,spec.owner_user_id):
                raise PilotGateError("Pilot identity conflict")
            generation=previous[0]+1 if previous else 1
            control.execute("""INSERT INTO m666_pilot_drill VALUES(?,?,?,?,?)
                   ON CONFLICT(slot) DO UPDATE SET state='disabled',
                   generation=excluded.generation""",
                   (spec.slot,spec.account_id,spec.owner_user_id,
                    "disabled",generation))
            control.commit()
    except (sqlite3.Error,OSError):
        raise PilotGateError("Synthetic pilot rollback failed closed") from None
    return {"state":"disabled","generation":generation,
            "quarantined_jobs":quarantined,"unresolved_delivery":unknown,
            "next_action":("manual_reconcile_no_retry" if unknown else
                           "none_no_send"),
            "smtp_send_enabled":False,"production_release_authorized":False}


def forbid_real_pilot(*_args,**_kwargs):
    raise PilotGateError("Real 4193 pilot release is not implemented")
