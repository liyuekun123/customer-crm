"""Unified 4193 CRM business closure over the ORIGINAL Lanjing tables.

No new customer or email business schema. The existing account-verified
inbound pipeline owns matching/contacts, events, bounce and task invalidation;
the existing personal AI, original draft approval and personal result writer
own their respective transitions. This module provides a bounded owner-only
account worklist and an optional analysis-only worker handoff AFTER commit.

Neither function can approve, schedule, send mail or change a follow-up.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from fastapi import HTTPException

import multi_sales_mail_hub_m658 as HUB
import multi_sales_original_reply_review_m702 as REVIEW
from db import now_str

AI_ENV='LANJING_4193_STEP4_AUTO_REPLY_ANALYSIS_ENABLED'


def _owner(conn:sqlite3.Connection,actor:str,account:str):
    try:return HUB._mailbox(conn,actor,account)
    except (HUB.MailHubRegistryError,HUB.MailHubAuthError) as exc:
        raise HTTPException(403,'当前员工无权访问此独立邮箱') from exc


def worklist(conn:sqlite3.Connection,actor:str,account:str,*,limit:int=40):
    """Original CRM source IDs; never leak a colleague's subject or email."""
    owner=_owner(conn,actor,account)
    if not isinstance(limit,int) or not 1<=limit<=100:
        raise HTTPException(422,'Limit must be 1..100')
    # The frozen mailbox attribution AND the present customer owner are
    # required; mailbox ownership alone is insufficient for shared records.
    inbox=[dict(r) for r in conn.execute('''
       SELECT i.id,i.kind,i.customer_id,i.contact_id,i.event_id,
         i.from_addr,i.subject,i.match_status,i.received_at_bj,
         i.ai_ignored_at,i.body_truncated,c.name customer_name,
         a.status analysis_status,a.reply_outbox_id draft_id
       FROM email_inbound i JOIN customers c ON c.id=i.customer_id
       LEFT JOIN email_reply_analysis a ON a.id=(
         SELECT x.id FROM email_reply_analysis x WHERE x.inbound_id=i.id
         ORDER BY x.created_at DESC,x.id DESC LIMIT 1)
       WHERE i.mailbox_account_id=? AND c.owner_user_id=?
         AND c.excluded=0 AND c.merged_into IS NULL
       ORDER BY COALESCE(i.received_at_bj,i.created_at) DESC,i.id DESC
       LIMIT ?''',(account,actor,limit))]
    for row in inbox:
        row['requires_reply_review']=bool(row['kind']=='reply'
            and row['match_status']=='applied' and not row['ai_ignored_at']
            and not row['body_truncated'] and not row['draft_id'])
    drafts=[dict(r) for r in conn.execute('''
       SELECT e.id,e.customer_id,e.contact_id,e.task_id,e.status,
         e.approval_status,e.content_hash,e.approved_content_hash,
         e.send_at_beijing,e.reply_to_inbound_id,c.name customer_name
       FROM email_outbox e JOIN customers c ON c.id=e.customer_id
       WHERE e.mailbox_account_id=? AND e.sales_owner_user_id=?
         AND c.owner_user_id=? AND c.excluded=0
         AND c.merged_into IS NULL
       ORDER BY e.updated_at DESC,e.id DESC LIMIT ?''',
        (account,actor,actor,limit))]
    for row in drafts:
        row['approved_immutable']=bool(row['status'] in ('approved','scheduled')
            and row['approval_status']=='approved'
            and row['content_hash'] and
            row['content_hash']==row['approved_content_hash'])
    customer_ids=sorted(set(r['customer_id'] for r in (*inbox,*drafts)))
    # Customer-level tasks are *not* physical-mailbox-private. Include only
    # tasks for customers visible above and keep the attribution explicit.
    tasks=[]
    if customer_ids:
        marks=','.join('?' for _ in customer_ids)
        tasks=[dict(r) for r in conn.execute('''
          SELECT t.id,t.customer_id,t.action,t.due_date,t.status,t.kind,
            t.priority,t.assigned_user_id
          FROM tasks t JOIN customers c ON c.id=t.customer_id
          WHERE c.owner_user_id=? AND t.customer_id IN ('''+marks+''')
            AND (t.assigned_user_id IS NULL OR t.assigned_user_id=?)
          ORDER BY CASE WHEN t.status='open' THEN 0 ELSE 1 END,
            t.due_date ASC,t.id DESC LIMIT ?''',
          (actor,*customer_ids,actor,limit))]
    return {'ok':True,'account_id':account,'mailbox_id':owner['email'],
      'owner_user_id':actor,'scope':'own_physical_mail_and_owned_customers',
      'inbound':inbox,'outbox':drafts,'customer_tasks':tasks,
      'counts':{'inbound':len(inbox),'outbox':len(drafts),
                'customer_tasks':len(tasks),
                'reply_review':sum(x['requires_reply_review'] for x in inbox),
                'awaiting_approval':sum(x['approval_status']=='awaiting_approval'
                    for x in drafts)},
      'customer_tasks_scope':'customer_not_private_mailbox',
      'sent':False,'read_only':True}


def analyze_account_pending(conn_factory,actor:str,account:str,*,limit:int=3):
    """Optional AI preparation only; never approve/send or cross accounts.

    Called AFTER the inbound cursor/effects have committed. Each analysis
    must pass the original per-inbound verified To/CC + reply-review guard.
    Errors do not roll back mail receipts and cannot auto-send anything.
    """
    if os.environ.get(AI_ENV)!='1':
        return {'ok':False,'status':'analysis_not_commissioned',
                'checked':0,'drafts_created':0,'email_sent':False}
    if not isinstance(limit,int) or not 1<=limit<=5:
        raise ValueError('Bounded AI analysis limit required')
    conn=conn_factory()
    try:
        _owner(conn,actor,account)
        db_file=next((r[2] for r in conn.execute('PRAGMA database_list')
                      if r[1]=='main'),None)
        if not db_file or not Path(db_file).is_file():
            raise ValueError('AI handoff requires a physical CRM database')
        candidates=[r[0] for r in conn.execute('''
          SELECT i.id FROM email_inbound i
          JOIN customers c ON c.id=i.customer_id
          LEFT JOIN email_reply_analysis a ON a.id=(
            SELECT x.id FROM email_reply_analysis x WHERE x.inbound_id=i.id
            ORDER BY x.created_at DESC,x.id DESC LIMIT 1)
          WHERE i.mailbox_account_id=? AND c.owner_user_id=?
            AND c.excluded=0 AND c.merged_into IS NULL
            AND i.kind='reply' AND i.match_status='applied'
            AND i.ai_ignored_at IS NULL AND i.body_truncated=0
            AND (a.id IS NULL OR (a.status='failed' AND
                 (a.next_retry_at IS NULL OR a.next_retry_at<=?)))
          ORDER BY COALESCE(i.received_at_bj,i.created_at) DESC,i.id DESC
          LIMIT ?''',(account,actor,now_str(),limit*4))]
    finally:conn.close()
    checked=0;analyzed=0;drafts=0;skipped=0
    for inbound_id in candidates:
        if checked>=limit:break
        verify=conn_factory()
        try:
            _owner(verify,actor,account)
            inbound=verify.execute('''SELECT i.id FROM email_inbound i
              JOIN customers c ON c.id=i.customer_id WHERE i.id=?
                AND i.mailbox_account_id=? AND c.owner_user_id=?''',
                (inbound_id,account,actor)).fetchone()
            if not inbound:skipped+=1;continue
            try:REVIEW._ai_inbound(verify,actor,inbound_id)
            except (HTTPException,sqlite3.Error):skipped+=1;continue
        finally:verify.close()
        checked+=1
        try:
            result=REVIEW.analyze_personal_inbound(
                db_file,actor,inbound_id,REVIEW.AnalyzeIn(create_draft=True),
                background=True)
            analyzed+=1
            if (result.get('analysis') or {}).get('created_draft'):
                drafts+=1
        except (HTTPException,sqlite3.Error,ValueError):
            skipped+=1
    return {'ok':True,'account_id':account,'checked':checked,
            'analyzed':analyzed,'drafts_created':drafts,'skipped':skipped,
            'approval_required':True,'email_sent':False}
