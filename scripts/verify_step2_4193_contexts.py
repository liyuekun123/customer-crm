#!/usr/bin/env python3
"""No-send production commissioning proof for Alex and Iris on 4193.

Uses formal CRM owner rows read-only, CRM Vault credentials, and the actual
4192 email_service imported in two separate temporary OS processes. Workers
are stopped before return. NO IMAP, SMTP, scheduler, or CRM writes. Never
print passwords, encrypted blobs, addresses or message records.
"""
from __future__ import annotations
import os
import sqlite3
import sys
from pathlib import Path

BASE=Path(__file__).resolve().parents[1]
SERVER=BASE/'server'
sys.path.insert(0,str(SERVER))
DATABASE=(BASE/'server/data/lanjing_crm.db').resolve()
os.environ['CRM_DB']=str(DATABASE)

import multi_sales_smtp_settings_m736 as SETTINGS
from multi_sales_mailbox_runtime_pool import RuntimePool

def main():
    runtime=BASE/'runtime'
    legacy=BASE.parent/'luoke-email-mcp'
    with sqlite3.connect(DATABASE.as_uri()+'?mode=ro',uri=True,timeout=5) as conn:
        conn.execute('PRAGMA query_only=ON')
        rows=conn.execute('''SELECT b.user_id,c.id,c.address_normalized
                FROM channel_accounts c JOIN user_channel_bindings b
                ON b.account_id=c.id
                WHERE c.company_id='LANJING' AND c.channel='email'
                  AND c.address_normalized IN (?,?)
                  AND b.permission='owner' AND b.active=1''',
                ('alex@lanjingchemical.com','iris@lanjingchemical.com')).fetchall()
    if len(rows)!=2 or len({r[2] for r in rows})!=2:
        raise SystemExit('Step 2 refused: two unique formal accounts required')
    pool=RuntimePool(DATABASE,runtime,legacy)
    try:
        before={}
        for owner,account,_address in rows:
            spec=SETTINGS.resolve_owner_spec(DATABASE,runtime,owner,account)
            p=spec.queue_path
            before[account]=(p.exists(),p.stat().st_mtime_ns if p.exists() else None)
            result=pool.activate(owner,account,enabled=True)
            if not (result.get('running') and
                    result.get('original_engine') and
                    not result.get('send_enabled') and
                    not result.get('imap_enabled') and
                    not result.get('scheduler_enabled')):
                raise RuntimeError('Worker did not pass no-send gates')
        if len({w.proc.pid for w in pool._running.values()})!=2:
            raise RuntimeError('Both mailboxes were not isolated OS processes')
        for owner,account,_address in rows:
            pool.activate(owner,account,enabled=True)
            spec=SETTINGS.resolve_owner_spec(DATABASE,runtime,owner,account)
            p=spec.queue_path
            if before[account]!=(p.exists(),p.stat().st_mtime_ns if p.exists() else None):
                raise RuntimeError('Stage 2 unexpectedly modified a queue')
        print('Step2 production no-send proof: 2/2 distinct workers, '
              'CRM Vault verified, queue unchanged, SMTP/IMAP/scheduler OFF')
    finally:
        pool.close_all()

if __name__=='__main__':main()
