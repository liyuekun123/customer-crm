"""Zero-Provider-call recovery for past D15 research_first empty-body bugs.

Only the normal Lanjing Orchestrator maintenance transaction may apply this.
The historical Provider receipt is schema-checked and bound to the exact
CRM task/customer. A real decision to research changes the task to its
existing contact_research lane; no email draft, approval, schedule or SMTP.
"""
from __future__ import annotations
import json

import email_ai_provider as PROVIDER
import email_followup_service as FOLLOWUP
import notification_service as NS
import services as SV

VERSION='v3-completed-followup-research-recovery-v1'
RELEASE_VERSION=VERSION+'-obsolete-provider-hold'
_OLD_ERROR='Provider did not return draft body'


def reconcile(conn,*,apply=False,limit=4,receipt_fn=None):
    receipt_fn=receipt_fn or PROVIDER.load_completed_followup_decision_receipt
    # A past task could have been forced into needs_human by the FALSE
    # Provider-error retry path before the verified receipt restored its
    # correct research_first decision. Release ONLY this signed/audited
    # transition; leave all other human holds untouched.
    old_holds=conn.execute("""SELECT t.id FROM tasks t WHERE
        t.status='open' AND t.task_type='contact_research'
        AND t.processing_state='needs_human' AND t.claimed_by IS NULL
        AND t.worker_state='pending'
        AND EXISTS (SELECT 1 FROM change_log l WHERE l.entity='tasks'
            AND l.entity_id=t.id AND l.field=? AND
            l.actor='lanjing_followup_receipt_reconcile')
        AND NOT EXISTS (SELECT 1 FROM change_log l WHERE l.entity='tasks'
            AND l.entity_id=t.id AND l.field=?)
        ORDER BY t.id LIMIT ?""",(VERSION,RELEASE_VERSION,
                                max(1,min(int(limit),8)))).fetchall()
    released=[]
    if apply:
        from db import now_str
        for row in old_holds:
            tid=row['id']
            n=conn.execute("""UPDATE tasks SET processing_state='idle',
                next_worker_at=?,updated_at=? WHERE id=?
                AND task_type='contact_research' AND status='open'
                AND processing_state='needs_human' AND claimed_by IS NULL""",
                (now_str(),now_str(),tid)).rowcount
            if not n:continue
            SV.log_change(conn,'tasks',tid,'processing_state','needs_human','idle',
                actor='lanjing_followup_receipt_reconcile',
                reason='解除仅由旧 Provider 空正文误判产生的人工挂起；必须走正常联系人研究 Worker')
            SV.log_change(conn,'tasks',tid,RELEASE_VERSION,'false_provider_human_hold',
                'contact_research_pending',actor='lanjing_followup_receipt_reconcile',
                reason='已校验历史 research_first 回执的唯一任务，不批准/排程/发送')
            released.append(tid)
    rows=conn.execute("""SELECT g.task_id,g.customer_id,g.id generation_id,
        g.error,g.anchor_at,t.status,t.task_type,t.processing_state,
        t.is_send,t.claimed_by,t.note,t.due_date,t.next_worker_at
        FROM email_followup_generation g
        JOIN tasks t ON t.id=g.task_id AND t.customer_id=g.customer_id
        JOIN customers c ON c.id=t.customer_id
        WHERE g.status='failed' AND g.outbox_id IS NULL AND g.error=?
          AND t.status='open' AND t.task_type='no_reply_followup'
          AND t.processing_state IN ('idle','needs_human')
          AND t.claimed_by IS NULL AND t.is_send=1
          AND c.excluded=0 AND c.merged_into IS NULL
          AND g.anchor_at IS NOT NULL
          AND NOT EXISTS(SELECT 1 FROM change_log l
              WHERE l.entity='tasks' AND l.entity_id=t.id AND l.field=?)
        ORDER BY g.updated_at,g.task_id LIMIT ?""",
        (_OLD_ERROR,VERSION,max(1,min(int(limit),8)))).fetchall()
    accepted=[]; changed=[]
    for raw in rows:
        row=dict(raw);tid=row['task_id'];customer=row['customer_id']
        if not str(row.get('note') or '').count('【跟进Provider自动重试】'):
            continue
        if conn.execute("""SELECT 1 FROM email_outbox WHERE task_id=?
              AND status IN ('awaiting_approval','approved','scheduled',
                'sending','sent','sent_archive_failed') LIMIT 1""",
              (tid,)).fetchone():continue
        sent=conn.execute("""SELECT id,sent_at FROM email_outbox
          WHERE customer_id=? AND sent_at IS NOT NULL
             AND status IN ('sent','sent_archive_failed')
          ORDER BY sent_at DESC,id DESC LIMIT 1""",(customer,)).fetchone()
        if not sent or sent['sent_at']>str(row['anchor_at']):continue
        if conn.execute("""SELECT 1 FROM email_inbound WHERE customer_id=?
          AND received_at_bj>? LIMIT 1""",(customer,sent['sent_at'])).fetchone():
            continue
        if conn.execute("""SELECT 1 FROM email_bounces WHERE customer_id=?
          AND bounced_at>? LIMIT 1""",(customer,sent['sent_at'])).fetchone():
            continue
        audit=conn.execute("""SELECT receipt_id,status,customer_id,task_name
          FROM provider_call_audit WHERE crm_task_id=?
             AND task_name='generate_customer_followup_v1'
             AND status='completed' AND customer_id=?
             AND receipt_id IS NOT NULL
          ORDER BY started_at DESC LIMIT 3""",(tid,customer)).fetchall()
        if not audit:continue
        receipts=[]
        for a in audit:
            try:source=receipt_fn(str(a['receipt_id']))
            except Exception:break
            if not isinstance(source,dict):break
            if not (str(source.get('followup_decision') or '')=='research_first'
                    and str(source.get('decision_reason') or '').strip()
                    and not any(str(source.get(k) or '').strip() for k in
                        ('suggested_body','suggested_reply','reply_body','draft_body'))):
                break
            receipts.append(str(a['receipt_id']))
        if len(receipts)!=len(audit):continue
        candidate={'task_id':tid,'customer_id':customer,
            'generation_id':row['generation_id'],
            'verified_completed_receipt_ids':receipts,
            'latest_real_sent_id':sent['id']}
        accepted.append(candidate)
        if not apply:continue
        actual=conn.execute('SELECT * FROM tasks WHERE id=?',(tid,)).fetchone()
        if not actual or actual['processing_state'] not in ('idle','needs_human'):
            continue
        # The existing business lane is the only path to research-first.
        moved=FOLLOWUP._research_first_task(conn,dict(actual),
            'independently verified original completed Provider research_first',
            {'last_sent_id':sent['id'],'referral_sent_ids':[]})
        if not moved:continue
        SV.log_change(conn,'tasks',tid,VERSION,'provider_error_retries',
            'contact_research',actor='lanjing_followup_receipt_reconcile',
            reason=('已验证原始已完成 Provider 回执包含 research_first 和明确理由；'
                    '旧适配器误认为输出缺正文导致付费重试。仅恢复业务决策，不再生成/发送邮件。'),
            evidence={'generation_id':row['generation_id'],
                      'receipt_ids':receipts,'source_sent_id':sent['id'],
                      'new_provider_calls':0})
        NS.resolve_notification(conn,f'email-followup-ai:{tid}')
        changed.append(tid)
    return {'ok':True,'version':VERSION,'eligible':accepted,
            'corrected':changed,'old_holds_eligible':[r['id'] for r in old_holds],
            'obsolete_holds_released':released,
            'provider_calls':0,'sent':False,'approved':False}
