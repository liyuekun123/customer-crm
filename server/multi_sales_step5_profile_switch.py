"""Atomic formal CRM mailbox routing change AFTER former writers have stopped.

This high-impact production DB transaction is not a background operation.
Requires explicit owner backup decision, signed independent STOP evidence,
drained old queues, two commissioned empty new queues and a closed 4192/4193.
It NEVER imports old sent/unknown jobs into the new sending queue and cannot
authorize physical SMTP by itself.
"""
from __future__ import annotations

import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import multi_sales_step5_writer_stop as STOP
import multi_sales_step3_outbound as OUT
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_employee_queue_v2 as QUEUE
import multi_sales_step5_imap_pins as PINS


class SwitchDenied(ValueError):
    pass


def _read_accounts(conn):
    rows=[dict(r) for r in conn.execute('''
      SELECT a.id,a.address_normalized,a.enabled,a.verification_status,
        p.transport_key,p.status transport_status,b.user_id,b.active,
        b.permission,u.role,u.status user_status
      FROM channel_accounts a
      JOIN user_channel_bindings b ON b.account_id=a.id
      JOIN crm_users u ON u.id=b.user_id
      JOIN mailbox_transport_profiles p ON p.mailbox_account_id=a.id
      WHERE a.company_id='LANJING' AND a.channel='email'
        AND a.address_normalized IN ('alex@lanjingchemical.com',
                                     'iris@lanjingchemical.com')''')]
    if len(rows)!=2:
        raise SwitchDenied('Expected precisely two uniquely owned formal mailboxes')
    by_mail={r['address_normalized']:r for r in rows}
    if len(by_mail)!=2:raise SwitchDenied('Ambiguous mailbox owner binding')
    alex=by_mail.get('alex@lanjingchemical.com')
    iris=by_mail.get('iris@lanjingchemical.com')
    if (not alex or not iris or alex['user_id']!='usr_alex'
            or alex['id']!='mail_alex_lanjing'
            or alex['role']!='admin' or iris['role']!='sales'
            or alex['transport_key']!='http://127.0.0.1:4192'
            or iris['transport_key']!='http://127.0.0.1:4193'
            or iris['enabled']!=1):
        raise SwitchDenied('Old mailbox deployment differs from reviewed plan')
    if any(r['user_status']!='active' or r['verification_status']!='verified'
           or r['transport_status']!='ready' or r['active']!=1
           or r['permission']!='owner' for r in rows):
        raise SwitchDenied('Account owner activation or verification changed')
    return (alex,iris)


def switch(database:Path,runtime:Path,*,backup_decision:str,
           operator_authorized:bool=False):
    if backup_decision not in ('yes','no') or not operator_authorized:
        raise SwitchDenied('Owner must first decide whether to back up production DB')
    if (os.environ.get('CRM_TEST_MODE')=='1'
            or os.environ.get(OUT.CUTOVER)!='1'
            or os.environ.get(OUT.RELEASE)=='1'):
        raise SwitchDenied('Route switch requires unique-writer staging with SMTP OFF')
    if not STOP.host_stop_verified() or not STOP._legacy_drained(runtime):
        raise SwitchDenied('Both old services must be stopped and old jobs drained')
    database=Path(database).resolve();runtime=Path(runtime).resolve()
    if not PINS.verify(database,runtime):
        raise SwitchDenied('Separate dual-account Step5 signed IMAP pins not commissioned')
    # Crash-safe fail-closed transition marker BEFORE the formal DB write.
    # The CRM launch service sees this marker and disables old readers until
    # the signed 4193 runtime passes its independent read-only readiness check.
    marker=runtime/'step5_transition_hold.active'
    if marker.is_symlink() or runtime.is_symlink():
        raise SwitchDenied('Unsafe atomic cutover marker path')
    if stat.S_IMODE(runtime.stat().st_mode)&0o077:
        raise SwitchDenied('Cutover marker directory must be private')
    flags=os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0)
    fd=os.open(marker,flags,0o600)
    try:
        if os.write(fd,b'lanjing-step5-legacy-scanners-held-v1\n')!=38:
            raise SwitchDenied('Incomplete cutover hold marker')
        os.fsync(fd)
    finally:os.close(fd)
    with closing(sqlite3.connect(database.as_uri()+'?mode=rw',
                                 uri=True,timeout=9,isolation_level=None)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('BEGIN IMMEDIATE')
        try:
            alex,iris=_read_accounts(conn)
            for r in (alex,iris):
                registry=HUB.inspect(conn,r['user_id'],r['id'])
                spec=RUNTIME.spec_for(registry,runtime)
                identity=CONTROL.Identity(
                    r['user_id'],r['id'],r['address_normalized'],
                    'http://127.0.0.1:4193')
                if not OUT._writer_stopped(runtime,identity):
                    raise SwitchDenied('Missing independently signed old-writer STOP proof')
                info=QUEUE.inspect(identity,spec.queue_path)
                if info['queue_counts']:
                    raise SwitchDenied('New account queue is not empty at cutover')
            if conn.execute('''SELECT COUNT(*) FROM email_outbox
              WHERE mailbox_account_id IS NULL
                AND status IN ('approved','scheduled','sending')''').fetchone()[0]:
                raise SwitchDenied('Legacy unbound approved or scheduled mail remains')
            if conn.execute('''SELECT count(*) FROM email_account_sync_leases
                WHERE lease_token IS NOT NULL
                  AND lease_expires_at>strftime('%s','now')''').fetchone()[0]:
                raise SwitchDenied('Mailbox IMAP lease in progress')
            updated=conn.execute('''UPDATE mailbox_transport_profiles
                SET transport_key='http://127.0.0.1:4193'
                WHERE mailbox_account_id=?
                  AND transport_key='http://127.0.0.1:4192' ''',
                (alex['id'],)).rowcount
            enabled=conn.execute('''UPDATE channel_accounts SET enabled=1
                WHERE id=? AND enabled=0 AND verification_status='verified' ''',
                (alex['id'],)).rowcount
            if updated!=1 or enabled not in (0,1):
                raise SwitchDenied('Concurrent CRM profile change detected')
            conn.commit()
            return {'ok':True,'alex_transport':'4193','iris_transport':'4193',
                    'alex_enabled':True,'old_pending_jobs_imported':0,
                    'historical_unknown_records_untouched':True,
                    'smtp_sent':0,'crm_profile_rows_updated':updated+enabled,
                    'new_queue_messages_created':0}
        except BaseException:
            conn.rollback()
            raise
