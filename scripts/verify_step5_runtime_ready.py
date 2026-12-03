#!/usr/bin/env python3
"""Verify signed new 4193 runtime; prints only ready, hold, or unchanged.

Used by launchd_crm.sh AFTER an operator-controlled STOP and profile update.
No SMTP/IMAP, no credentials printed, no CRM/queue writes. Marker presence
always freezes legacy scanners even if this verifier crashes.
"""
from __future__ import annotations

import os
import socket
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'server'))
import multi_sales_step3_outbound as OUT
import multi_sales_employee_transport_protocol as CONTROL
import multi_sales_step5_writer_stop as STOP
import multi_sales_employee_queue_v2 as QUEUE
import multi_sales_mail_hub_m658 as HUB
import multi_sales_mail_hub_runtime_m659 as RUNTIME
import multi_sales_step5_imap_pins as PINS


def status(*,root:Path=ROOT):
    root=Path(root).resolve()
    marker=root/'runtime/step5_transition_hold.active'
    if not marker.exists() and not marker.is_symlink():
        return 'unchanged'
    if marker.is_symlink() or not marker.is_file():return 'hold'
    try:
        if marker.read_bytes()!=b'lanjing-step5-legacy-scanners-held-v1\n':
            return 'hold'
    except OSError:return 'hold'
    if os.environ.get('CRM_TEST_MODE')=='1':return 'hold'
    if not STOP.old_services_remain_disabled():return 'hold'
    import database_access as DB_ACCESS
    db=root/'server/data/lanjing_crm.db'
    if not PINS.verify(db,root/'runtime'):return 'hold'
    try:
        with closing(DB_ACCESS.open_readonly(db.resolve(),timeout=5,rows=True)) as conn:
            conn.row_factory=sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            rows=conn.execute('''SELECT c.id,c.address_normalized,b.user_id,
                c.enabled,c.verification_status,p.transport_key,
                p.status AS transport_status,b.active,
                b.permission,u.status AS user_status
                FROM channel_accounts c
                JOIN user_channel_bindings b ON b.account_id=c.id
                JOIN crm_users u ON u.id=b.user_id
                JOIN mailbox_transport_profiles p ON p.mailbox_account_id=c.id
                WHERE c.company_id='LANJING' AND c.channel='email'
                  AND c.address_normalized IN ('alex@lanjingchemical.com',
                                               'iris@lanjingchemical.com')''').fetchall()
            if (len(rows)!=2 or
                    {r['address_normalized'] for r in rows}!=
                    {'alex@lanjingchemical.com','iris@lanjingchemical.com'}):
                return 'hold'
            for r in rows:
                if (r['enabled']!=1 or r['active']!=1
                        or r['transport_key']!='http://127.0.0.1:4193'
                        or r['transport_status']!='ready'
                        or r['verification_status']!='verified'
                        or r['permission']!='owner'
                        or r['user_status']!='active'
                        or r['user_id'] is None):
                    return 'hold'
                identity=CONTROL.Identity(r['user_id'],r['id'],
                     r['address_normalized'],'http://127.0.0.1:4193')
                if not OUT._writer_stopped(root/'runtime',identity):return 'hold'
                source=HUB.inspect(conn,r['user_id'],r['id'])
                spec=RUNTIME.spec_for(source,root/'runtime')
                QUEUE.validate_path(identity,spec.queue_path)
                with closing(sqlite3.connect(
                    spec.queue_path.resolve().as_uri()+'?mode=ro',
                    uri=True,timeout=3)) as queue:
                    queue.execute('PRAGMA query_only=ON')
                    row=queue.execute('''SELECT slot,account_id,owner_user_id,
                        sender,dispatch_enabled,schema_version
                        FROM m673_queue_identity LIMIT 2''').fetchall()
                    if row!=[(spec.slot,r['id'],r['user_id'],
                               r['address_normalized'],1,2)]:return 'hold'
        if OUT._old_4192_listener_active():return 'hold'
        # After the unique-writer cutover, ACTIVE 4193 IMAP leases are
        # normal. They may not downgrade the CRM to a legacy SMTP hold.
        # The old SMTP queues and all unbound old approvals are still
        # required to be fully drained; previous launchd writers remain OFF.
        # A post-cutover unbound *new* unsent approval is an isolated draft
        # authoring defect, not evidence that either retired 4192 writer
        # can run. The old queues/old approvals remain strictly drained.
        # New unbound messages are individually refused by CRM routing.
        if not STOP.post_cutover_drained(root/'runtime',allow_active_leases=True):
            return 'hold'
        with httpx.Client(timeout=2,trust_env=False) as client:
            r=client.get('http://127.0.0.1:4193/health')
        if r.status_code!=200:return 'hold'
        info=r.json()
        if (info.get('ok') is not True
                or info.get('service')!='lanjing-unified-email-hub'
                or info.get('account_isolated') is not True
                or info.get('legacy_iris_scheduler_running_here') is not False
                or info.get('smtp_release_switch_enabled') is not True
                or info.get('unified_scheduler_running') is not True):
            return 'hold'
        return 'ready'
    except (sqlite3.Error,DB_ACCESS.DBError,httpx.HTTPError,ValueError,TypeError,OSError,
            QUEUE.QueueRefused,HUB.MailHubRegistryError,
            RUNTIME.RuntimeIsolationError):
        return 'hold'


if __name__=='__main__':
    print(status())
