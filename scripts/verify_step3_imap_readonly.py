#!/usr/bin/env python3
"""Safe, one-shot real IMAP connection proof for the 4193 unified engine.

Read-only IMAP STATUS/UID discovery, no message headers, body, attachments,
CRM updates, marks-read, SMTP send, delivery queue or scheduler. This is
operator-invoked only, never an auto-running CRM background job.
"""
import os
import sqlite3
import sys
from pathlib import Path

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/'server'))
DB=(BASE/'server/data/lanjing_crm.db').resolve()
os.environ['CRM_DB']=str(DB)
os.environ['LANJING_4193_STEP3_IMAP_READ_ENABLED']='1'

from multi_sales_mailbox_runtime_pool import RuntimePool,RuntimeDenied

def main():
    with sqlite3.connect(DB.as_uri()+'?mode=ro',uri=True,timeout=5) as db:
        db.execute('PRAGMA query_only=ON')
        owners=db.execute('''SELECT b.user_id,c.id,c.address_normalized
            FROM user_channel_bindings b
            JOIN channel_accounts c ON c.id=b.account_id
            WHERE b.permission='owner' AND b.active=1
              AND c.company_id='LANJING'
              AND c.address_normalized IN (?,?)''',
            ('alex@lanjingchemical.com','iris@lanjingchemical.com')).fetchall()
    if len(owners)!=2:raise SystemExit('Two verified owner mailboxes required')
    pool=RuntimePool(DB,BASE/'runtime',BASE.parent/'luoke-email-mcp')
    checked=0
    try:
        for actor,account,sender in owners:
            try:
                result=pool.inspect_imap(actor,account,
                    operation='imap_bootstrap',params={
                        'folder':'INBOX','lookback':1},enabled=True)
                value=result['result']
                good=(value.get('ok') is True and
                      str(value.get('uidvalidity') or '').isdigit() and
                      str(value.get('uidnext') or '').isdigit())
                print('Mailbox:',sender,'IMAP_STATUS_OK:',good,
                      'message_content_read:',False)
                checked+=bool(good)
            except RuntimeDenied:
                print('Mailbox:',sender,'IMAP_STATUS_OK:',False,
                      'message_content_read:',False)
    finally:
        pool.close_all()
    print('Result:',checked,'of',len(owners),'accounts; SMTP sends: 0; CRM writes: 0')
    if checked!=len(owners):raise SystemExit(2)

if __name__=='__main__':main()
