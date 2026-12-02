"""Owner-scoped, human-confirmed Prospect V2 contact -> approval-only draft.

No prospect discovery, contact lookup, approval, schedule or SMTP happens here.
The source contact review must already be completed by a human, and the
official-source mailbox must pass independent CRM sender/contact guards.
"""
from __future__ import annotations

import json
import os
import datetime as dt

import agent_work_service as AWS
import company_runtime_scope as SCOPE
import email_ai_provider as AIP
import email_outbox_service as EOS
import lanjing_initial_outreach_service as FIRST
import lanjing_verified_research_outreach_service as LEGACY
import prospect_research_ledger_v2 as LEDGER
import prospect_research_next_action_v2 as NEXT
import prospect_research_v2_worker as BUSINESS
import lanjing_contact_priority as PURPOSE
import prospect_first_touch_v3 as FT
import sqlite_connection_policy as SQLITE
from mailbox_health_scope import ScopeRevoked
from db import IdGen, get_conn, now_str

VERSION = 'prospect-human-approved-first-touch-v2'
REVIEW_TASK_TYPE = 'human_review'


def quarantine_stale(conn, *, older_than_minutes: int = 20) -> dict:
    """A lost Provider result is uncertain; never repeat the billable call."""
    cutoff=(dt.datetime.fromisoformat(now_str())-
            dt.timedelta(minutes=max(10,older_than_minutes))).strftime(
                '%Y-%m-%d %H:%M:%S')
    rows=conn.execute(
        """SELECT id FROM tasks WHERE task_type='first_touch'
             AND processing_state='prospect_draft_running'
             AND status='open' AND COALESCE(note,'') NOT LIKE 'agent_source=prospect:%:initial' || char(10) || '%' AND updated_at<? LIMIT 15""",(cutoff,)).fetchall()
    for row in rows:
        conn.execute(
            """UPDATE tasks SET processing_state='needs_human',
                 note=?,updated_at=? WHERE id=?
                 AND processing_state='prospect_draft_running'""",
            (json.dumps({'version':VERSION,
                         'blocked':'provider_result_uncertain_after_timeout',
                         'auto_retry':False,'approved':False,'sent':False},
                        ensure_ascii=False),now_str(),row['id']))
    return {'quarantined':len(rows),'auto_retry':False}


def _quota_resume_task(conn,cid,review_id):
    tasks=FT.tasks(conn,cid)
    if not tasks:return None
    if len(tasks)!=1:return False
    task=tasks[0]
    if task["status"]!="open" or task["processing_state"]!="prospect_quota_wait" or task.get("source_task_id")!=review_id:return False
    try:note=json.loads(task["note"] or "{}")
    except (ValueError,TypeError):return False
    if note.get("version")!=VERSION or note.get("blocked")!="provider_quota_wait" or not note.get("contact_id"):return False
    return task


def preview(conn, *, owner_user_id: str, limit: int = 3) -> dict:
    """No AI calls and no database writes; reject uncertain contact identity."""
    if not owner_user_id or not BUSINESS._enabled():
        return {'enabled': False, 'eligible': 0, 'items': []}
    cohort = BUSINESS._cohort_ids() if not BUSINESS._expanded_approved() else ()
    if not cohort and not BUSINESS._expanded_approved():
        return {'enabled': False, 'eligible': 0, 'items': []}
    cohort_sql = (' AND c.id IN ('+','.join('?' for _ in cohort)+')'
                  if cohort else '')
    rows=conn.execute(
        """SELECT r.id review_id,r.customer_id,ct.id contact_task_id,r.note review_note
           FROM tasks r JOIN tasks ct ON ct.id=r.source_task_id
           JOIN customers c ON c.id=r.customer_id
           WHERE r.task_type=? AND r.status='done'
             AND ct.task_type=? AND ct.customer_id=r.customer_id
             AND ct.status='done' AND ct.processing_state='contact_review'
             AND c.owner_user_id=? AND c.source_primary='Prospect Discovery'
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND NOT EXISTS(SELECT 1 FROM tasks t
               WHERE t.source_task_id=r.id AND t.task_type='first_touch'
                 AND NOT (t.status='open' AND t.processing_state='prospect_quota_wait'))
             AND NOT EXISTS(SELECT 1 FROM email_outbox e WHERE e.customer_id=c.id)
           """+cohort_sql+""" ORDER BY r.updated_at,r.id LIMIT 30""",
        (REVIEW_TASK_TYPE,NEXT.CONTACT_TASK_TYPE,owner_user_id,*cohort),
    ).fetchall()
    selected=[]; seen=set()
    for row in rows:
        if row['customer_id'] in seen or FT.communication(conn,row['customer_id']) or FT.outboxes(conn,row['customer_id']):continue
        waiting=_quota_resume_task(conn,row['customer_id'],row['review_id'])
        if waiting is False:continue
        if not FT.CLS.automatic_outreach_guard(conn,row['customer_id'])['allowed']:continue
        customer_row=conn.execute('SELECT * FROM customers WHERE id=?',
                                  (row['customer_id'],)).fetchone()
        customer=dict(customer_row)
        # Require exact original-source contact URL, positive MX, and
        # verifiable same-company domain. Generic imported emails are not
        # silently upgraded to verified procurement relationships.
        contacts=conn.execute(
            """SELECT * FROM contacts WHERE customer_id=?
                 AND verify_result='通过' AND email_mx=1
                 AND verified_at IS NOT NULL AND is_do_not_send=0
                 AND email IS NOT NULL AND trim(email)<>'' ORDER BY id""",
            (row['customer_id'],),
        ).fetchall()
        try: review_note=json.loads(row["review_note"] or "{}")
        except (ValueError,TypeError): review_note={}
        bound=review_note.get("candidate_contact_ids") if isinstance(review_note,dict) else None
        for raw in sorted((dict(x) for x in contacts),key=PURPOSE.priority):
            if bound is not None and raw["id"] not in bound:continue
            if waiting and raw["id"]!=json.loads(waiting["note"])["contact_id"]:continue
            contact=raw
            if not PURPOSE.cold_referral_eligible(contact):continue
            import prospect_procurement_first_v3 as PROCUREMENT_STAGE
            if not PROCUREMENT_STAGE.admission(conn,row["customer_id"],contact)["allowed"]:continue
            if not (LEGACY._source_kind(contact)=='verified_official'
                    and LEGACY._source_valid(contact,customer)
                    and FIRST._EMAIL.fullmatch(
                        str(contact.get('email') or '').strip())):
                continue
            selected.append({'review_id':row['review_id'],
                             'customer_id':row['customer_id'],
                             'contact_id':contact['id'],
                             **({'resume_task_id':waiting['id']} if waiting else {})})
            seen.add(row['customer_id'])
            break
        if len(selected)>=max(0,min(limit,3)):
            break
    return {'enabled':True,'eligible':len(selected),
            'items':selected,'send_capable':False}


def run_batch(*, owner_user_id: str, limit: int = 1, copy_fn=None, mailbox_scope=None) -> dict:
    """Prepare at most one audited draft. Never bypass signed owner review."""
    if SCOPE.active_company()!='LANJING' or not BUSINESS._enabled():
        return {'enabled':False,'processed':0,'reason':'canary_disabled'}
    if not owner_user_id:
        raise ValueError('owner required')
    if copy_fn is None and AIP.quota_wait_state("generate_initial_outreach_v1"):
        return {'enabled':True,'processed':0,'reason':'provider_quota_wait','items':[],'approved':False,'sent':False}
    conn=get_conn()
    output=[]
    try:
        FIRST._scope(conn)
        for item in preview(conn,owner_user_id=owner_user_id,
                            limit=max(0,min(limit,1)))['items']:
            customer=dict(conn.execute('SELECT * FROM customers WHERE id=?',
                                       (item['customer_id'],)).fetchone())
            contact=dict(conn.execute('SELECT * FROM contacts WHERE id=?',
                                      (item['contact_id'],)).fetchone())
            try:
                checked,history=FIRST._facts(
                    conn,item['customer_id'],contact['email'],require_link=False)
                if (FIRST._restriction_errors(checked,history,contact['email'])
                    or not LEGACY._source_valid(contact,customer)):
                    output.append({'review_id':item['review_id'],
                                   'blocked':'recipient_or_customer_restriction'})
                    continue
            except Exception:
                output.append({'review_id':item['review_id'],
                               'blocked':'historical_or_suppression_unavailable'})
                continue
            verified=LEDGER.read_verified(conn,item['customer_id'])
            if not {'identity','business','category'} <= {
                    x.get('dimension') for x in verified}:
                output.append({'review_id':item['review_id'],
                               'blocked':'core_verified_business_evidence_missing'})
                continue
            # Claim a permanent one-shot task before the Provider request:
            # a crash never causes an unbounded repeat. Human must decide
            # whether an uncertain/failed draft attempt merits a retry.
            try:
                scope_observation=mailbox_scope.observe() if mailbox_scope else None
                SQLITE.begin_write(conn)
                if mailbox_scope:
                    if mailbox_scope.owner!=owner_user_id:
                        raise ScopeRevoked("owner_scope_mismatch")
                    mailbox_scope.require(conn,item['customer_id'],scope_observation)
                waiting=_quota_resume_task(conn,item['customer_id'],item['review_id'])
                if waiting is False or FT.communication(conn,item['customer_id']) or FT.outboxes(conn,item['customer_id']):
                    conn.rollback();continue
                if waiting:
                    if waiting['id']!=item.get('resume_task_id') or json.loads(waiting['note'])['contact_id']!=contact['id']:
                        conn.rollback();continue
                    tid=waiting['id']
                    changed=conn.execute("UPDATE tasks SET processing_state='prospect_draft_running',updated_at=? WHERE id=? AND status='open' AND processing_state='prospect_quota_wait'",(now_str(),tid)).rowcount
                    if changed!=1:conn.rollback();continue
                else:
                    if item.get('resume_task_id') or conn.execute("SELECT 1 FROM tasks WHERE source_task_id=? AND task_type='first_touch' LIMIT 1",(item['review_id'],)).fetchone():
                        conn.rollback();continue
                    tid=IdGen(conn,'tasks','TSK').next()
                    stamp=now_str()
                    conn.execute(
                        """INSERT INTO tasks(id,customer_id,action,due_date,kind,
                               priority,status,is_send,task_type,processing_state,
                               requires_approval,source_task_id,note,created_at,updated_at)
                           VALUES(?,?,?,?,'waiting','P1','open',0,'first_touch',
                                  'prospect_draft_running',1,?,?,?,?)""",
                        (tid,item['customer_id'],'审核新潜客独立核验联系人开发信',
                         stamp[:10],item['review_id'],
                         json.dumps({'version':VERSION,'contact_id':contact['id'],
                                     'approved':False,'sent':False},ensure_ascii=False),
                         stamp,stamp))
                conn.commit()
            except ScopeRevoked:
                conn.rollback()
                output.append({'review_id':item['review_id'],'blocked':'mailbox_scope_revoked_before_claim'})
                break
            except Exception:
                conn.rollback()
                raise
            diagnostics={}
            try:
                SQLITE.require_no_transaction(conn)
                if mailbox_scope:
                    mailbox_scope.require(conn,item['customer_id'],mailbox_scope.observe())
                subject,body,origin=(copy_fn or LEGACY._ai_first_touch_copy)(
                    conn,customer,contact,
                    warm_context={'full_historical_relationship':history,
                                  'evidence':verified},
                    rejection_info=diagnostics)
                if origin=='provider_quota_wait':raise AIP.ProviderQuotaError('provider_quota_wait')
                if origin!='ai_provider' or not subject or not body:
                    raise ValueError('ai_provider_copy_unavailable')
                if FIRST.copy_errors(subject,body):
                    raise ValueError('copy_factual_guard')
                scope_observation=mailbox_scope.observe() if mailbox_scope else None
                SQLITE.begin_write(conn)
                if mailbox_scope:
                    sender=mailbox_scope.require(conn,item['customer_id'],scope_observation)
                    binding=diagnostics.get('sender_binding') or {}
                    if any(binding.get(k)!=sender.get(k) for k in ('user_id','mailbox_account_id','signature_hash')):
                        raise ScopeRevoked('provider_sender_scope_changed')
                current=dict(conn.execute('SELECT * FROM contacts WHERE id=?',
                                          (contact['id'],)).fetchone())
                current_customer=conn.execute("SELECT * FROM customers WHERE id=? AND owner_user_id=? AND excluded=0 AND COALESCE(merged_into,'')=''",(item['customer_id'],owner_user_id)).fetchone()
                review=conn.execute("SELECT note FROM tasks WHERE id=? AND customer_id=? AND status='done'",(item['review_id'],item['customer_id'])).fetchone()
                if not current_customer or not review:raise ValueError('owner_or_review_changed_during_provider')
                if FT.communication(conn,item['customer_id']) or FT.outboxes(conn,item['customer_id']) or len(FT.tasks(conn,item['customer_id']))!=1 or not FT.CLS.automatic_outreach_guard(conn,item['customer_id'])['allowed']:raise ValueError('communication_or_initial_work_changed_during_provider')
                try: review_note=json.loads(review["note"] or "{}")
                except (ValueError,TypeError): review_note={}
                bound=review_note.get("candidate_contact_ids") if isinstance(review_note,dict) else None
                if bound is not None and current['id'] not in bound:raise ValueError('review_contact_changed_during_provider')
                if (current['email']!=contact['email'] or current['customer_id']!=item['customer_id']
                    or not LEGACY._source_valid(current,dict(current_customer))
                    or current['verify_result']!='通过'
                    or current['email_mx']!=1 or not current['verified_at']
                    or current['is_do_not_send']
                    or not PURPOSE.cold_referral_eligible(current)
                    or conn.execute('SELECT 1 FROM email_outbox WHERE customer_id=?',
                                    (item['customer_id'],)).fetchone()):
                    raise ValueError('recipient_changed_during_provider')
                checked,history=FIRST._facts(
                    conn,item['customer_id'],current['email'],require_link=False)
                if FIRST._restriction_errors(checked,history,current['email']):
                    raise ValueError('recipient_suppressed_during_provider')
                draft={'subject':subject,'body':body,
                       'sender_binding':diagnostics.get('sender_binding'),
                       'provider':{'mode':AIP.provider_status()['mode'],
                                   'model':AIP.provider_status()['effective_model']},
                       'prompt_version':VERSION,
                       'metadata':{'company_id':'LANJING','workflow':VERSION,
                           'official_contact_url':current['source'][len(LEGACY.SOURCE):],
                           'source_contact_review_id':item['review_id'],
                           'source_evidence_count':len(verified),
                           'human_approval_required':True,
                           'no_buyer_grade_purchase_claim':True}}
                created=AWS._create_email_draft(
                    conn,checked,current,tid,current['id'],
                    'not_contacted',draft,actor='prospect_human_review_v2')
                if not created.get('created'):
                    raise ValueError('approval_draft_guard')
                mail=dict(conn.execute('SELECT * FROM email_outbox WHERE id=?',
                                      (created['outbox_id'],)).fetchone())
                if mailbox_scope and (mail.get('sales_owner_user_id')!=owner_user_id
                        or mail.get('mailbox_account_id')!=mailbox_scope.account
                        or mail.get('status')!='awaiting_approval'
                        or mail.get('approval_status')!='awaiting_approval'):
                    raise ScopeRevoked('created_draft_scope_mismatch')
                if (FIRST.approval_errors(conn,mail)
                    or EOS.outbound_closing_errors(mail,conn=conn)
                    or EOS.compute_content_hash(mail)!=mail['content_hash']):
                    raise ValueError('approval_validation_failed')
                conn.execute(
                    """UPDATE tasks SET processing_state='awaiting_email_approval',
                       note=?,updated_at=? WHERE id=?""",
                    (json.dumps({'version':VERSION,'contact_id':current['id'],
                                 'outbox_id':created['outbox_id'],
                                 'human_approval_required':True,
                                 'approved':False,'sent':False},ensure_ascii=False),
                     now_str(),tid))
                conn.commit()
                output.append({'task_id':tid,'outbox_id':created['outbox_id'],
                               'state':'awaiting_email_approval'})
            except ScopeRevoked:
                conn.rollback()
                # Never replay a possibly billable provider call; if ownership
                # changed, do not mutate the transferred customer's task.
                changed=conn.execute(
                    """UPDATE tasks SET processing_state='needs_human',note=?,updated_at=?
                       WHERE id=? AND status='open' AND processing_state='prospect_draft_running'
                         AND EXISTS(SELECT 1 FROM customers c WHERE c.id=tasks.customer_id
                           AND c.owner_user_id=?)""",
                    (json.dumps({'version':VERSION,'blocked':'mailbox_scope_revoked',
                                 'auto_retry':False,'approved':False,'sent':False}),
                     now_str(),tid,owner_user_id)).rowcount
                conn.commit()
                output.append({'task_id':tid,'blocked':'mailbox_scope_revoked',
                               'review_recorded':bool(changed)})
                break
            except AIP.ProviderQuotaError:
                conn.rollback()
                conn.execute("UPDATE tasks SET processing_state='prospect_quota_wait',note=?,updated_at=? WHERE id=? AND status='open' AND processing_state='prospect_draft_running'"
                    + (" AND EXISTS(SELECT 1 FROM customers c WHERE c.id=tasks.customer_id AND c.owner_user_id=?)" if mailbox_scope else ""),
                    (json.dumps({'version':VERSION,'contact_id':contact['id'],'blocked':'provider_quota_wait','approved':False,'sent':False}),now_str(),tid,
                     *((owner_user_id,) if mailbox_scope else ())))
                conn.commit()
                output.append({'task_id':tid,'blocked':'provider_quota_wait','provider_calls':0})
                break
            except Exception as exc:
                conn.rollback()
                conn.execute(
                    """UPDATE tasks SET processing_state='needs_human',
                       note=?,updated_at=? WHERE id=?"""
                    + (" AND status='open' AND processing_state='prospect_draft_running' AND EXISTS(SELECT 1 FROM customers c WHERE c.id=tasks.customer_id AND c.owner_user_id=?)" if mailbox_scope else ""),
                    (json.dumps({'version':VERSION,'blocked':type(exc).__name__,
                                 'approved':False,'sent':False,
                                 'auto_retry':False},ensure_ascii=False),
                     now_str(),tid,*((owner_user_id,) if mailbox_scope else ())))
                conn.commit()
                output.append({'task_id':tid,'blocked':type(exc).__name__})
    finally:
        conn.close()
    return {'enabled':True,'processed':len(output),'items':output,
            'approved':False,'sent':False}
