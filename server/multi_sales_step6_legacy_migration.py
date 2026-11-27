"""One-shot explicit handover of OLD scheduled CRM approvals to 4193 review.

The old 4192 generic approvals are NOT proof of personal 4193 employee
approval.  This operation retains the exact original content and clock, moves
both drafts to the existing CRM awaiting_approval workflow, and retires their
old SMTP queue entries with immutable original identifiers recorded in a
private 4193 migration ledger. The new engine must not send either draft
until the actual owner explicitly approves it through native CRM.

Requires the CRM and both old launchd writers stopped. No network, SMTP,
keychain write, prospect research, or new customer content.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import email_outbox_service as EOS
import multi_sales_step5_writer_stop as STOP

EXPECTED=frozenset(('EML-0366','EML-0367'))


class MigrationDenied(ValueError):pass


def _ro(path):
    p=Path(path).resolve()
    if not p.is_file() or Path(path).is_symlink():
        raise MigrationDenied('Immutable source database unavailable')
    c=sqlite3.connect(p.as_uri()+'?mode=ro',uri=True,timeout=8)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA query_only=ON')
    return c


def _list(raw):
    try:r=json.loads(raw or '[]')
    except (TypeError,ValueError):raise MigrationDenied('Corrupt legacy list')
    if not isinstance(r,list):raise MigrationDenied('Legacy list must be an array')
    return r


def plan(db:Path,old_queue:Path,*,now=None,expected=EXPECTED):
    when=now or datetime.now(ZoneInfo('Asia/Shanghai'))
    if when.tzinfo is None:raise MigrationDenied('Cutover clock must be timezone-aware')
    with closing(_ro(db)) as crm,closing(_ro(old_queue)) as legacy:
        queued=[dict(r) for r in legacy.execute('''SELECT * FROM outbox
           WHERE status IN ('pending','scheduled','sending','delivery_unknown')
           ORDER BY external_id''')]
        if {r['external_id'] for r in queued}!=set(expected):
            raise MigrationDenied('Legacy active queue diverged from explicitly authorized IDs')
        if len(queued)!=len(expected):
            raise MigrationDenied('Legacy queue contains duplicates or missing scheduled entries')
        candidates=[]
        for old in queued:
            email_id=old['external_id']
            approved=[dict(r) for r in crm.execute(
                'SELECT * FROM email_outbox WHERE id=?',(email_id,))]
            if len(approved)!=1:raise MigrationDenied('No unique matching CRM approved draft')
            e=approved[0]
            if (old['status']!='pending' or old['mode']!='scheduled'
                    or old['smtp_status'] is not None
                    or old['smtp_message_id'] is not None
                    or old['sent_at'] is not None
                    or old['last_attempt_at'] is not None
                    or int(old['retry_count'] or 0)!=0):
                raise MigrationDenied('Original SMTP queue already attempted or unknown')
            if (e['status']!='scheduled' or e['approval_status']!='approved'
                    or e['approved_by']!='user' or not e['approved_at']
                    or e['approved_by_user_id'] is not None
                    or e['mailbox_account_id'] is not None
                    or e['sales_owner_user_id'] is not None
                    or e['smtp_message_id'] is not None
                    or e['sent_at'] is not None
                    or e['review_held_at'] is not None):
                raise MigrationDenied('CRM schedule is not exactly an unsent legacy approval')
            digest=EOS.compute_content_hash(e)
            if (digest!=old['request_hash'] or digest!=e['content_hash']
                    or digest!=e['approved_content_hash']
                    or old['msgid']!=e['email_mcp_msgid']
                    or old['send_at_cst'][:16]!=e['send_at_beijing'][:16]):
                raise MigrationDenied('Approval hash, legacy receipt or clock changed')
            for source,target in (
                ('to_addr','to_addr'),('subject','subject'),('cc','cc'),
                ('body','body_text'),('html','body_html'),
                ('in_reply_to','in_reply_to')):
                if (old[source] or '')!=(e[target] or ''):
                    raise MigrationDenied('Old SMTP content differs from approved CRM')
            if (_list(old['attachments'])!=_list(e['attachments_json'])
                    or _list(old['references_json'])!=_list(e['references_json'])):
                raise MigrationDenied('Old SMTP attachments or threading differ from CRM')
            schedule=datetime.fromisoformat(
                e['send_at_beijing'].replace('T',' ')).replace(
                    tzinfo=ZoneInfo('Asia/Shanghai'))
            if schedule<=when:
                raise MigrationDenied('Cannot migrate an overdue send or alter the due clock')
            candidates.append({'email_id':email_id,'old_msgid':old['msgid'],
                 'request_hash':digest,'send_at_cst':e['send_at_beijing'],
                 'source_status':'pending','new_status':'awaiting_approval'})
    return candidates


def transfer(db:Path,old_queue:Path,*,operator_authorized=False,
             backup_verified=False,expected=EXPECTED):
    if not operator_authorized or not backup_verified:
        raise MigrationDenied('Owner-approved verified backup and migration scope required')
    if not STOP.host_stop_verified():
        raise MigrationDenied('Legacy writers must be disabled and both ports unbound')
    if os.environ.get('CRM_TEST_MODE')=='1':
        raise MigrationDenied('Production migration denied in test mode')
    items=plan(db,old_queue,expected=expected)
    # Only old queue is retired first. If the second transaction ever fails,
    # old sender remains disabled and an operator must reconcile. Never try
    # to revive old writers or automatically reapprove content.
    with closing(sqlite3.connect(Path(old_queue).resolve().as_uri()+'?mode=rw',
                                 uri=True,timeout=10)) as old:
        old.execute('BEGIN IMMEDIATE')
        for item in items:
            count=old.execute('''UPDATE outbox SET
              status='cancelled',error='step6 migrated to 4193 awaiting owner reapproval',
              next_attempt_at=NULL WHERE external_id=? AND msgid=?
              AND request_hash=? AND status='pending'
              AND smtp_status IS NULL AND smtp_message_id IS NULL
              AND sent_at IS NULL AND last_attempt_at IS NULL
              AND COALESCE(retry_count,0)=0''',
              (item['email_id'],item['old_msgid'],item['request_hash'])).rowcount
            if count!=1:raise MigrationDenied('Changed legacy job before cancellation')
        old.commit()
    changed_at=datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')
    with closing(sqlite3.connect(Path(db).resolve().as_uri()+'?mode=rw',
                                 uri=True,timeout=10)) as crm:
        crm.row_factory=sqlite3.Row
        crm.execute('BEGIN IMMEDIATE')
        for item in items:
            row=crm.execute('SELECT * FROM email_outbox WHERE id=?',
                            (item['email_id'],)).fetchone()
            if not row:raise MigrationDenied('CRM legacy source missing during transfer')
            try:metadata=json.loads(row['ai_metadata_json'] or '{}')
            except (TypeError,ValueError):raise MigrationDenied('Source AI audit invalid')
            if not isinstance(metadata,dict):raise MigrationDenied('AI audit must be a map')
            if 'step6_migrated_legacy' in metadata:
                raise MigrationDenied('Already migrated legacy schedule')
            metadata['step6_migrated_legacy']={
                 'at_beijing':changed_at,
                 'old_queue_status':'cancelled',
                 'original_mail_msgid':item['old_msgid'],
                 'approved_content_hash':item['request_hash'],
                 'original_send_at_beijing':item['send_at_cst'],
                 'release':'requires fresh employee personal approval',
                 'transport':'http://127.0.0.1:4193'}
            # In the new personal-account regime sender and signature are
            # part of the content hash. Freeze a NEW unapproved digest;
            # never carry the old generic approval digest into personal SMTP.
            next_row=dict(row)
            next_row.update({'mailbox_account_id':'mail_alex_lanjing',
                             'sales_owner_user_id':'usr_alex'})
            unapproved_hash=EOS.compute_content_hash(next_row)
            count=crm.execute('''UPDATE email_outbox SET
              status='awaiting_approval',approval_status='awaiting_approval',
              mailbox_account_id='mail_alex_lanjing',
              sales_owner_user_id='usr_alex',
              email_mcp_msgid=NULL,needs_attention=1,
              content_hash=?,approved_content_hash=NULL,
              approved_by=NULL,approved_by_user_id=NULL,approved_at=NULL,
              scheduled_at=NULL,
              ai_metadata_json=?,updated_at=?
              WHERE id=? AND status='scheduled' AND approval_status='approved'
                AND mailbox_account_id IS NULL AND sales_owner_user_id IS NULL
                AND email_mcp_msgid=? AND content_hash=?
                AND approved_content_hash=? AND send_at_beijing=?''',
              (unapproved_hash,json.dumps(metadata,ensure_ascii=False),
               changed_at,item['email_id'],
               item['old_msgid'],item['request_hash'],item['request_hash'],
               item['send_at_cst'])).rowcount
            if count!=1:raise MigrationDenied('CRM approval changed during migration')
        crm.commit()
    return {'ok':True,'migrated':len(items),
            'email_ids':[x['email_id'] for x in items],
            'original_clocks_unchanged':True,
            'new_4193_personal_approval_required':True,
            'smtp_sent':0,'old_queue_status':'cancelled',
            'crm_status':'awaiting_approval','jobs_automatically_sent':False}


def register_holds(db:Path,old_queue:Path,new_queue:Path,*,expected=EXPECTED):
    """Audit migrated jobs in Alex's private 4193 queue, dispatch still OFF.

    The normal outbox table remains empty. Following owner approval the
    CRM's established employee handoff produces a new, signed scheduled job.
    """
    import multi_sales_mail_hub_m658 as HUB
    import multi_sales_mail_hub_runtime_m659 as RUNTIME
    import multi_sales_employee_transport_protocol as CONTROL
    import multi_sales_employee_queue_v2 as QUEUE
    if not STOP.old_services_remain_disabled():
        raise MigrationDenied('Legacy writers re-enabled before migration evidence')
    source=HUB.inspect_readonly(db,'usr_alex','mail_alex_lanjing')
    spec=RUNTIME.spec_for(source,Path(new_queue).resolve().parents[2])
    if Path(new_queue).resolve()!=spec.queue_path.resolve():
        raise MigrationDenied('Migration ledger is not Alex owned 4193 queue')
    identity=CONTROL.Identity('usr_alex','mail_alex_lanjing',
                             'alex@lanjingchemical.com','http://127.0.0.1:4193')
    if QUEUE.inspect(identity,new_queue)['queue_counts']:
        raise MigrationDenied('Destination outbox must remain empty at cutover')
    items=[]
    with closing(_ro(db)) as crm,closing(_ro(old_queue)) as legacy:
        for eid in sorted(expected):
            rows=[dict(x) for x in crm.execute(
                'SELECT * FROM email_outbox WHERE id=?',(eid,))]
            old=[dict(x) for x in legacy.execute(
                'SELECT * FROM outbox WHERE external_id=?',(eid,))]
            if len(rows)!=1 or len(old)!=1:
                raise MigrationDenied('Migrated CRM/legacy source absent')
            row=rows[0];q=old[0]
            audit=json.loads(row['ai_metadata_json'] or '{}').get(
                 'step6_migrated_legacy')
            if (not isinstance(audit,dict)
                or row['status']!='awaiting_approval'
                or row['approval_status']!='awaiting_approval'
                or row['mailbox_account_id']!='mail_alex_lanjing'
                or row['sales_owner_user_id']!='usr_alex'
                or row['email_mcp_msgid'] is not None
                or q['status']!='cancelled'
                or q['smtp_message_id'] is not None
                or q['smtp_status'] is not None
                or audit['old_queue_status']!='cancelled'
                or q['msgid']!=audit['original_mail_msgid']
                or q['request_hash']!=audit['approved_content_hash']
                or row['send_at_beijing']!=audit['original_send_at_beijing']):
                raise MigrationDenied('Migration approval/revocation audit inconsistent')
            if EOS.compute_content_hash(row)!=row['content_hash']:
                raise MigrationDenied('Unapproved new personal-content hash drift')
            items.append((eid,q['msgid'],q['request_hash'],
                          row['send_at_beijing'],
                          'awaiting_approval'))
    with closing(sqlite3.connect(Path(new_queue).resolve().as_uri()+'?mode=rw',
                                 uri=True,timeout=8)) as dest:
        dest.execute('BEGIN IMMEDIATE')
        dest.execute('''CREATE TABLE IF NOT EXISTS step6_legacy_migration_holds(
          email_id TEXT PRIMARY KEY,
          legacy_msgid TEXT NOT NULL UNIQUE,
          legacy_approved_hash TEXT NOT NULL,
          original_send_at_beijing TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status='awaiting_approval'))''')
        for item in items:
            dest.execute('''INSERT INTO step6_legacy_migration_holds
              (email_id,legacy_msgid,legacy_approved_hash,
               original_send_at_beijing,status) VALUES(?,?,?,?,?)''',item)
        dest.commit()
    return {'ok':True,'held_schedules':len(items),
            'recipient_original_send_clock_preserved':True,
            'new_4193_outbox_auto_queued':0,
            'new_owner_approval_needed':True,'smtp_sent':0}
