"""Explicit, create-only queue provisioning after owner-approved cutover.

No preexisting queue is replaced, imported or silently rebound.  Production
requires confirmed backup decision, a *currently* verified unique employee
mailbox, independent signed STOP proof, a closed 4192 port and explicit
single-writer release. Must be invoked ONLY after both old queues drain and
the old services have been disabled by an audited operator transition.
"""
from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_employee_queue_v2 as QUEUE
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_step3_outbound as OUTBOUND
import multi_sales_step5_writer_stop as STOP


class CommissionDenied(ValueError):
    pass


def plan(database:Path,runtime:Path,actor:str,account:str,
         *,staged_legacy_alex:bool=False):
    database=Path(database).resolve();runtime=Path(runtime).resolve()
    try:
        registry=HUB.inspect_readonly(database,actor,account)
        spec=RUNTIME.spec_for(registry,runtime)
        identity=CONTROL.Identity(actor,account,spec.sender,
                                 'http://127.0.0.1:4193').validate()
    except (HUB.MailHubRegistryError,HUB.MailHubAuthError,
            RUNTIME.RuntimeIsolationError,CONTROL.ControlAuthError) as exc:
        raise CommissionDenied('Account identity cannot be provisioned') from exc
    current=registry['current_transport_is_4193']
    staged=(staged_legacy_alex
            and actor=='usr_alex' and account=='mail_alex_lanjing'
            and spec.sender=='alex@lanjingchemical.com'
            and registry.get('migration_required') is True)
    blockers=[]
    if not (current or staged):
        blockers.append('formal_account_transport_not_unified')
    if os.environ.get('CRM_TEST_MODE')=='1':
        blockers.append('live_provision_forbidden_in_test_mode')
    if os.environ.get(OUTBOUND.CUTOVER)!='1':
        blockers.append('single_writer_cutover_not_active')
    if not STOP.host_stop_verified() or not STOP._legacy_drained(runtime):
        blockers.append('old_services_or_queues_not_exclusively_drained')
    if OUTBOUND._old_4192_listener_active():
        blockers.append('old_alex_4192_listener_still_active')
    if not OUTBOUND._writer_stopped(runtime,identity):
        blockers.append('signed_former_writer_STOP_ack_missing')
    if spec.queue_path.exists() or spec.queue_path.is_symlink():
        blockers.append('new_account_queue_already_exists')
    return {'account_id':account,'owner_user_id':actor,
            'queue_path':str(spec.queue_path),'ready':not blockers,
            'blockers':blockers,'identity':identity,'spec':spec}


def commission(database:Path,runtime:Path,actor:str,account:str,
               *,backup_decision:str,operator_authorized:bool=False,
               staged_legacy_alex:bool=False):
    """One new empty queue. No service control, SMTP, legacy DB or CRM write.

    The operational runner must verify actual owner authorization to decide
    whether a production backup is wanted. An unsigned chat/tool assertion
    is not evidence of that decision and must not call this method directly.
    """
    if backup_decision not in ('yes','no') or not operator_authorized:
        raise CommissionDenied('Explicit owner backup decision required')
    state=plan(database,runtime,actor,account,
               staged_legacy_alex=staged_legacy_alex)
    if state['blockers']:
        raise CommissionDenied('Queue commissioning gates not satisfied: '+
                               ','.join(state['blockers']))
    identity=state['identity'];spec=state['spec']
    folder=spec.queue_path.parent
    root=folder.parent
    if (root.is_symlink() or folder.is_symlink()
            or root.parent.is_symlink()):
        raise CommissionDenied('Unsafe queue namespace')
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    folder.mkdir(mode=0o700,exist_ok=True)
    for path in (root,folder):
        if stat.S_IMODE(path.stat().st_mode)&0o077:
            raise CommissionDenied('Queue directory is not private')
    QUEUE.validate_path(identity,spec.queue_path,must_exist=False)
    flags=os.O_CREAT|os.O_EXCL|os.O_WRONLY|getattr(os,'O_NOFOLLOW',0)
    fd=os.open(str(spec.queue_path),flags,0o600)
    os.close(fd)
    try:
        with sqlite3.connect(spec.queue_path,timeout=10) as conn:
            conn.executescript(QUEUE.SCHEMA)
            conn.execute('INSERT INTO m673_queue_identity VALUES(?,?,?,?,1,2)',
                         (spec.slot,account,actor,identity.sender))
        os.chmod(spec.queue_path,0o600)
        # Recheck current owner, STOP and old listener AFTER the only write;
        # an ambiguous state must never be treated as a dispatch release.
        after=plan(database,runtime,actor,account,
                   staged_legacy_alex=staged_legacy_alex)
        if [b for b in after['blockers'] if b!='new_account_queue_already_exists']:
            raise CommissionDenied('Post-commissioning sender gate changed')
        result=QUEUE.inspect(identity,spec.queue_path)
        if result['queue_counts']!={}:
            raise CommissionDenied('Fresh account queue unexpectedly contains jobs')
        return {'ok':True,'account_id':account,'queue_created':True,
                'empty':True,'no_legacy_jobs_copied':True,
                'smtp_sent':0,'crm_written':0}
    except BaseException:
        # Never unlink on a partially completed write: another process might
        # have started interacting with the new path. Leave it quarantined
        # for an explicit human reconciliation, never auto-reset its queue.
        raise
