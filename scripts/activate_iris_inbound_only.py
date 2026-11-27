"""One-time audited formal mailbox linkage with backup, no SMTP permission.

Command must be invoked by an authorized operator from the CRM Mac. Reads
Keychain metadata only. Does not read mail, send SMTP, ingest CRM messages,
change any customer or outbox, or touch Alex's independent mail service.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/'server'))
import multi_sales_iris_inbound_activation as ACT

DB=BASE/'server/data/lanjing_crm.db'


def keychain_exists():
    try:
        result=subprocess.run(['/usr/bin/security','find-generic-password',
            '-s','com.lanjing.crm.email.iris','-a',ACT.EMAIL],
            capture_output=True,timeout=10,check=False)
        return result.returncode==0
    except (OSError,subprocess.SubprocessError):
        return False


def invariant(conn):
    return {
        'customers':conn.execute('SELECT count(*) FROM customers').fetchone()[0],
        'owners':conn.execute('SELECT owner_user_id,count(*) FROM customers GROUP BY owner_user_id ORDER BY owner_user_id').fetchall(),
        'outbox':conn.execute('SELECT count(*) FROM email_outbox').fetchone()[0],
        'mail_outbox_states':conn.execute('SELECT status,count(*) FROM email_outbox GROUP BY status ORDER BY status').fetchall(),
        'alex_mail':conn.execute("""SELECT id,enabled,verification_status FROM channel_accounts
            WHERE address_normalized='alex@lanjingchemical.com'""").fetchall(),
    }


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--confirm',required=True)
    args=parser.parse_args()
    if args.confirm!='VERIFY IRIS INBOUND 4193':
        raise SystemExit('Explicit inbound-only confirmation required')
    evidence=ACT.check_bridge()
    if not keychain_exists():raise SystemExit('Iris independent Keychain record missing')
    folder=BASE/'backups'/('multi_sales_m6_28_iris_inbound_'+datetime.datetime.now().strftime('%Y%m%d_%H%M%S'))
    folder.mkdir(parents=True,mode=0o700,exist_ok=False)
    backup=folder/'lanjing_before_iris_inbound.db'
    with sqlite3.connect(DB.resolve().as_uri()+'?mode=ro',uri=True,timeout=20) as src,sqlite3.connect(backup) as dst:
        src.backup(dst)
        if dst.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
            raise RuntimeError('SQLite snapshot integrity check failed')
    with sqlite3.connect(DB,timeout=20) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA busy_timeout=10000')
        current=invariant(conn)
        with sqlite3.connect(backup) as old:
            if current!=invariant(old):
                raise RuntimeError('CRM data changed between snapshot and activation')
        conn.execute('BEGIN IMMEDIATE')
        try:
            evidence=ACT.check_bridge()
            result=ACT.activate(conn,credential_present=keychain_exists(),bridge_evidence=evidence)
            if invariant(conn)!=current:
                raise RuntimeError('Customer/owner/outbox or Alex mailbox changed')
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    print(json.dumps({'ok':True,'inbound_account_bound':True,'mailbox':ACT.EMAIL,
          'bridge':ACT.ENDPOINT,'outbound_enabled':False,
          'business_inbox_ingestion_started':False,'customer_count':current['customers'],
          'outbox_count':current['outbox'],'backup':str(backup),'status':result},
          ensure_ascii=False))


if __name__=='__main__':main()
