#!/usr/bin/env python3
"""One-shot, owner-approved 4192+old-4193 -> unified-4193 handoff.

Default is STRICTLY read-only preflight. --execute is never invoked by a
daemon/worker and only operates once BOTH real legacy queues have drained.
Never cancels, copies, re-approves, retries, or sends a customer's email.

The cutover is intentionally fail-closed after the first launchctl STOP.
Interrupted/partial transitions require operator investigation; the script
must not bootstrap old writers as a generic rollback.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'server'))

import multi_sales_step3_outbound as OUT
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_step5_commission as COMMISSION
import multi_sales_step5_imap_pins as PINS
import multi_sales_step5_profile_switch as SWITCH
import multi_sales_step5_writer_stop as STOP
import multi_sales_smtp_vault_m737 as VAULT
import multi_sales_step6_legacy_migration as MIGRATE
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME

CRM_LABEL='com.luoke.customercrm'
OLD_LABELS=STOP.SERVICES
NEW_LABEL='com.lanjing.crm.unified.emailhub'
BACKUP_PREFIX='lanjing_crm_pre_step5_'
AGENT_FOLDER=Path.home()/'Library/LaunchAgents'
TEMPLATE=ROOT/'scripts/launchd'/f'{NEW_LABEL}.plist'
NEW_PLIST=AGENT_FOLDER/f'{NEW_LABEL}.plist'


class CutoverDenied(RuntimeError):pass


def _launch(*parts,check=True):
    result=subprocess.run(('/bin/launchctl',*parts),capture_output=True,
                          text=True,timeout=12,check=False)
    if check and result.returncode:
        raise CutoverDenied(f'launchctl {parts[0]} denied for {parts[-1]}')
    return result


def _loaded(label):
    return _launch('print',f'gui/{os.getuid()}/{label}',check=False).returncode==0


def _listener(port):
    try:
        with socket.create_connection(('127.0.0.1',port),timeout=.4):
            return True
    except ConnectionRefusedError:return False
    except OSError:return True  # network ambiguity must fail closed


def _original_identity():
    import httpx
    expected=((4192,'lanjing-email','alex@lanjingchemical.com'),
              (4193,'lanjing-iris-email-mcp','iris@lanjingchemical.com'))
    try:
        with httpx.Client(timeout=3,trust_env=False) as client:
            for port,service,sender in expected:
                response=client.get(f'http://127.0.0.1:{port}/health')
                if response.status_code!=200:return False
                data=response.json()
                if (data.get('ok') is not True or
                        data.get('service')!=service or
                        data.get('mailbox_id')!=sender or
                        data.get('scheduler_running') is not True):
                    return False
        return True
    except (httpx.HTTPError,ValueError,TypeError):
        return False


def _verified_backup():
    folder=ROOT/'runtime/production_backups'
    if not folder.is_dir() or folder.is_symlink():return False
    records=sorted(folder.glob(BACKUP_PREFIX+'*CST.verify.json'),reverse=True)
    for record in records:
        try:
            if record.is_symlink() or stat.S_IMODE(record.stat().st_mode)&0o077:
                continue
            meta=json.loads(record.read_text())
            name=meta['backup_file']
            if (Path(name).name!=name or
                    not name.startswith(BACKUP_PREFIX) or not name.endswith('.db') or
                    meta['source']!='server/data/lanjing_crm.db' or
                    meta['sqlite_integrity_check']!='ok'):
                continue
            target=folder/name
            if (target.is_symlink() or not target.is_file()
                    or stat.S_IMODE(target.stat().st_mode)&0o077
                    or target.stat().st_size!=meta['size_bytes']):
                continue
            h=hashlib.sha256()
            with open(target,'rb') as stream:
                for chunk in iter(lambda:stream.read(8*1024*1024),b''):
                    h.update(chunk)
            if h.hexdigest()==meta['sha256']:return True
        except (OSError,ValueError,KeyError,TypeError):
            continue
    return False


def preflight(*,root:Path=ROOT,verify_backup=True,migrate_pending=False):
    root=Path(root).resolve()
    db=root/'server/data/lanjing_crm.db';runtime=root/'runtime'
    failures=[]
    if os.environ.get('CRM_TEST_MODE')=='1':
        failures.append('production_test_mode_forbidden')
    marker=root/'runtime/step5_transition_hold.active'
    if marker.exists() or marker.is_symlink():
        failures.append('cutover_already_started_no_rerun')
    if not PINS.verify(db,runtime):
        failures.append('new_4193_dual_imap_pins_unverified')
    if not STOP._legacy_drained(runtime):
        if migrate_pending:
            try:
                pending=MIGRATE.plan(db,root.parent/'luoke-email-mcp/lanjing_outbox.db')
                if not pending:
                    failures.append('legacy_migration_plan_empty')
                with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as con:
                    con.execute('PRAGMA query_only=ON')
                    remaining=con.execute('''SELECT COUNT(*) FROM email_outbox
                       WHERE mailbox_account_id IS NULL AND
                             status IN ('approved','scheduled','sending')
                             AND id NOT IN ('EML-0366','EML-0367')''').fetchone()[0]
                    leases=con.execute('''SELECT COUNT(*) FROM email_account_sync_leases
                       WHERE lease_token IS NOT NULL
                         AND lease_expires_at>strftime('%s','now')''').fetchone()[0]
                if remaining or leases:
                    failures.append('other_legacy_approved_or_inbound_lease')
            except (MIGRATE.MigrationDenied,sqlite3.Error,OSError):
                failures.append('legacy_approved_pending_migration_verification_failed')
        else:
            failures.append('legacy_pending_or_approved_mail_or_active_inbox_lease')
    if not _listener(4192) or not _listener(4193):
        failures.append('original_service_listener_missing_or_in_ambiguous_state')
    if not _original_identity():
        failures.append('original_alex_or_iris_service_identity_mismatch')
    if any(not _loaded(label) for label in (CRM_LABEL,*OLD_LABELS)):
        failures.append('expected_old_launchd_service_not_loaded')
    if _loaded(NEW_LABEL) or NEW_PLIST.exists() or NEW_PLIST.is_symlink():
        failures.append('new_4193_launchd_present_manual_recovery_required')
    if verify_backup and not _verified_backup():
        failures.append('owner_approved_verified_pre_cutover_backup_missing')
    try:
        with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True,timeout=5) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            owners=SWITCH._read_accounts(conn)
            if owners[0]['enabled']!=0:
                failures.append('alex_profile_not_in_legacy_pre_switch_state')
            if owners[1]['enabled']!=1:
                failures.append('iris_profile_not_in_legacy_pre_switch_state')
    except (sqlite3.Error,OSError,SWITCH.SwitchDenied):
        failures.append('unique_account_owner_or_old_profile_unverified')
    if shutil.disk_usage(runtime).free < 2*1024**3:
        failures.append('insufficient_disk_for_fresh_cutover_backup')
    return {'ready':not failures,'blockers':sorted(set(failures)),
            'port_4192_expected_legacy':True,'port_4193_expected_old_iris':True,
            'migrate_pending_approved':bool(migrate_pending),
            'backup_selected':'yes','smtp_sent':0,'customer_rows_changed':0,
            'old_queue_jobs_changed':0}


def _stop(label):
    path=f'gui/{os.getuid()}/{label}'
    if not _loaded(label):
        raise CutoverDenied(f'Unexpected pre-stop launchd state: {label}')
    _launch('disable',path)
    _launch('bootout',path)
    # launchctl bootout returns before the per-user domain fully forgets the
    # service. Boundedly observe the actual terminal state, don't treat an
    # immediate transient print as a permanent failed STOP acknowledgement.
    for _ in range(24):
        if not _loaded(label):break
        time.sleep(.25)
    else:
        raise CutoverDenied(f'Former service still loaded: {label}')


def _new_plist(*,release:bool):
    if (NEW_PLIST.is_symlink() or TEMPLATE.is_symlink() or
            NEW_PLIST.parent.is_symlink()):
        raise CutoverDenied('Unsafe unified LaunchAgent path')
    if NEW_PLIST.exists() and not NEW_PLIST.is_file():
        raise CutoverDenied('Unexpected unified LaunchAgent path')
    data=plistlib.loads(TEMPLATE.read_bytes())
    if (data.get('Label')!=NEW_LABEL or
            data.get('ProgramArguments')!=[
                str(ROOT/'.venv/bin/python'),
                str(ROOT/'scripts/run_step5_unified_mailhub.py')]):
        raise CutoverDenied('LaunchAgent template is not the expected unified entry')
    flags=data['EnvironmentVariables']
    if (flags.get('LANJING_UNIFIED_HUB_PORT')!='4193' or
            flags.get('LANJING_4193_SINGLE_WRITER_CUTOVER_ENABLED')!='1'):
        raise CutoverDenied('Unsafe template service flags')
    flags['LANJING_4193_STEP3_SMTP_RELEASE_ENABLED']='1' if release else '0'
    flags['LANJING_4193_STEP5_SCHEDULER_ENABLED']='1' if release else '0'
    NEW_PLIST.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    temporary=NEW_PLIST.with_suffix('.step6-private.tmp')
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|
               getattr(os,'O_NOFOLLOW',0),0o600)
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(plistlib.dumps(data));stream.flush();os.fsync(stream.fileno())
        os.replace(temporary,NEW_PLIST)
    except BaseException:
        if temporary.exists():temporary.unlink()
        raise
    os.chmod(NEW_PLIST,0o600)


def _new_health(*,release):
    import httpx
    for _ in range(16):
        try:
            with httpx.Client(timeout=2,trust_env=False) as client:
                response=client.get('http://127.0.0.1:4193/health')
            data=response.json()
            if (response.status_code==200 and data.get('ok') is True and
                    data.get('service')=='lanjing-unified-email-hub' and
                    data.get('account_isolated') is True and
                    data.get('smtp_release_switch_enabled') is release and
                    data.get('unified_scheduler_running') is release):
                return True
        except (httpx.HTTPError,ValueError,TypeError):pass
        time.sleep(.5)
    return False


def _fresh_backup(db:Path,runtime:Path):
    # The previously authorized 7 Nov backup predates live sends. Re-snapshot
    # after both real mail writers stop and BEFORE the irreversible route
    # transaction, or restoring an old snapshot could resurrect sent mail.
    from datetime import datetime
    from zoneinfo import ZoneInfo
    folder=runtime/'production_backups'
    if folder.is_symlink() or stat.S_IMODE(folder.stat().st_mode)&0o077:
        raise CutoverDenied('Backup directory not private')
    tag=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y%m%d_%H%M%S_CST')
    path=folder/('lanjing_crm_step6_cutover_'+tag+'.db')
    fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY|
               getattr(os,'O_NOFOLLOW',0),0o600)
    os.close(fd)
    try:
        from contextlib import closing
        with closing(sqlite3.connect(db.as_uri()+'?mode=ro',
                                     uri=True,timeout=12)) as src:
            src.execute('PRAGMA query_only=ON')
            with closing(sqlite3.connect(path,timeout=12)) as dst:
                src.backup(dst,pages=2048,sleep=.01)
                dst.commit()
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',
                                    uri=True)) as verify:
            verify.execute('PRAGMA query_only=ON')
            if (verify.execute('PRAGMA quick_check').fetchone()[0]!='ok' or
                    verify.execute('PRAGMA integrity_check').fetchone()[0]!='ok'):
                raise CutoverDenied('Fresh production cutover snapshot corrupted')
        os.chmod(path,0o600)
        digest=hashlib.sha256()
        with open(path,'rb') as stream:
            for chunk in iter(lambda:stream.read(8*1024*1024),b''):
                digest.update(chunk)
        report={'backup_file':path.name,
                'source':'server/data/lanjing_crm.db',
                'size_bytes':path.stat().st_size,
                'sha256':digest.hexdigest(),
                'sqlite_quick_check':'ok','sqlite_integrity_check':'ok',
                'purpose':'step6_immediate_pre_profile_switch_snapshot',
                'owner_backup_decision':'yes'}
        manifest=path.with_suffix('.verify.json')
        fd=os.open(manifest,os.O_CREAT|os.O_EXCL|os.O_WRONLY|
                   getattr(os,'O_NOFOLLOW',0),0o600)
        with os.fdopen(fd,'w') as output:
            json.dump(report,output,sort_keys=True,indent=2)
            output.write('\n');output.flush();os.fsync(output.fileno())
        return path.name
    except BaseException:
        # Retain even an incomplete file quarantined rather than overwrite.
        raise


def execute(*,backup_decision:str,owner_authorized:bool,
            migrate_pending:bool=False):
    if backup_decision!='yes' or not owner_authorized:
        raise CutoverDenied('Owner explicitly selected pre-migration backup; full approval required')
    report=preflight(migrate_pending=migrate_pending)
    if not report['ready']:
        raise CutoverDenied('NO CHANGES; production cutover blocked: '+
                            ','.join(report['blockers']))
    db=ROOT/'server/data/lanjing_crm.db'
    runtime=ROOT/'runtime'
    # Freeze customer approval/queue writes FIRST. Until the last step,
    # the authenticated CRM app stays stopped; its gateway may show downtime.
    _stop(CRM_LABEL)
    if _listener(4180):
        raise CutoverDenied('CRM is still reachable; writer freeze unverified')
    for label in OLD_LABELS:
        _stop(label)
    if not STOP.host_stop_verified():
        raise CutoverDenied('Former writers survived STOP')
    if migrate_pending:
        # Validate a second time with both senders physically stopped.
        MIGRATE.plan(db,ROOT.parent/'luoke-email-mcp/lanjing_outbox.db')
    elif not STOP._legacy_drained(runtime):
        raise CutoverDenied('Unsettled legacy queue survived STOP')
    snapshot=_fresh_backup(db,runtime)
    migration={'migrated':0,'new_4193_personal_approval_required':False}
    if migrate_pending:
        migration=MIGRATE.transfer(db,
            ROOT.parent/'luoke-email-mcp/lanjing_outbox.db',
            operator_authorized=True,backup_verified=True)
    if not STOP._legacy_drained(runtime):
        raise CutoverDenied('Legacy send queue remains active after migration')
    os.environ['CRM_TEST_MODE']='0'
    os.environ[OUT.CUTOVER]='1'
    os.environ[OUT.RELEASE]='0'
    with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as conn:
        conn.row_factory=sqlite3.Row
        owners=SWITCH._read_accounts(conn)
    for row in owners:
        identity=CONTROL.Identity(row['user_id'],row['id'],
                     row['address_normalized'],'http://127.0.0.1:4193')
        STOP.issue(runtime,identity,backup_decision='yes',
                   operator_authorized=True)
        COMMISSION.commission(db,runtime,row['user_id'],row['id'],
                   backup_decision='yes',operator_authorized=True,
                   staged_legacy_alex=row['address_normalized']=='alex@lanjingchemical.com')
    if migrate_pending:
        spec=RUNTIME.spec_for(HUB.inspect_readonly(
             db,'usr_alex','mail_alex_lanjing'),runtime)
        migration['queue_hold']=MIGRATE.register_holds(
             db,ROOT.parent/'luoke-email-mcp/lanjing_outbox.db',
             spec.queue_path)
    switched=SWITCH.switch(db,runtime,backup_decision='yes',operator_authorized=True)
    _new_plist(release=False)
    _launch('bootstrap',f'gui/{os.getuid()}',str(NEW_PLIST))
    if not _new_health(release=False):
        raise CutoverDenied('Unified 4193 did not pass SMTP-OFF startup health')
    _launch('bootout',f'gui/{os.getuid()}/{NEW_LABEL}')
    if _listener(4193):
        raise CutoverDenied('Staged 4193 still holds the port')
    _new_plist(release=True)
    _launch('bootstrap',f'gui/{os.getuid()}',str(NEW_PLIST))
    if not _new_health(release=True):
        raise CutoverDenied('Unified 4193 failed SMTP release/scheduler health')
    from scripts.verify_step5_runtime_ready import status
    if status(root=ROOT)!='ready':
        raise CutoverDenied('CRM runtime gate did not accept unified 4193')
    _launch('enable',f'gui/{os.getuid()}/{CRM_LABEL}')
    crm_plist=AGENT_FOLDER/f'{CRM_LABEL}.plist'
    if crm_plist.is_symlink() or not crm_plist.is_file():
        raise CutoverDenied('CRM original LaunchAgent identity unavailable')
    _launch('bootstrap',f'gui/{os.getuid()}',str(crm_plist))
    if not _loaded(CRM_LABEL) or _listener(4192):
        raise CutoverDenied('CRM restart or 4192 exclusivity failed')
    if not STOP.old_services_remain_disabled():
        raise CutoverDenied('Former KeepAlive writer was re-enabled')
    return {'ok':True,'service':'lanjing-unified-email-hub',
            'only_smtp_listener':4193,'crm':4180,
            'alex_and_iris_owners':2,'new_queues_empty_at_cutover':True,
            'old_queue_jobs_imported':0,'migration':migration,
            'customer_test_emails_sent':0,
            'fresh_cutover_backup':snapshot,'crm_profile_update':switched}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--execute',action='store_true',
                   help='STOP BOTH OLD WRITERS and perform one irreversible live handoff')
    p.add_argument('--backup',choices=('yes',),default=None)
    p.add_argument('--owner-approved',action='store_true')
    p.add_argument('--migrate-pending',action='store_true',
                   help='Only EML-0366/0367; retire old jobs and require 4193 owner reapproval')
    a=p.parse_args(argv)
    try:
        result=(execute(backup_decision=a.backup,
                        owner_authorized=a.owner_approved,
                        migrate_pending=a.migrate_pending)
                if a.execute else preflight(migrate_pending=a.migrate_pending))
        print(json.dumps(result,ensure_ascii=False,indent=2))
        return 0 if result.get('ready',True) else 2
    except CutoverDenied as exc:
        print(json.dumps({'ok':False,'status':'safe_hold',
                          'reason':str(exc),'automatic_rollback':False,
                          'smtp_sent_by_cutover':0},ensure_ascii=False))
        return 2


if __name__=='__main__':raise SystemExit(main())
