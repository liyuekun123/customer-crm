"""Independent Ed25519 trust pins for the new multi-account 4193 engine.

Do not replace the two old services' original trust file: both public keys
will rotate when the original per-account worker uses the CRM Vault root.
The new pins live at a separate, create-once path. They are never private
secrets, nor is a missing pin treated as permission for unsigned mail.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import multi_sales_mail_hub_m658 as HUB
import multi_sales_step3_imap_keys as KEYS
import multi_sales_imap_attestation_m710 as ATTEST

FILENAME='step5_imap_attestation_public_keys.json'
ACCOUNTS=frozenset(('alex@lanjingchemical.com','iris@lanjingchemical.com'))


class Stage5PinDenied(ValueError):pass


def expected(database:Path):
    import database_access as DB_ACCESS
    with closing(DB_ACCESS.open_readonly(Path(database).resolve(),timeout=5,rows=True)) as conn:
        conn.row_factory=sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        rows=conn.execute('''SELECT a.id,a.address_normalized,b.user_id
            FROM channel_accounts a
            JOIN user_channel_bindings b ON a.id=b.account_id
            JOIN crm_users u ON u.id=b.user_id
            WHERE a.company_id='LANJING' AND a.channel='email'
              AND a.address_normalized IN ('alex@lanjingchemical.com',
                                           'iris@lanjingchemical.com')
              AND a.verification_status='verified' AND b.active=1
              AND b.permission='owner' AND u.status='active' ''').fetchall()
        if (len(rows)!=2 or
                {r['address_normalized'] for r in rows}!=ACCOUNTS):
            raise Stage5PinDenied('Two unique verified accounts required')
        pins={}
        for row in rows:
            try:HUB._mailbox(conn,row['user_id'],row['id'])
            except (HUB.MailHubRegistryError,HUB.MailHubAuthError) as exc:
                raise Stage5PinDenied('Mailbox ownership changed') from exc
            pins[row['id']]=KEYS.public_key(
                row['id'],row['user_id'],row['address_normalized'])
        return {'version':ATTEST.VERSION,'accounts':pins,
                'required_accounts':sorted(pins)}


def verify(database:Path,runtime:Path):
    path=Path(runtime)/FILENAME
    if path.is_symlink() or not path.is_file():return False
    try:
        data=json.loads(path.read_text(encoding='utf-8'))
        if data!=expected(database):return False
        for account in data['accounts']:
            if (ATTEST.load_pin(path,account)!=data['accounts'][account]
                    or not ATTEST.signing_required(path,account)):
                return False
        return True
    except (ValueError,OSError,sqlite3.Error,ATTEST.AttestationError):
        return False
    except Exception as exc:
        import database_access as DB_ACCESS
        if isinstance(exc, DB_ACCESS.DBError):
            return False
        raise


def install(database:Path,runtime:Path,*,backup_decision:str,
            operator_authorized:bool=False):
    if backup_decision not in ('yes','no') or not operator_authorized:
        raise Stage5PinDenied('Owner backup decision and operator approval required')
    runtime=Path(runtime).resolve()
    if os.environ.get('CRM_TEST_MODE')=='1':
        raise Stage5PinDenied('Live trust installation refused in test mode')
    if runtime.is_symlink() or stat.S_IMODE(runtime.stat().st_mode)&0o077:
        raise Stage5PinDenied('Private runtime directory required')
    path=runtime/FILENAME
    if path.is_symlink() or path.exists():
        raise Stage5PinDenied('Existing pin policy cannot be overwritten')
    raw=json.dumps(expected(database),sort_keys=True,
                   separators=(',',':')).encode()
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|
               getattr(os,'O_NOFOLLOW',0),0o600)
    try:
        if os.write(fd,raw)!=len(raw):
            raise Stage5PinDenied('Incomplete pin write')
        os.fsync(fd)
    finally:os.close(fd)
    if not verify(database,runtime):
        raise Stage5PinDenied('Account pins changed during installation')
    return {'ok':True,'new_pin_policy_installed':True,
            'old_pin_policy_unchanged':True,'smtp_sent':0,'crm_written':0}
