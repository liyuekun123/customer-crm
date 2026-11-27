#!/usr/bin/env python3
"""Real Step5 cutover inventory; NEVER changes launchd, mail, queues or CRM.

The old 4192 Alex queue and old 4193 Iris queue are authoritative until
independently drained. A pending legacy SMTP job is never cloned into a new
queue. Unknown deliveries stay unresolved, not retried.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

import httpx

ROOT=Path(__file__).resolve().parents[1]
COMPANY='LANJING'
ACCOUNTS=('alex@lanjingchemical.com','iris@lanjingchemical.com')


class InventoryError(ValueError):
    pass


def _ro(path:Path):
    if not path.is_file() or path.is_symlink():
        raise InventoryError('Regular immutable queue/CRM path required')
    conn=sqlite3.connect(path.resolve().as_uri()+'?mode=ro',
                         uri=True,timeout=8)
    conn.row_factory=sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


def _queue(path:Path):
    with closing(_ro(path)) as conn:
        if conn.execute('PRAGMA quick_check').fetchone()[0]!='ok':
            raise InventoryError('Legacy queue integrity is not OK')
        statuses={r['status']:r['n'] for r in conn.execute(
            'SELECT status,COUNT(*) n FROM outbox GROUP BY status')}
        active=[dict(r) for r in conn.execute('''
          SELECT external_id,status,send_at_cst
          FROM outbox WHERE status IN ('scheduled','pending','sending',
              'delivery_unknown','sent_archive_failed')
          ORDER BY external_id LIMIT 100''')]
        return {'quick_check':'ok','total':sum(statuses.values()),
                'by_status':statuses,'unsettled':active,
                'unsettled_count':sum(statuses.get(x,0) for x in
                    ('scheduled','pending','sending','delivery_unknown',
                     'sent_archive_failed'))}


def _health(port:int):
    try:
        with httpx.Client(timeout=3,trust_env=False) as client:
            resp=client.get(f'http://127.0.0.1:{port}/health')
        if resp.status_code!=200:return {'ok':False,'http':resp.status_code}
        data=resp.json()
        if not isinstance(data,dict):return {'ok':False}
        return {'ok':data.get('ok') is True,
                'service':data.get('service'),
                'mailbox_id':data.get('mailbox_id'),
                'scheduler_running':data.get('scheduler_running'),
                'outbound_enabled':data.get('outbound_enabled')}
    except (httpx.HTTPError,ValueError,TypeError):
        return {'ok':False,'status':'unreachable'}


def assess(*,root:Path=ROOT,with_health:bool=True)->dict:
    root=Path(root).resolve()
    db=root/'server/data/lanjing_crm.db'
    old_alex=root.parent/'luoke-email-mcp/lanjing_outbox.db'
    old_iris=root/'runtime/iris_email_outbox.db'
    blockers=[]
    with closing(_ro(db)) as conn:
        if conn.execute('PRAGMA quick_check').fetchone()[0]!='ok':
            blockers.append('formal_crm_integrity_failed')
        rows=[dict(r) for r in conn.execute('''
          SELECT a.id account_id,a.address_normalized mailbox_id,
            u.id owner_user_id,u.status user_status,u.role,
            a.verification_status,a.enabled,b.active binding_active,
            b.permission,p.transport_key,p.status transport_status
          FROM channel_accounts a
          JOIN user_channel_bindings b ON b.account_id=a.id
          JOIN crm_users u ON u.id=b.user_id
          LEFT JOIN mailbox_transport_profiles p
            ON p.mailbox_account_id=a.id
          WHERE a.company_id=? AND a.channel='email'
            AND a.address_normalized IN (?,?)
          ORDER BY a.address_normalized''',(COMPANY,*ACCOUNTS))]
        for email in ACCOUNTS:
            found=[r for r in rows if r['mailbox_id']==email]
            if (len(found)!=1 or found[0]['permission']!='owner'
                    or found[0]['user_status']!='active'
                    or found[0]['verification_status']!='verified'
                    or found[0]['enabled']!=1
                    or found[0]['binding_active']!=1
                    or found[0]['transport_status']!='ready'):
                blockers.append('unverified_unique_owner_'+email.split('@')[0])
        outbox={r['status']:r['n'] for r in conn.execute('''
          SELECT status,COUNT(*) n FROM email_outbox
          GROUP BY status''')}
        unknown=[r[0] for r in conn.execute('''
          SELECT id FROM email_outbox
          WHERE status IN ('sending','delivery_unconfirmed',
                           'sent_archive_failed') ORDER BY id''')]
        old_scheduled=[dict(r) for r in conn.execute('''
          SELECT id,status,approval_status,send_at_beijing,
            mailbox_account_id,transport_job_account_id
          FROM email_outbox
          WHERE status IN ('approved','scheduled')
          ORDER BY id LIMIT 500''')]
        unbound=[r['id'] for r in old_scheduled
                 if not r['mailbox_account_id']]
        leases=conn.execute('''SELECT COUNT(*) FROM email_account_sync_leases
          WHERE lease_token IS NOT NULL AND
            lease_expires_at >strftime('%s','now')''').fetchone()[0]
    for name,path in (('alex_legacy',old_alex),('iris_legacy',old_iris)):
        if name=='alex_legacy':
            try:alex=_queue(path)
            except (InventoryError,sqlite3.Error,OSError):
                alex=None;blockers.append('alex_queue_readonly_integrity_unavailable')
        else:
            try:iris=_queue(path)
            except (InventoryError,sqlite3.Error,OSError):
                iris=None;blockers.append('iris_queue_readonly_integrity_unavailable')
    if alex is not None and alex['unsettled_count']:
        blockers.append('alex_old_queue_has_unsettled_jobs')
    if iris is not None and iris['unsettled_count']:
        blockers.append('iris_old_queue_has_unsettled_jobs')
    if unknown:blockers.append('crm_delivery_uncertain_requires_manual_reconciliation')
    if unbound:blockers.append('legacy_approved_or_scheduled_unbound_emails')
    if leases:blockers.append('inbound_account_lease_active')
    health={}
    if with_health:
        health={'alex_4192':_health(4192),'iris_4193':_health(4193)}
        if (not health['alex_4192']['ok']
                or health['alex_4192']['mailbox_id']!=ACCOUNTS[0]):
            blockers.append('alex_old_service_not_verified')
        if (not health['iris_4193']['ok']
                or health['iris_4193']['mailbox_id']!=ACCOUNTS[1]):
            blockers.append('iris_old_service_not_verified')
        # A running legacy SMTP scheduler is not a writer-stop proof!
        if health['alex_4192'].get('scheduler_running'):
            blockers.append('alex_old_writer_still_active')
        if health['iris_4193'].get('scheduler_running'):
            blockers.append('iris_old_writer_still_active')
    if any(r['transport_key']!='http://127.0.0.1:4193'
           for r in rows):
        blockers.append('crm_transport_profiles_not_yet_unified')
    # Even if future queues drain, this diagnostic cannot authenticate a
    # service STOP acknowledgement or change an exclusive writer lease.
    blockers.append('signed_old_writer_stop_proof_not_yet_issued')
    return {'ok':True,'mode':'strict_readonly_step5_inventory',
      'company_id':COMPANY,'owners':rows,
      'legacy_queues':{'alex':alex,'iris':iris},
      'crm_outbox_by_status':outbox,
      'crm_uncertain_email_ids':unknown,
      'legacy_unbound_approved_email_ids':unbound,
      'active_inbound_leases':leases,'services':health,
      'blockers':sorted(set(blockers)),
      'production_cutover_ready':False,
      'smtp_sent':0,'crm_records_changed':0,'queue_records_changed':0,
      'safe_to_retry_unknown_delivery':False}


if __name__=='__main__':
    try:print(json.dumps(assess(),ensure_ascii=False,indent=2))
    except (InventoryError,sqlite3.Error,OSError) as exc:
        print(json.dumps({'ok':False,'error_type':type(exc).__name__}))
        raise SystemExit(2)
