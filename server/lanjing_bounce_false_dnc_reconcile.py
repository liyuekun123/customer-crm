"""Audited, idempotent correction of DSN-only false permanent DNC.

Runs only through the normal Lanjing Orchestrator maintenance transaction.
Never sends, approves, schedules, changes a sent message or auto-verifies a
mailbox. A technical delivery failure stays visible and the mailbox must be
independently verified again before autonomous selection.
"""
from __future__ import annotations
import email_bounce_service as BOUNCE
import notification_service as NS
import services as SV
from db import now_str

VERSION='technical-bounce-dnc-reconcile-v1'


def reconcile(conn,*,apply=False,limit=80):
    rows=conn.execute("""SELECT b.*,c.id matched_contact_id,c.email_status,
        c.verify_result,c.is_do_not_send,c.verify_note,c.verified_at,c.is_primary
        FROM email_bounces b JOIN contacts c
         ON c.customer_id=b.customer_id AND lower(trim(c.email))=lower(trim(b.recipient))
        WHERE b.match_status IN ('applied','contact_only')
         AND c.email_status='bounce' AND c.verify_result='退信'
         AND c.is_do_not_send=1 ORDER BY b.bounced_at DESC,b.id
         LIMIT ?""",(max(1,min(int(limit),300)),)).fetchall()
    candidates=[];changed=[];seen=set()
    for raw in rows:
        row=dict(raw);cid=row['matched_contact_id'];bid=row['id']
        if cid in seen:continue
        seen.add(cid)
        if BOUNCE.proven_missing_mailbox(row):continue
        # Another confirmed nonexistent-address DSN still prohibits contact.
        all_dsns=conn.execute("""SELECT action,status_code,diagnostic
            FROM email_bounces WHERE customer_id=?
             AND lower(trim(recipient))=lower(trim(?))""",
            (row['customer_id'],row['recipient'])).fetchall()
        if any(BOUNCE.proven_missing_mailbox(dict(dsn)) for dsn in all_dsns):continue
        latest=conn.execute("""SELECT actor,old_value,new_value,changed_at
             FROM change_log WHERE entity='contacts' AND entity_id=?
               AND field='is_do_not_send' ORDER BY id DESC LIMIT 1""",
             (cid,)).fetchone()
        if (not latest or latest['actor']!='system' or
                str(latest['old_value']) not in ('0','False') or
                str(latest['new_value']) not in ('1','True')):
            # Respect any later manual DNC / opt-out or uncertain provenance.
            continue
        if conn.execute("""SELECT 1 FROM change_log WHERE entity='contacts'
              AND entity_id=? AND field=? LIMIT 1""",
              (cid,VERSION)).fetchone():continue
        item={'contact_id':cid,'bounce_id':bid,'customer_id':row['customer_id'],
              'classification':BOUNCE.classify_permanent_bounce(row)['classification'],
              'reason':'DSN final delivery failure does not prove mailbox absent'}
        candidates.append(item)
        if not apply:continue
        stamp=now_str()
        marker=('【投递异常复核】原 DSN '+bid+' 不证明邮箱不存在；解除误置的永久禁联。'
                '仍须核查服务器投递异常和邮箱本人身份，禁止自动发信。')
        old_note=str(row.get('verify_note') or '')
        new_note=old_note if marker in old_note else (old_note+'\n'+marker).strip()
        updated=conn.execute("""UPDATE contacts SET is_do_not_send=0,
             email_status='delivery_issue',verify_result='待核验',
             is_primary=0,verify_note=?,verified_at=?
             WHERE id=? AND is_do_not_send=1 AND email_status='bounce'
              AND verify_result='退信'""",(new_note,stamp,cid)).rowcount
        if not updated:continue
        for field,old,new in (
            ('is_do_not_send',1,0),('email_status',row['email_status'],'delivery_issue'),
            ('verify_result',row['verify_result'],'待核验'),
            ('is_primary',row['is_primary'],0),
            ('verify_note',old_note,new_note),('verified_at',row['verified_at'],stamp)):
            if old!=new:
                SV.log_change(conn,'contacts',cid,field,old,new,
                    reason=f'{VERSION}: {bid}；旧 DSN 未证实地址不存在',actor='lanjing_bounce_dnc_reconcile')
        SV.log_change(conn,'contacts',cid,VERSION,'permanent_dnc','reverification_hold',
            reason=f'{bid}；保留 DSN/原邮件及人工复核；严禁自动补发',
            actor='lanjing_bounce_dnc_reconcile')
        NS.upsert_notification(conn,dedupe_key='email-bounce:'+bid,
            kind='email_delivery_issue',severity='warning',
            title='退信归因修正：服务器投递异常，非邮箱不存在',
            body=(f'原始 DSN {bid} 仍保留；原邮件不可重发。'
                  '已解除误置的联系人永久禁联，但邮箱转为待核验，不可自动选为收件人。'),
            customer_id=row['customer_id'],outbox_id=row['outbox_id'],bounce_id=bid)
        changed.append(cid)
    return {'ok':True,'version':VERSION,'eligible':candidates,
            'corrected':changed,'sent':False,'approved':False}
