"""Separate owner-scoped, non-outbound contact-research continuation.

Only consumes tasks created by prospect_research_next_action_v2; the legacy
mixed General Task Worker must not handle them. Public contact discovery may
create UNVERIFIED candidates, never approved recipients or outbound drafts.
"""
from __future__ import annotations

import datetime as dt
import json
import os

import company_runtime_scope as SCOPE
import crm_contact_research_service as CONTACTS
from db import IdGen, get_conn, now_str
from importers import common as C
import prospect_research_next_action_v2 as NEXT
import prospect_research_v2_worker as BUSINESS
import prospect_research_ledger_v2 as LEDGER

VERSION='prospect-contact-verify-v2'
MAX_ATTEMPTS=2
REVIEW_ACTION=('联系人研究后续：人工核对公开来源、当前任职和邮箱归属；'
               '确认联系人可用于开发后再进入待审核开发信流程，不得自动外发')


def preview(conn, *, owner_user_id: str, limit: int = 5) -> dict:
    if not owner_user_id:
        raise ValueError('owner identity required')
    cohort_clause=''
    cohort_values=()
    if os.environ.get(BUSINESS.FLAG)=='1' and not BUSINESS._expanded_approved():
        allowed=BUSINESS._cohort_ids()
        cohort_clause=(' AND t.customer_id IN ('+
                       ','.join('?' for _ in allowed)+')') if allowed else ' AND 1=0'
        cohort_values=allowed
    rows=[dict(x) for x in conn.execute(
        """SELECT t.id task_id,t.customer_id,t.attempt_index,c.domain
          FROM tasks t JOIN customers c ON c.id=t.customer_id
          JOIN tasks parent ON parent.id=t.source_task_id
          WHERE t.task_type=? AND t.status='open'
            AND parent.task_type='prospect_business_research_v2'
            AND parent.customer_id=t.customer_id
            AND c.owner_user_id=? AND c.source_primary='Prospect Discovery'
            AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
            AND t.processing_state IN ('contact_due','contact_retry_due')
            AND COALESCE(t.attempt_index,0)<?
            AND (t.due_date IS NULL OR t.due_date<=?)"""+cohort_clause+
        """ ORDER BY t.due_date,t.created_at,t.id LIMIT ?""",
        (NEXT.CONTACT_TASK_TYPE,owner_user_id,MAX_ATTEMPTS,now_str()[:10],
         *cohort_values,max(0,min(limit,20))),
    )]
    return {'eligible':len(rows),'items':rows,'send_capable':False}


def quarantine_stale_running(conn, *, minutes: int = 15, apply: bool = False) -> dict:
    cutoff=(dt.datetime.fromisoformat(now_str())-dt.timedelta(
        minutes=max(5,minutes))).strftime('%Y-%m-%d %H:%M:%S')
    rows=conn.execute(
        """SELECT id FROM tasks WHERE task_type=? AND status='open'
             AND processing_state='contact_running' AND updated_at<?""",
        (NEXT.CONTACT_TASK_TYPE,cutoff),
    ).fetchall()
    if apply:
        for row in rows:
            conn.execute(
                """UPDATE tasks SET processing_state='needs_human',note=?,updated_at=?
                   WHERE id=? AND processing_state='contact_running'""",
                (json.dumps({'version':VERSION,
                             'error':'result_uncertain_after_contact_worker_timeout',
                             'auto_retry':False,'sent':False}),now_str(),row['id']),
            )
    return {'stale':len(rows),'quarantined':len(rows) if apply else 0,
            'auto_retry':False}


def _review_task(conn, customer_id: str, source_task_id: str, candidate_ids=None) -> dict:
    current=conn.execute(
        """SELECT id FROM tasks WHERE customer_id=? AND action=? AND source_task_id=?
           ORDER BY id LIMIT 1""", (customer_id,REVIEW_ACTION,source_task_id),
    ).fetchone()
    if current:
        return {'created':False,'task_id':current['id']}
    tid=C.add_task(conn,IdGen(conn,'tasks','TSK'),customer_id,
                   action=REVIEW_ACTION,due_date=now_str()[:10])
    conn.execute(
        """UPDATE tasks SET task_type='human_review',processing_state='needs_human',
           requires_approval=1,is_send=0,source_task_id=?,updated_at=? WHERE id=?""",
        (source_task_id,now_str(),tid),
    )
    if candidate_ids is not None:
        conn.execute('UPDATE tasks SET note=? WHERE id=?',(json.dumps({'version':VERSION,'candidate_contact_ids':candidate_ids,'review_only':True}),tid))
    return {'created':True,'task_id':tid}


def _research_with_existing_first_party_hints(conn, customer_id: str) -> dict:
    # Use already independently checked V2 quotes for NAVIGATION only;
    # neither a model summary nor a saved email hint is contact proof.
    verified=LEDGER.read_verified(conn,customer_id)
    urls=[str(x.get('source_url') or '') for x in verified
          if x.get('dimension')=='contact' and x.get('source_url')]
    return CONTACTS.research_customer_contacts(
        conn,customer_id,allow_official_referral=True,
        deep_official_channel_recovery=True,official_page_hints=urls[:2])


def run_batch(*, owner_user_id: str, limit: int = 1,
              research_fn=None) -> dict:
    if not BUSINESS._enabled():
        return {'enabled':False,'processed':0,'reason':'canary_disabled'}
    if SCOPE.active_company()!='LANJING':
        return {'enabled':False,'processed':0,'reason':'not_lanjing'}
    if not owner_user_id:
        raise ValueError('owner identity required')
    conn=get_conn()
    output=[]
    try:
        for item in preview(conn,owner_user_id=owner_user_id,
                            limit=max(0,min(limit,1)))['items']:
            claimed=conn.execute(
                """UPDATE tasks SET processing_state='contact_running',updated_at=?
                   WHERE id=? AND status='open'
                     AND processing_state IN ('contact_due','contact_retry_due')""",
                (now_str(),item['task_id']),
            ).rowcount
            if claimed!=1:
                conn.rollback()
                continue
            conn.commit()
            import prospect_post_promotion_v3 as POST
            budget_run,budget_item=POST.reserve_canary_round(conn,item['customer_id'],item['task_id'])
            if budget_item is None:
                conn.execute("UPDATE tasks SET processing_state='contact_retry_due',updated_at=? WHERE id=? AND processing_state='contact_running'",(now_str(),item['task_id']))
                conn.commit()
                output.append({'task_id':item['task_id'],'customer_id':item['customer_id'],'status':'prospect_daily_budget_wait','provider_calls':0})
                continue
            try:
                # This service only returns public-source CANDIDATES and does
                # not approve, schedule or send. It owns its own source checks.
                result=(research_fn or _research_with_existing_first_party_hints)(
                    conn,item['customer_id'])
                if not isinstance(result,dict):
                    raise ValueError('contact research did not return a summary')
                if 'actionable_email_route_count' in result:
                    found=int(result['actionable_email_route_count'] or 0)
                else:
                    found=int(result.get('actionable_created_count') or 0)+int(
                        result.get('actionable_existing_count') or 0)
                    if not found:
                        found=int(result.get('verified_official_contact_count') or 0)
                success=bool(result.get('ok')) and found>0
                uncertain=False
            except Exception as exc:
                # A failed write-capable research adapter may have partially
                # committed candidates. Never blindly replay the call.
                result={'error':type(exc).__name__}
                found=0
                success=False
                uncertain=True
            attempts=int(item.get('attempt_index') or 0)+1
            candidate_ids=None
            if 'actionable_email_routes' in result:
                candidate_ids=list(dict.fromkeys(x['contact_id'] for x in result['actionable_email_routes'] if x.get('contact_id')))
                found=len(candidate_ids);success=success and found>0
            handoff=_review_task(conn,item['customer_id'],item['task_id'],candidate_ids) if success else None
            state=('contact_review' if success else
                   ('needs_human' if uncertain or attempts>=MAX_ATTEMPTS
                    else 'contact_retry_due'))
            status='done' if success else 'open'
            due=(dt.datetime.fromisoformat(now_str())+
                 dt.timedelta(days=1)).strftime('%Y-%m-%d')
            audit={'version':VERSION,'attempts':attempts,'candidate_count':found,
                   'candidate_status':(
                       'official_mailbox_mx_checked_role_requires_human_review'
                       if result.get('verified_official_contact_count') else
                       'unverified_requires_independent_contact_review'),
                   'verified_official_contact_count':int(
                       result.get('verified_official_contact_count') or 0),
                   'research_status':str(result.get('status') or '')[:100],
                   'named_only_lead_count':int(result.get('named_only_lead_count') or 0),
                   'candidate_contact_ids':candidate_ids,
                   'error':result.get('error'),'human_review':handoff,
                   'outbound_created':0,'approved':False,'sent':False}
            conn.execute(
                """UPDATE tasks SET processing_state=?,status=?,attempt_index=?,
                   note=?,due_date=?,updated_at=?,done_at=CASE WHEN ?='done' THEN ?
                     ELSE done_at END WHERE id=?""",
                (state,status,attempts,json.dumps(audit,ensure_ascii=False),
                 due,now_str(),status,now_str(),item['task_id']),
            )
            conn.commit()
            POST.finish_canary_round(conn,budget_run,budget_item,'researched' if success else 'waiting',state)
            output.append({'task_id':item['task_id'],'state':state,
                           'candidate_count':found,'human_review':handoff})
    finally:
        conn.close()
    return {'enabled':True,'processed':len(output),'items':output,
            'outbound_created':0,'approved':False,'sent':False}
