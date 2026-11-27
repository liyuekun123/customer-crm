"""AQ-04G: replace obsolete local 15:30 plans with earliest 09:00+ times.

Never schedule or send: only update three frozen unqueued CRM drafts and
approval hashes. Existing durable work, foreign customers, unexpected metadata,
or unrelated plans stop the entire transaction. Defaults to read-only dry run.
"""
from __future__ import annotations
import argparse,json,sqlite3,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT/'server'))
import aq04e_local_send_plan as PLAN
import email_outbox_service as EOS
import company_runtime_scope as CRS
import luoke_business_context as LBC
import services as SV
from db import now_str

LIVE=(ROOT/'server/data/lanjing_crm.db').resolve()
QA=(ROOT/'backups/aq04g_earliest_hours_20261023_103132/lanjing_qa.db').resolve()
OLD_POLICY='aq04f-client-business-hours-v1'
PILOT={
 'EML-0027':('PRO-0008','CUS-0289','CON-0082','泰国'),
 'EML-0028':('PRO-0020','CUS-0290','CON-0083','越南'),
 'EML-0029':('PRO-0026','CUS-0291','CON-0084','荷兰'),
}

def update(db_path,apply=False,ref=None):
    path=Path(db_path).resolve()
    if path not in (LIVE,QA) or CRS.active_company()!='LANJING' or LBC.PUBLIC_BRAND!='lanjing':
        raise ValueError('AQ-04G refuses non-Lanjing DB or runtime')
    db=sqlite3.connect(str(path),timeout=20)
    db.row_factory=sqlite3.Row
    try:
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        counts_before={t:db.execute('select count(*) from '+t).fetchone()[0] for t in ('customers','contacts','tasks','email_outbox','whatsapp_outbox')}
        result={}
        for mid,(cid,customer_id,contact_id,country) in PILOT.items():
            row=db.execute('select * from email_outbox where id=?',(mid,)).fetchone()
            customer=db.execute('select * from customers where id=?',(customer_id,)).fetchone()
            candidate=db.execute('select * from prospect_candidates where id=?',(cid,)).fetchone()
            if not row or not customer or not candidate:raise ValueError('missing frozen record '+mid)
            row=dict(row)
            if (row['customer_id']!=customer_id or row['contact_id']!=contact_id
                or candidate['crm_customer_id']!=customer_id or candidate['discovery_status']!='promoted_to_crm'
                or customer['country']!=country or customer['source_ref']!=cid):
                raise ValueError('identity mapping mismatch '+mid)
            meta=json.loads(row.get('ai_metadata_json') or '{}')
            if meta.get('aq04d_candidate_id')!=cid or meta.get('company_id')!='LANJING':
                raise ValueError('non AQ04 pilot metadata '+mid)
            if (row['status'] not in ('draft','awaiting_approval','approved')
                or row.get('sent_at') or row.get('scheduled_at') or row.get('crm_event_id')
                or row.get('smtp_message_id') or row.get('email_mcp_msgid')
                or row.get('send_at_utc')):
                raise ValueError('has dispatch/durable evidence or non-editable status '+mid)
            if row['content_hash']!=EOS.compute_content_hash(row):
                raise ValueError('content hash mismatch '+mid)
            if row['status']=='approved' and not EOS.approval_valid(row):
                raise ValueError('unverified previous approval '+mid)
            if meta.get('local_send_policy')==PLAN.POLICY:
                if not row.get('send_at_beijing') or not meta.get('planned_client_local'):
                    raise ValueError('new policy has incomplete plan '+mid)
                result[mid]={'status':'already_updated','send_at_beijing':row['send_at_beijing'],
                             'local_time':meta['planned_client_local']}
                continue
            if meta.get('local_send_policy')!=OLD_POLICY:
                raise ValueError('previous plan is not expected policy '+mid)
            if not row.get('send_at_beijing') or not meta.get('planned_client_local'):
                raise ValueError('missing old approved plan '+mid)
            old_zone=SV.tz_for(country,customer['tz'])
            if old_zone!=meta.get('local_timezone') or meta['planned_client_local'].split(' ')[1]!='15:30':
                raise ValueError('unexpected previous plan "+mid+"')
            # All three frozen rows are unsent. In the old policy, the exact
            # Beijing time must match its frozen 15:30 client-local metadata.
            if SV.local_of_bj(row['send_at_beijing'],old_zone)[:16]!=meta['planned_client_local']:
                raise ValueError('previous local/Beijing pair does not match '+mid)
            plan=PLAN.proposed(country,customer['tz'],ref=ref)
            prior=row['send_at_beijing']
            new_time=plan['send_at_beijing']
            previous_approved=row['status']=='approved'
            result[mid]={'status':'updated' if apply else 'would_update',
                         'old_send_at_beijing':prior,
                         'send_at_beijing':new_time,'local_time':plan['send_local'],
                         'tz':plan['tz'],'old_approval_invalidated':previous_approved}
            if not apply:continue
            after=dict(row,send_at_beijing=new_time)
            content_hash=EOS.compute_content_hash(after)
            meta.update({'local_send_policy':PLAN.POLICY,
                         'planned_client_local':plan['send_local'],
                         'local_timezone':plan['tz'],
                         'local_send_reason':plan['reason'],
                         'dispatch_authorized':False,
                         'replan_from_local_1530':prior})
            changed=db.execute('''UPDATE email_outbox
                                  SET send_at_beijing=?,content_hash=?,ai_metadata_json=?,
                                      status='awaiting_approval',approval_status='awaiting_approval',
                                      approved_content_hash=NULL,approved_at=NULL,approved_by=NULL,
                                      updated_at=?
                                  WHERE id=? AND content_hash=? AND send_at_beijing=? AND status=?''',
                               (new_time,content_hash,json.dumps(meta,ensure_ascii=False),
                                now_str(),mid,row['content_hash'],prior,row['status']))
            if changed.rowcount!=1:raise ValueError('concurrent change '+mid)
            SV.log_change(db,'email_outbox',mid,'send_at_beijing',prior,new_time,
                          reason='用户新规则：客户当地工作日09:00起就近发信，替代之前固定15:30；仅更新未排程草稿',actor='agent')
            if previous_approved:
                SV.log_change(db,'email_outbox',mid,'approval_status','approved','awaiting_approval',
                              reason='发送计划更改导致内容哈希改变，重新审批后方可排程',actor='system')
        counts_after={t:db.execute('select count(*) from '+t).fetchone()[0] for t in counts_before}
        if counts_after!=counts_before:raise ValueError('unexpected commercial record change')
        if apply:db.commit()
        else:db.rollback()
        return {'mode':'applied' if apply else 'dry-run','items':result,
                'commercial_counts_unchanged':True,'no_outbound':True,'no_scheduling':True}
    except Exception:
        db.rollback()
        raise
    finally:db.close()

if __name__=='__main__':
    a=argparse.ArgumentParser()
    a.add_argument('--database',default=str(LIVE))
    a.add_argument('--apply',action='store_true')
    opt=a.parse_args()
    print(json.dumps(update(opt.database,apply=opt.apply),ensure_ascii=False,indent=2))
