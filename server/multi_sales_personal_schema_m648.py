"""M6-48 personal-mail schema preflight and explicit FICTIONAL DB rehearsal.

Never upgrades the running CRM or silently creates production tables.
Install is guarded by the M6-44 fixture-only assertion; inspect can run in
the official production CRM connection in read-only mode.
"""
from __future__ import annotations

import sqlite3

import multi_sales_attachment_receipt_m643 as ATTACHMENT
import multi_sales_personal_handoff_m645 as HANDOFF
import multi_sales_personal_lifecycle_m644 as BASE


REQUIRED={
    'personal_email_attachment_receipts': frozenset((
       'email_id','mailbox_account_id','sales_owner_user_id',
       'approved_by_user_id','approved_content_hash','approval_timestamp',
       'manifest_json','manifest_hash')),
    'personal_email_handoff_intents': frozenset((
       'email_id','sales_owner_user_id','mailbox_account_id',
       'approved_content_hash','send_at_beijing','state','remote_msgid',
       'created_at','changed_at')),
}


class MigrationCheckError(RuntimeError):
    pass


def inspect(conn:sqlite3.Connection)->dict:
    """No SQL writes, auto-repair or emails; suitable for formal DB audits."""
    report={}
    for name,columns in REQUIRED.items():
        found={item[1] for item in conn.execute('PRAGMA table_info('+name+')')}
        missing=sorted(columns-found)
        count=None
        if found:
            count=conn.execute('SELECT COUNT(*) FROM '+name).fetchone()[0]
        report[name]={'present':bool(found),'missing_columns':missing,
                      'row_count':count,'schema_valid':bool(found) and not missing}
    return {'all_present_and_valid':all(v['schema_valid'] for v in report.values()),
            'tables':report,'writes':False}


def install_in_synthetic_db(conn:sqlite3.Connection):
    BASE._assert_isolated_fixture(conn)
    if conn.in_transaction:
        raise MigrationCheckError('Migration requires exclusive transaction ownership')
    conn.execute('BEGIN IMMEDIATE')
    try:
        conn.execute(ATTACHMENT.SCHEMA)
        conn.execute(HANDOFF.SCHEMA)
        outcome=inspect(conn)
        if not outcome['all_present_and_valid']:
            raise MigrationCheckError('Required personal-mail migration columns missing')
        conn.commit()
        return outcome
    except BaseException:
        conn.rollback()
        raise
