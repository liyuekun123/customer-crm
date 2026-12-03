"""Owner-scoped, outbound-free V2 business research for admitted prospects.

This is a separate execution lane: it neither invokes the legacy mixed task
worker nor grants recipient/send authority. AI citations are UNVERIFIED leads
until an independent original-source verifier accepts them. The canary flag
defaults OFF, including after process restart.
"""
from __future__ import annotations

import datetime as dt
import json
import os

import email_ai_provider as AI
import company_runtime_scope as SCOPE
import prospect_research_evidence_v2 as EVIDENCE_VERIFY
import prospect_research_ledger_v2 as LEDGER
import prospect_research_next_action_v2 as NEXT_ACTION
import prospect_research_strategy_v2 as STRATEGY
from db import get_conn, now_str

VERSION = 'prospect-owner-research-v2'
FLAG = 'CRM_PROSPECT_AI_RESEARCH_V2'
ACTION_PREFIX = '背调：核实企业业务、产品类别和采购机会'
TASK_TYPE = 'prospect_business_research_v2'
# Hard safety ceiling only; per-company budget is decided from evidence gaps.
MAX_ATTEMPTS = max(x['max_search_rounds'] for x in STRATEGY.BUDGETS.values())
NO_VALUE_LIMIT = 2
COHORT_FLAG = 'CRM_PROSPECT_AI_RESEARCH_V2_COHORT_IDS'
QUALITY_GATE_FLAG = 'CRM_PROSPECT_AI_RESEARCH_V2_QUALITY_ACCEPTED'
ROLLOUT_FLAG = 'CRM_PROSPECT_AI_RESEARCH_V2_ROLLOUT'
SAVED_REPLAY_FLAG = 'CRM_PROSPECT_AI_RESEARCH_V2_REPLAY_SAVED'


def _expanded_approved() -> bool:
    if os.environ.get(ROLLOUT_FLAG)!='expanded' or os.environ.get(QUALITY_GATE_FLAG)!='1':
        return False
    import prospect_research_acceptance_v3 as ACCEPTANCE
    return ACCEPTANCE.rollout_report_valid()


def _cohort_ids() -> tuple[str,...]:
    raw = os.environ.get(COHORT_FLAG) or ''
    items = tuple(dict.fromkeys(x.strip() for x in raw.split(',') if x.strip()))
    # A typo with >15 IDs must not silently turn a quality canary into rollout.
    if len(items)>15 or any(not x.startswith('CUS-') for x in items):
        return ()
    return items


def cohort_allows(customer_id: str) -> bool:
    return _expanded_approved() or customer_id in _cohort_ids()


def _enabled() -> bool:
    return (os.environ.get(FLAG) == '1'
            and (_expanded_approved() or bool(_cohort_ids())))


def preview(conn, *, owner_user_id: str | None = None, limit: int = 10) -> dict:
    owner_clause = ' AND c.owner_user_id=?' if owner_user_id else ''
    cohort_clause = ''
    cohort_values = ()
    if os.environ.get(FLAG)=='1' and not _expanded_approved():
        allowed=_cohort_ids()
        cohort_clause=(' AND t.customer_id IN ('+
                       ','.join('?' for _ in allowed)+')') if allowed else ' AND 1=0'
        cohort_values=allowed
    overdue_cutoff = (dt.datetime.fromisoformat(now_str())-
                      dt.timedelta(days=3)).strftime('%Y-%m-%d')
    rows = [dict(r) for r in conn.execute(
        """SELECT t.id task_id,t.customer_id,t.attempt_index,t.processing_state,t.due_date,
                  c.name,c.domain,c.country,c.owner_user_id
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE c.source_primary='Prospect Discovery' AND c.excluded=0
             AND COALESCE(c.merged_into,'')='' AND t.status='open'
             AND t.task_type=?
             AND t.action LIKE ?
             AND COALESCE(t.attempt_index,0)<?
             AND (t.processing_state IS NULL OR
                  t.processing_state IN ('research_due','research_retry_due'))
             AND (t.due_date IS NULL OR t.due_date<=?)""" + owner_clause + cohort_clause +
        """ ORDER BY CASE WHEN t.due_date<? THEN 0 ELSE 1 END,
             CASE t.priority WHEN 'P0' THEN 0 WHEN 'P1' THEN 1 ELSE 2 END,
             COALESCE((SELECT MAX(p.review_priority) FROM prospect_candidates p
                       WHERE p.crm_customer_id=c.id),0) DESC,
             t.due_date,t.created_at,t.id LIMIT ?""",
        (TASK_TYPE, ACTION_PREFIX+'%', MAX_ATTEMPTS, now_str()[:10],
         *((owner_user_id,) if owner_user_id else ()), *cohort_values, overdue_cutoff,
         max(0, min(limit, 20))),
    )]
    return {'version': VERSION, 'enabled': _enabled(), 'eligible': len(rows),
            'items': rows, 'send_capable': False}


def eligible_owners(conn, *, limit: int = 3) -> list[str]:
    """One turn per owner, avoiding first-N global rows starving Iris/Alex."""
    candidates=[x[0] for x in conn.execute(
        """SELECT c.owner_user_id FROM tasks t JOIN customers c
           ON c.id=t.customer_id WHERE t.task_type=? AND t.status='open'
             AND c.source_primary='Prospect Discovery'
             AND c.owner_user_id IS NOT NULL
             AND t.processing_state IN ('research_due','research_retry_due')
           GROUP BY c.owner_user_id
           ORDER BY MIN(COALESCE(t.due_date,'9999-12-31')),c.owner_user_id LIMIT 40""",
        (TASK_TYPE,),
    )]
    return [owner for owner in candidates if preview(
        conn,owner_user_id=owner,limit=1)['eligible']][:max(0,min(limit,10))]


def _context(conn, item: dict) -> dict:
    task_row = conn.execute('SELECT note FROM tasks WHERE id=?',
                            (item['task_id'],)).fetchone()
    try:
        previous = json.loads((task_row['note'] if task_row else '') or '{}')
        if not isinstance(previous,dict): previous={}
    except (TypeError,ValueError):
        previous={}
    candidate_id = LEDGER._candidate_id(conn,item["customer_id"])
    prior = [dict(x) for x in conn.execute(
        """SELECT e.source_url,e.raw_text,e.evidence_type
           FROM prospect_evidence e WHERE e.candidate_id=?
             AND e.evidence_type IN ('website_page','official_product')
           ORDER BY e.created_at DESC LIMIT 30""", (candidate_id,)
    )]
    ledger_verified = LEDGER.read_verified(conn,item['customer_id'])
    secondary_previous = LEDGER.read_secondary(conn,item['customer_id'])
    strategy = STRATEGY.plan(
        ledger_verified,
        searches_used=int(item.get('attempt_index') or 0),
        unresolved_conflicts=previous.get('unresolved_conflicts') or [],
        source_attempts=max(int(previous.get('source_attempts_consumed') or 0),len({x['source_url'] for x in ledger_verified+secondary_previous})),
    )
    pages=[]; seen=set()
    for x in prior:
        url=x.get('source_url') or ''
        if not EVIDENCE_VERIFY._safe_official_url(str(item.get('domain') or ''),url):continue
        excerpt=' '.join(str(x.get('raw_text') or '').split())[:400]
        key=(url,excerpt)
        if not excerpt or key in seen:continue
        seen.add(key)
        pages.append({'source_url':url,'evidence_type':x['evidence_type'],'excerpt':excerpt,
                      'status':'saved_page_lead_not_newly_verified'})
        if len(pages)>=8:break
    previous_urls=list(dict.fromkeys(
        [x.get('source_url') for x in previous.get('unverified_source_leads',[]) if isinstance(x,dict) and x.get('source_url')]
        + [x.get('source_url') for x in ledger_verified if x.get('source_url')]
        + [x for x in previous.get('sources_tried',[]) if isinstance(x,str) and x.startswith('https://')]
    ))[:24]
    return {
        'customer_id': item['customer_id'], 'task_id':item['task_id'],
        'prospect_candidate_id':candidate_id, 'company_name': item['name'],
        'official_domain': item['domain'], 'country': item['country'],
        'research_budget': strategy['budget'],
        'remaining_source_attempts':strategy['remaining_sources'],
        'source_attempts_consumed':strategy['source_attempts_consumed'],
        'research_difficulty': strategy['difficulty'],
        'research_plan_decision':strategy['decision'],
        'research_plan_stop':strategy['stop'],
        'unresolved_evidence_gaps': strategy['gaps'],
        'next_source_options': strategy['next_sources'],
        'previous_source_urls': previous_urls,
        'prior_unresolved_conflicts': previous.get('unresolved_conflicts') or [],
        'prior_unknowns': previous.get('unknowns') or [],
        'prior_zero_value_streak': int(previous.get('zero_value_streak') or 0),
        'prior_research_hypothesis': str(previous.get('commercial_hypothesis') or '')[:500],
        'verified_prior_research': ledger_verified[:16],
        'secondary_public_references':secondary_previous[:12],
        'known_first_party_pages': pages,
        'crm_previous_prefetched_pages':previous.get("crm_prefetch_pages") or [],
        'candidate_binding_verified': bool(candidate_id),
        'no_send_no_approval': True,
    }


def _persist(conn, item: dict, result: dict, *, failure: str | None = None,
             verification: dict | None = None) -> dict:
    # Unverified model claims are retained only in an internal task note.
    # Neither the CRM customer profile nor contacts or outbound are altered.
    now = now_str()
    attempts = int(item.get('attempt_index') or 0) + 1
    prior_ledger_urls={x['source_url'] for x in LEDGER.read_verified(conn,item['customer_id'])+LEDGER.read_secondary(conn,item['customer_id'])}
    verified, unmapped_dimensions = LEDGER.normalize_verified(
        (verification or {}).get('verified') or [])
    ledger = LEDGER.append_verified(conn,item['customer_id'],verified)
    secondary = (verification or {}).get('secondary') or {}
    secondary_verified, secondary_unmapped = LEDGER.normalize_verified(
        secondary.get('verified') or [])
    secondary_ledger = LEDGER.append_verified(
        conn,item['customer_id'],secondary_verified,secondary=True)
    all_verified = LEDGER.read_verified(conn,item['customer_id'])
    fit = result.get('buyer_fit_assessment')
    if fit not in NEXT_ACTION.FIT_OPTIONS:
        fit = 'uncertain'
    previous = conn.execute('SELECT note FROM tasks WHERE id=?',
                            (item['task_id'],)).fetchone()
    try:
        old_note = json.loads((previous['note'] if previous else '') or '{}')
        if not isinstance(old_note,dict): old_note={}
    except (TypeError,ValueError):
        old_note={}
    # Independently fetched secondary quotations count as new research
    # information, but cannot satisfy the first-party qualification gate.
    # Count newly persisted unique source evidence only. Repeated successful
    # fetching, rejected dimensions and unlinked rows are not progress.
    independently_found = bool(ledger.get('inserted') or secondary_ledger.get('inserted'))
    def strings(value,limit=12):
        return list(dict.fromkeys(str(x).strip()[:500] for x in value
                     if isinstance(x,str) and x.strip()))[:limit] if isinstance(value,list) else []
    conflicts=strings(result.get('contradictions'))
    previous_conflicts=strings(old_note.get('unresolved_conflicts'))
    # Allow a subsequent successful evidence-producing round with zero new
    # contradictions to resolve prior contradictions rather than locking forever.
    if not failure and independently_found and not conflicts:
        unresolved_conflicts=[]
    else:
        unresolved_conflicts=list(dict.fromkeys(previous_conflicts+conflicts))
    round_sources=int((verification or {}).get('source_attempts') or 0)+int(secondary.get('source_attempts') or 0)
    prior_sources=max(int(old_note.get('source_attempts_consumed') or 0),
                      len(prior_ledger_urls))
    combined_verified=list(all_verified)+[r for r in secondary_verified if r.get('dimension') not in {x.get('dimension') for x in all_verified}]
    strategy=STRATEGY.plan(combined_verified,searches_used=attempts,
                           unresolved_conflicts=unresolved_conflicts,
                           source_attempts=prior_sources+round_sources)
    zero_value_streak = (int(old_note.get('zero_value_streak') or 0)+1
                         if failure or not independently_found else 0)
    valid_leads = [
        {k: str(row.get(k) or '')[:400] for k in ('dimension','claim','source_url','excerpt')}
        for row in (result.get('evidence') or [])[:24]
        if isinstance(row, dict) and STRATEGY._source_valid(row)
    ]
    note = json.dumps({
        'version': VERSION,
        'evidence_status': ('original_first_party_checked' if
                            verified else
                            'unverified_model_leads'),
        'model_identity': str(result.get('company_identity') or old_note.get('model_identity') or '')[:500],
        'model_business': str(result.get('business_model') or old_note.get('model_business') or '')[:1000],
        'model_product_categories': strings(result.get('product_categories')) or strings(old_note.get('model_product_categories')),
        'unknowns': strings(result.get('unknowns')) or strings(old_note.get('unknowns')),
        'unresolved_conflicts': unresolved_conflicts,
        'sources_tried': list(dict.fromkeys(strings(old_note.get('sources_tried'),24)+strings(result.get('sources_tried'),24)))[:24],
        'new_verified_evidence_count': int(ledger.get('inserted') or 0)+int(secondary_ledger.get('inserted') or 0),
        'duplicate_verified_evidence_count': int(ledger.get('duplicates') or 0)+int(secondary_ledger.get('duplicates') or 0),
        'commercial_hypothesis': str(result.get('commercial_hypothesis') or old_note.get('commercial_hypothesis') or '')[:1000],
        'recommended_next_action': str(result.get('next_action') or '')[:800],
        'unverified_source_leads': (valid_leads or old_note.get('unverified_source_leads') or [])[:24],
        'verified_first_party_evidence': all_verified or verified,
        'last_round_verified_first_party_evidence':verified,
        'unmapped_verified_dimensions': unmapped_dimensions,
        'ledger':ledger,
        'secondary_public_evidence':LEDGER.read_secondary(conn,item['customer_id']) or secondary_verified,
        'unmapped_secondary_dimensions':secondary_unmapped,
        'secondary_source_rejections':secondary.get('rejected') or [],
        'secondary_ledger':secondary_ledger,
        'research_difficulty':strategy['difficulty'],
        'research_budget':strategy['budget'],
        'source_attempts_consumed':strategy['source_attempts_consumed'],
        'round_source_attempts':round_sources+len((verification or {}).get('crm_prefetch_attempts') or [])+int((verification or {}).get('gateway_source_attempts_reserved') or 0)+int((verification or {}).get('native_source_attempts_reserved') or 0),
        'crm_prefetch_attempts':(verification or {}).get('crm_prefetch_attempts') or [],
        'crm_prefetch_search_status':(verification or {}).get('crm_prefetch_search_status'),
        'crm_prefetch_attempted_urls':old_note.get('crm_prefetch_attempted_urls') or [],
        'crm_prefetch_pages':old_note.get('crm_prefetch_pages') or [],
        'gateway_source_reservations':old_note.get('gateway_source_reservations') or {},
        'native_source_reservations':old_note.get('native_source_reservations') or {},
        'gateway_reused_originals':(verification or {}).get('gateway_reused_originals',0),
        'source_attempts_history_complete':bool((verification or {}).get('source_attempts') is not None and (not int(item.get('attempt_index') or 0) or old_note.get('source_attempts_history_complete'))),
        'research_plan_decision':strategy['decision'],
        'buyer_fit_hypothesis':fit,
        'zero_value_streak':zero_value_streak,
        'source_verification_rejections': (verification or {}).get('rejected', []),
        'research_error': failure,
        'provider_audit_id':(result.get('_provider_audit') or {}).get('audit_id'),
        'provider_receipt_source':(result.get('_provider_audit') or {}).get('result_delivery_source'),
        'outbound_authorized': False,
    }, ensure_ascii=False)
    # Evidence gaps (not model token expenditure) determine whether one more
    # spaced investigation is warranted; no same-cycle retry loops.
    ready = (not failure and strategy['decision']=='business_assessment_ready'
             and bool(all_verified) and ledger.get('linked'))
    handoff = ({'created':False,'reason':'not_ready'} if not ready else
               NEXT_ACTION.enqueue(
                   conn,customer_id=item['customer_id'],source_task_id=item['task_id'],
                   verified=all_verified,buyer_fit_assessment=fit,
                   ledger_linked=True))
    state = ('research_review' if ready else
             ('needs_human' if (strategy['stop'] or
                                zero_value_streak>=NO_VALUE_LIMIT)
              else 'research_retry_due'))
    payload = json.loads(note)
    payload['next_action_handoff'] = handoff
    note = json.dumps(payload,ensure_ascii=False)
    due = (dt.datetime.fromisoformat(now) + dt.timedelta(days=1)).strftime('%Y-%m-%d')
    conn.execute(
        """UPDATE tasks SET processing_state=?,attempt_index=?,due_date=?,
               note=?,updated_at=? WHERE id=? AND status='open'""",
        (state, attempts, due, note, now, item['task_id']),
    )
    return {'state':state,'handoff':handoff,'ledger':ledger,
            'zero_value_streak':zero_value_streak,'provider_audit_id':payload.get('provider_audit_id'),
            'new_verified_evidence_count':payload['new_verified_evidence_count']}


def reverify_saved_task(conn, task_id: str, *, verifier=None) -> dict:
    """Upgrade only exact original-source quotes; never upgrade AI inferences."""
    row = conn.execute(
        """SELECT t.id,t.note,t.processing_state,c.domain,c.source_primary
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.id=? AND t.task_type=?""", (task_id,TASK_TYPE),
    ).fetchone()
    if not row or row['source_primary']!='Prospect Discovery' or row['processing_state']!='research_review':
        return {'updated':False,'reason':'not_eligible'}
    try:
        note = json.loads(row['note'] or '{}')
    except (TypeError,ValueError):
        return {'updated':False,'reason':'invalid_saved_research'}
    if note.get('version')!=VERSION:
        return {'updated':False,'reason':'wrong_version'}
    result = (verifier or EVIDENCE_VERIFY.verify)(
        row['domain'],note.get('unverified_source_leads') or [])
    normalized, unmapped = LEDGER.normalize_verified(result['verified'])
    ledger = LEDGER.append_verified(conn,conn.execute(
        'SELECT customer_id FROM tasks WHERE id=?',(task_id,)
    ).fetchone()[0],normalized)
    note['verified_first_party_evidence']=normalized
    note['unmapped_verified_dimensions']=unmapped
    note['source_verification_rejections']=result['rejected']
    note['evidence_status']=('original_first_party_checked' if normalized
                             else 'unverified_model_leads')
    attempts = conn.execute('SELECT attempt_index FROM tasks WHERE id=?',
                            (task_id,)).fetchone()[0] or 0
    canonical=LEDGER.read_verified(conn,conn.execute('SELECT customer_id FROM tasks WHERE id=?',(task_id,)).fetchone()[0])
    plan = STRATEGY.plan(canonical,searches_used=int(attempts),unresolved_conflicts=note.get('unresolved_conflicts') or [],source_attempts=int(note.get('source_attempts_consumed') or 0))
    next_state = ('research_review' if
                  plan['decision']=='business_assessment_ready' and ledger.get('linked')
                  else ('research_retry_due' if not plan['stop'] and int(attempts)<MAX_ATTEMPTS
                        else 'needs_human'))
    note['ledger']=ledger
    if next_state=='research_review':
        note['next_action_handoff']=NEXT_ACTION.enqueue(
            conn,customer_id=conn.execute('SELECT customer_id FROM tasks WHERE id=?',
                                          (task_id,)).fetchone()[0],
            source_task_id=task_id,verified=canonical,
            buyer_fit_assessment=note.get('buyer_fit_hypothesis'),ledger_linked=True)
    due = (dt.datetime.fromisoformat(now_str()) + dt.timedelta(days=1)).strftime('%Y-%m-%d')
    conn.execute('UPDATE tasks SET note=?,processing_state=?,due_date=?,updated_at=? WHERE id=?',
                 (json.dumps(note,ensure_ascii=False),next_state,due,now_str(),task_id))
    return {'updated':True,'verified_count':len(normalized),
            'checked':result['checked'],'next_state':next_state,
            'outbound_created':0}


def reconcile_saved_evidence(conn, *, owner_user_id: str,
                             limit: int = 1, apply: bool = False) -> dict:
    """Repair earlier verified-quote labels without calling Provider or web.

    Only internal V2 notes produced by the independent source verifier are
    eligible. A separate OFF-by-default release flag is required for writes.
    Replay is idempotent; uncertain dimensions remain in the audit note.
    """
    if not _enabled() or not owner_user_id:
        return {'enabled':False,'processed':0,'reason':'canary_or_owner_required'}
    if apply and os.environ.get(SAVED_REPLAY_FLAG)!='1':
        return {'enabled':False,'processed':0,'reason':'saved_replay_not_authorized'}
    if not _expanded_approved():
        cohort = _cohort_ids()
        if not cohort:
            return {'enabled':False,'processed':0,'reason':'empty_cohort'}
        cohort_sql=' AND t.customer_id IN ('+','.join('?' for _ in cohort)+')'
    else:
        cohort,cohort_sql=(), ''
    rows=conn.execute(
        """SELECT t.id,t.customer_id,t.note,t.processing_state,t.attempt_index
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.task_type=? AND t.status='open'
             AND c.owner_user_id=? AND c.source_primary='Prospect Discovery'
             AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
             AND COALESCE(t.attempt_index,0)>=1
             AND t.processing_state IN ('research_review','research_retry_due',
                                        'needs_human')""" + cohort_sql +
        """ ORDER BY t.updated_at,t.id LIMIT 100""",
        (TASK_TYPE,owner_user_id,*cohort),
    ).fetchall()
    eligible=[]
    for row in rows:
        try:
            note=json.loads(row['note'] or '{}')
        except (TypeError,ValueError):
            continue
        if (not isinstance(note,dict) or note.get('version')!=VERSION
                or note.get('saved_evidence_replay_v2')):
            continue
        original=note.get('verified_first_party_evidence') or []
        if not isinstance(original,list) or not original:
            continue
        # The source-verification marker was written by our V2 worker, not
        # supplied by the Provider. No unverifiable model leads are replayed.
        if not all(isinstance(x,dict) and
                   x.get('verification')==LEDGER.VERIFICATION for x in original):
            continue
        normalized,unmapped=LEDGER.normalize_verified(original)
        if not normalized and not unmapped:
            continue
        eligible.append((row,note,normalized,unmapped))
    selected=eligible[:max(0,min(limit,5))]
    if not apply:
        return {'enabled':True,'apply':False,'eligible':len(eligible),
                'selected':len(selected),
                'would_insert_or_dedupe':sum(len(x[2]) for x in selected),
                'outbound_created':0}
    outcomes=[]
    for row,note,normalized,unmapped in selected:
        ledger=LEDGER.append_verified(conn,row['customer_id'],normalized)
        if not ledger.get('linked'):
            outcomes.append({'task_id':row['id'],'inserted':0,
                             'error':ledger.get('reason'),'next_action_created':False})
            continue
        # Read only the actual, independently checked ledger rows. Do not
        # turn model hypotheses or ambiguous labels into business facts.
        canonical=LEDGER.read_verified(conn,row['customer_id'])
        strategy=STRATEGY.plan(canonical,searches_used=int(row['attempt_index'] or 0),unresolved_conflicts=note.get('unresolved_conflicts') or [],source_attempts=int(note.get('source_attempts_consumed') or 0))
        ready=(strategy['decision']=='business_assessment_ready'
               and {'identity','business','category'} <=
                   {x['dimension'] for x in canonical})
        handoff=({'created':False,'reason':'core_evidence_incomplete'}
                 if not ready else NEXT_ACTION.enqueue(
                     conn,customer_id=row['customer_id'],source_task_id=row['id'],
                     verified=canonical,
                     buyer_fit_assessment=note.get('buyer_fit_hypothesis') or 'uncertain',
                     ledger_linked=True))
        note['verified_first_party_evidence']=normalized
        note['unmapped_verified_dimensions']=unmapped
        note['ledger_reconciliation_v2']=ledger
        note['next_action_handoff']=handoff
        note['saved_evidence_replay_v2']={
            'at':now_str(),'source':'prior_independent_exact_quote_audit',
            'provider_calls':0,'mapped':len(normalized),'ambiguous':len(unmapped),
        }
        if ready:
            new_state='research_review'
        elif row['processing_state']=='research_review':
            new_state='needs_human' if strategy['stop'] else 'research_retry_due'
        else:
            new_state=row['processing_state']
        conn.execute(
            """UPDATE tasks SET note=?,processing_state=?,updated_at=?
               WHERE id=? AND status='open' AND processing_state=?""",
            (json.dumps(note,ensure_ascii=False),new_state,now_str(),
             row['id'],row['processing_state']),
        )
        outcomes.append({'task_id':row['id'],'inserted':ledger['inserted'],
                         'ambiguous':len(unmapped),
                         'next_action_created':bool(handoff.get('created')),
                         'processing_state':new_state})
    return {'enabled':True,'apply':True,'processed':len(outcomes),
            'inserted':sum(x.get('inserted',0) for x in outcomes),
            'next_actions_created':sum(bool(x['next_action_created']) for x in outcomes),
            'items':outcomes,'provider_calls':0,'sent':False,'approved':False}


def reconcile_replayed_review_gaps(conn, *, owner_user_id: str,
                                   limit: int = 3, apply: bool = False) -> dict:
    """Unstrand a false review produced by a prior saved-evidence replay.

    Only cohort-scoped V2 research, not manually reviewed customers, qualifies.
    Uses current immutable ledger; no Provider, contacts or outbound effects.
    """
    if not _enabled() or not owner_user_id:
        return {'enabled':False,'processed':0}
    if not _expanded_approved():
        cohort=_cohort_ids()
        if not cohort:
            return {'enabled':False,'processed':0}
        cohort_sql=' AND t.customer_id IN ('+','.join('?' for _ in cohort)+')'
    else:
        cohort,cohort_sql=(), ''
    rows=conn.execute(
        """SELECT t.id,t.customer_id,t.note,t.attempt_index,t.due_date
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.task_type=? AND t.status='open'
             AND t.processing_state='research_review'
             AND c.source_primary='Prospect Discovery'
             AND c.owner_user_id=? AND c.excluded=0
             AND COALESCE(c.merged_into,'')=''
             AND t.note LIKE '%saved_evidence_replay_v2%'""" + cohort_sql +
        """ ORDER BY t.id LIMIT 30""",
        (TASK_TYPE,owner_user_id,*cohort),
    ).fetchall()
    outcomes=[]
    for row in rows:
        try:
            note=json.loads(row['note'] or '{}')
        except (TypeError,ValueError):
            continue
        if not isinstance(note,dict) or not note.get('saved_evidence_replay_v2'):
            continue
        if note.get('replayed_review_gap_repair_v2'):
            continue
        verified=LEDGER.read_verified(conn,row['customer_id'])
        strategy=STRATEGY.plan(verified,searches_used=int(row['attempt_index'] or 0),unresolved_conflicts=note.get('unresolved_conflicts') or [],source_attempts=int(note.get('source_attempts_consumed') or 0))
        if strategy['decision']=='business_assessment_ready':
            continue
        state='needs_human' if strategy['stop'] else 'research_retry_due'
        outcomes.append({'task_id':row['id'],'next_state':state,
                         'missing':strategy['gaps']})
        if apply:
            note['replayed_review_gap_repair_v2']={
                'at':now_str(),'reason':'review_without_required_verified_dimensions',
                'missing':strategy['gaps'],'provider_calls':0,
                'approved':False,'sent':False}
            due=max(str(row['due_date'] or '')[:10],
                    (dt.datetime.fromisoformat(now_str())+
                     dt.timedelta(days=1)).strftime('%Y-%m-%d'))
            conn.execute(
                """UPDATE tasks SET processing_state=?,due_date=?,
                     note=?,updated_at=? WHERE id=?
                     AND processing_state='research_review' AND status='open'""",
                (state,due,json.dumps(note,ensure_ascii=False),
                 now_str(),row['id']))
        if len(outcomes)>=max(0,min(limit,3)):
            break
    return {'enabled':True,'apply':apply,'processed':len(outcomes),
            'items':outcomes,'provider_calls':0,'sent':False}


def quarantine_stale_running(conn, *, older_than_minutes: int = 15,
                             limit: int = 20, apply: bool = False) -> dict:
    """Fail closed after a worker/process timeout: never blindly replay AI."""
    cutoff = (dt.datetime.fromisoformat(now_str()) - dt.timedelta(
        minutes=max(5,int(older_than_minutes)))).strftime('%Y-%m-%d %H:%M:%S')
    rows = [dict(x) for x in conn.execute(
        """SELECT t.id,t.customer_id,t.note FROM tasks t JOIN customers c
           ON c.id=t.customer_id WHERE t.task_type=? AND t.status='open'
             AND t.processing_state='research_running' AND t.updated_at<?
             AND c.source_primary='Prospect Discovery'
           ORDER BY t.updated_at,t.id LIMIT ?""",
        (TASK_TYPE,cutoff,max(0,min(limit,100))),
    )]
    if not apply:
        return {'eligible':len(rows),'task_ids':[x['id'] for x in rows],
                'quarantined':0}
    for row in rows:
        try: prior=json.loads(row['note'] or '{}')
        except (ValueError,TypeError): prior={}
        if not isinstance(prior,dict): prior={}
        prior.update({'version':VERSION,'research_error':'worker_result_uncertain_after_timeout',
                      'outbound_authorized':False,'auto_retry':False})
        conn.execute(
            """UPDATE tasks SET processing_state='needs_human',note=?,updated_at=?
               WHERE id=? AND processing_state='research_running'""",
            (json.dumps(prior,ensure_ascii=False),now_str(),row['id']),
        )
    return {'eligible':len(rows),'quarantined':len(rows),
            'task_ids':[x['id'] for x in rows], 'auto_retry':False}


def _defer_known_no_call_or_uncertain(conn,item,*,reason,uncertain=False):
    """Keep already spent budget and evidence; never reopen uncertain paid work."""
    previous=conn.execute("SELECT note FROM tasks WHERE id=?",(item['task_id'],)).fetchone()
    try:
        note=json.loads(previous['note'] or '{}') if previous else {}
        if not isinstance(note,dict):note={}
    except (TypeError,ValueError):note={}
    note.update({'version':VERSION,'last_execution_block':reason,
                 'last_execution_block_at':now_str(),'outbound_authorized':False,
                 'provider_result_uncertain':bool(uncertain)})
    state='needs_human' if uncertain else 'research_retry_due'
    due=item.get('due_date') if reason=='provider_paused_no_call' else (dt.datetime.fromisoformat(now_str())+dt.timedelta(days=1)).strftime('%Y-%m-%d')
    conn.execute("""UPDATE tasks SET processing_state=?,due_date=?,note=?,updated_at=?
          WHERE id=? AND status='open' AND processing_state='research_running'""",
          (state,due,json.dumps(note,ensure_ascii=False),now_str(),item['task_id']))
    return {'state':state,'handoff':{'created':False,'reason':reason},
            'provider_audit_id':None,'new_verified_evidence_count':0}


def _reserve_prefetch_source(conn,item,url):
    row=conn.execute("SELECT note FROM tasks WHERE id=? AND status='open' AND processing_state='research_running'",(item["task_id"],)).fetchone()
    if not row:raise RuntimeError("research claim lost before source fetch")
    try:note=json.loads(row["note"] or "{}")
    except (TypeError,ValueError):note={}
    if not isinstance(note,dict):note={}
    note["source_attempts_consumed"]=int(note.get("source_attempts_consumed") or 0)+1
    note["crm_prefetch_attempted_urls"]=list(dict.fromkeys((note.get("crm_prefetch_attempted_urls") or [])+[url]))[-24:]
    conn.execute("UPDATE tasks SET note=? WHERE id=? AND processing_state='research_running'",(json.dumps(note,ensure_ascii=False),item["task_id"]))
    conn.commit()


def _record_prefetch_packet(conn,item,packet):
    """Retain bounded original excerpts as unverified leads even on quota wait."""
    row=conn.execute("SELECT note FROM tasks WHERE id=? AND status='open' AND processing_state='research_running'",(item["task_id"],)).fetchone()
    if not row:raise RuntimeError("research claim lost before evidence save")
    try:note=json.loads(row["note"] or "{}")
    except (TypeError,ValueError):note={}
    if not isinstance(note,dict):note={}
    seen={p["source_url"]:p for p in note.get("crm_prefetch_pages",[]) if isinstance(p,dict) and p.get("source_url")}
    for page in packet.get("pages",[]):
        if not page.get("source_url"):continue
        seen.pop(page["source_url"],None)
        seen[page["source_url"]]={**page,"fetched_at":now_str(),
            "status":"saved_original_candidate_not_verified_buyer_fact"}
    note["crm_prefetch_pages"]=list(seen.values())[-4:]
    note["crm_prefetch_last_status"]=packet.get("status")
    note["crm_prefetch_search_status"]=packet.get("search_status")
    conn.execute("UPDATE tasks SET note=? WHERE id=? AND processing_state='research_running'",(json.dumps(note,ensure_ascii=False),item["task_id"]))
    conn.commit()


def _gateway_source_reserve(item,context,request,info,*,connection_factory=None):
    """Isolated gateway mirror into the EXISTING source-attempt task note.

    Separate connection because the bounded network tool runs in a thread.
    Reuse the original transaction helper; no schema or new business quota.
    Each unique AG-09 attempt is charged before network, including failures.
    """
    import re
    import dispatch_dependency_state as DS
    if os.environ.get("CRM_TEST_MODE")!="1":return False
    if (request.task_id!=item["task_id"] or request.customer_id!=item["customer_id"]
            or request.owner_user_id!=item.get("owner_user_id",request.owner_user_id)):
        return False
    key=info.get("attempt_id","")
    if not re.fullmatch(r"[a-f0-9]{64}",key):return False
    conn=(connection_factory or get_conn)()
    try:
        DS.begin_immediate(conn)
        row=conn.execute("""SELECT t.note,t.attempt_index FROM tasks t JOIN customers c ON c.id=t.customer_id
             WHERE t.id=? AND t.customer_id=? AND t.status='open' AND t.processing_state='research_running'
               AND c.owner_user_id=? AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
               AND c.source_primary='Prospect Discovery'""",
             (request.task_id,request.customer_id,request.owner_user_id)).fetchone()
        if not row or int(row["attempt_index"] or 0)!=int(item.get("attempt_index") or 0):
            conn.rollback();return False
        note=json.loads(row["note"] or "{}")
        if not isinstance(note,dict):conn.rollback();return False
        reservations=note.get("gateway_source_reservations") or {}
        if not isinstance(reservations,dict):conn.rollback();return False
        marker={"logical_request_id":request.logical_request_id,"kind":info.get("kind"),
                "url_hash":info.get("url_hash"),"hop":info.get("hop")}
        if key in reservations:
            conn.rollback()
            return reservations[key]==marker
        used=max(int(note.get("source_attempts_consumed") or 0),int(context.get("source_attempts_consumed") or 0))
        cap=int(context.get("source_attempts_consumed") or 0)+int(context.get("remaining_source_attempts") or 0)
        if used>=cap or len(reservations)>=64:
            conn.rollback();return False
        reservations[key]=marker
        note["source_attempts_consumed"]=used+1
        note["gateway_source_reservations"]=reservations
        conn.execute("UPDATE tasks SET note=? WHERE id=? AND processing_state='research_running'",
                     (json.dumps(note,ensure_ascii=False),request.task_id))
        conn.commit();return True
    except Exception:
        conn.rollback();return False
    finally:conn.close()


def run_batch(*, limit: int = 1, owner_user_id: str,
              provider=None, verifier=None, secondary_verifier=None) -> dict:
    if not _enabled():
        return {'enabled': False, 'processed': 0, 'reason': 'canary_disabled'}
    if SCOPE.active_company() != 'LANJING':
        return {'enabled':False,'processed':0,'reason':'not_lanjing'}
    if not owner_user_id:
        raise ValueError('owner-scoped research requires an explicit owner_user_id')
    if provider is None and AI.quota_wait_state("research_prospect_business_v2"):
        return {"enabled":True,"processed":0,"reason":"provider_quota_wait","items":[]}
    conn = get_conn()
    processed = []
    try:
        items = preview(conn, owner_user_id=owner_user_id,
                        limit=max(0, min(int(limit), 1)))['items']
        for item in items:
            claimed = conn.execute(
                """UPDATE tasks SET processing_state='research_running',updated_at=?
                   WHERE id=? AND status='open' AND
                     (processing_state IS NULL OR
                      processing_state IN ('research_due','research_retry_due'))
                     AND COALESCE(attempt_index,0)=?
                     AND EXISTS(SELECT 1 FROM customers c WHERE c.id=tasks.customer_id
                       AND c.owner_user_id=? AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
                       AND c.source_primary='Prospect Discovery')""",
                (now_str(), item['task_id'],int(item.get('attempt_index') or 0),owner_user_id),
            ).rowcount
            if claimed != 1:
                conn.rollback()
                continue
            conn.commit()
            phase='context'
            budget_run=None;budget_item=None
            try:
                context = _context(conn, item)
                if context['research_plan_stop']:
                    # A due historical task may already have complete ledger
                    # coverage. Reuse it rather than buy another search, while
                    # preserving owner-scoped, approval-only internal handoff.
                    persistence=_defer_known_no_call_or_uncertain(conn,item,
                        reason='existing_evidence_or_budget_requires_review',uncertain=False)
                    state='needs_human'
                    if context['research_plan_decision']=='business_assessment_ready':
                        stored=conn.execute("SELECT note FROM tasks WHERE id=?",(item['task_id'],)).fetchone()
                        note=json.loads(stored['note'] or '{}')
                        handoff=NEXT_ACTION.enqueue(conn,customer_id=item['customer_id'],
                            source_task_id=item['task_id'],
                            verified=LEDGER.read_verified(conn,item['customer_id']),
                            buyer_fit_assessment=note.get('buyer_fit_hypothesis') or 'uncertain',
                            ledger_linked=bool(LEDGER._candidate_id(conn,item['customer_id'])))
                        note['next_action_handoff']=handoff
                        note['research_plan_decision']='business_assessment_ready'
                        note['provider_calls_this_round']=0
                        conn.execute("UPDATE tasks SET note=? WHERE id=?",
                                     (json.dumps(note,ensure_ascii=False),item['task_id']))
                        state='research_review'
                        persistence['handoff']=handoff
                    conn.execute("UPDATE tasks SET processing_state=? WHERE id=? AND status='open'",
                                 (state,item['task_id']))
                    conn.commit()
                    processed.append({'task_id':item['task_id'],'customer_id':item['customer_id'],
                        'status':'preflight_no_provider_review','processing_state':state,
                        'next_action':persistence['handoff'],'new_verified_evidence_count':0})
                    continue
                import prospect_post_promotion_v3 as POST
                budget_run,budget_item=POST.reserve_canary_round(conn,item['customer_id'],item['task_id'])
                if budget_item is None:
                    _defer_known_no_call_or_uncertain(conn,item,reason='prospect_daily_budget_wait')
                    # Budget resets/config changes are picked up by the next normal cycle.
                    conn.execute("UPDATE tasks SET due_date=? WHERE id=?",(item.get('due_date'),item['task_id']))
                    conn.commit()
                    processed.append({'task_id':item['task_id'],'customer_id':item['customer_id'],'status':'prospect_daily_budget_wait','provider_calls':0})
                    continue
                phase='provider'
                prefetch=None; cached_pages={}; native_account=None
                selected_profile=AI.active_profile("research_prospect_business_v2") if provider is None else None
                from agent_research_entrypoints import worker_plan
                agent_plan=worker_plan("research_prospect_business_v2",context,selected_profile,
                    owner=owner_user_id,task_id=item["task_id"]) if provider is None else None
                # Real external model lane only. Custom test/provider injection
                # and native Codex retain their original research flow.
                if selected_profile and selected_profile.get("kind")!="antigravity" and verifier is None and agent_plan is None:
                    import provider_independent_research as INDEPENDENT
                    # Existing source ledger may be ahead of the old task note.
                    row=conn.execute("SELECT note FROM tasks WHERE id=?",(item["task_id"],)).fetchone()
                    try:note=json.loads(row["note"] or "{}")
                    except (TypeError,ValueError):note={}
                    if not isinstance(note,dict):note={}
                    note["source_attempts_consumed"]=max(int(note.get("source_attempts_consumed") or 0),int(context.get("source_attempts_consumed") or 0))
                    conn.execute("UPDATE tasks SET note=? WHERE id=? AND processing_state='research_running'",(json.dumps(note,ensure_ascii=False),item["task_id"]))
                    conn.commit()
                    import prospect_web_search as SEARCH
                    prefetch,cached_pages=INDEPENDENT.collect(context,
                        reserve=lambda url:_reserve_prefetch_source(conn,item,url),searcher=SEARCH.search)
                    _record_prefetch_packet(conn,item,prefetch)
                    context={**context,"crm_independent_research":prefetch,
                        "remaining_source_attempts":max(0,int(context.get("remaining_source_attempts") or 0)-len(prefetch["attempts"]))}
                if selected_profile:
                    pin=AI._PINNED_PROFILE.set(selected_profile)
                    loop=agent_plan.runtime._research_loop if agent_plan else None
                    previous_reserve=loop.source_reserve if loop else None
                    if loop:
                        def reserve_gateway(req,info):
                            return (previous_reserve(req,info) is True
                                    and _gateway_source_reserve(item,context,req,info))
                        loop.source_reserve=reserve_gateway
                    try:
                        if selected_profile.get("kind")=="antigravity":
                            import antigravity_business_runtime as NATIVE_RUNTIME
                            from antigravity_worker_budget import ProspectSourceAccount
                            native_account=ProspectSourceAccount(conn,item,context,owner_user_id)
                            with NATIVE_RUNTIME.source_accounting(native_account):
                                result=AI.research_prospect_business(context)
                        else:
                            result=AI.research_prospect_business(context)
                    finally:
                        if loop:loop.source_reserve=previous_reserve
                        AI._PINNED_PROFILE.reset(pin)
                else:
                    result = (provider or AI.research_prospect_business)(context)
                phase='verification'
                if not isinstance(result, dict):
                    raise ValueError('provider result must be a JSON object')
                remaining=int(context.get('remaining_source_attempts') or 0)
                rows=result.get('evidence') or []
                if not isinstance(rows,list):raise ValueError('invalid evidence array')
                if agent_plan is not None:
                    verification=agent_plan.verify_prospect(result,str(item.get("domain") or ""),str(item.get("name") or ""))
                elif native_account is not None:
                    import antigravity_crm_route as NATIVE_ROUTE
                    from html import escape
                    audit=result.get("_provider_audit") or {}
                    if audit.get("provider_profile_id")!="antigravity-neon":
                        raise AI.ProviderResultUncertain("Neon 研究任务回执模型不符")
                    receipt_id=audit.get("result_receipt_id")
                    native_receipt=NATIVE_RUNTIME.load_prospect_originals(
                        AI.RUNTIME_SETTINGS_PATH,receipt_id,
                        NATIVE_ROUTE.build_scope("research_prospect_business_v2",context),rows)
                    native_account.assert_settled(receipt_id,native_receipt["read_attempts"])
                    originals={}
                    for row in native_receipt["originals"]:
                        for key_url in (row.get("url"), row.get("final_url")):
                            if key_url:
                                originals[key_url]=row["excerpt"]
                                originals[key_url.rstrip("/")]=row["excerpt"]
                                originals[NATIVE_RUNTIME._canonical_url(key_url)]=row["excerpt"]
                    def _orig_lookup(u):
                        return (originals.get(u) or originals.get(str(u or "").rstrip("/"))
                                or originals.get(NATIVE_RUNTIME._canonical_url(u)))
                    fetch_saved=lambda url:"<p>"+escape(_orig_lookup(url) or "")+"</p>"
                    scoped=[r for r in rows if isinstance(r,dict) and _orig_lookup(r.get("source_url")) is not None]
                    verification=EVIDENCE_VERIFY.verify(str(item.get("domain") or ""),scoped,
                        fetcher=fetch_saved,dns_checker=lambda host:None,max_sources=len(native_receipt["originals"]))
                    verification["source_attempts"]=0
                    verification["native_source_attempts_reserved"]=native_receipt["read_attempts"]
                    verification["rejected"] += [{"url":str(r.get("source_url") or "")[:300],
                        "reason":"not_in_native_original_receipt"} for r in rows if isinstance(r,dict)
                        and _orig_lookup(r.get("source_url")) is None]
                    verification["secondary"]=EVIDENCE_VERIFY.verify_secondary(
                        str(item.get("name") or ""),str(item.get("domain") or ""),scoped,
                        fetcher=fetch_saved,dns_checker=lambda host:None,max_sources=len(native_receipt["originals"]))
                    verification["secondary"]["source_attempts"]=0
                elif prefetch is not None:
                    # Re-check the model's quote against the actual fetched
                    # original, not the model's text. Source attempts already
                    # reserved durably; no second HTTP fetch or double count.
                    scoped=[r for r in rows if isinstance(r,dict) and r.get("source_url") in cached_pages]
                    verification=EVIDENCE_VERIFY.verify(str(item.get('domain') or ''),scoped,
                        fetcher=lambda url:cached_pages[url],dns_checker=lambda host:None,
                        max_sources=len(cached_pages))
                    verification["source_attempts"]=0
                    verification["crm_prefetch_attempts"]=prefetch["attempts"]
                    verification["crm_prefetch_search_status"]=prefetch.get("search_status")
                    verification["rejected"] += [{"url":str(r.get("source_url") or "")[:300],"reason":"not_in_fetched_original_packet"}
                        for r in rows if isinstance(r,dict) and EVIDENCE_VERIFY._safe_official_url(str(item.get("domain") or ""),str(r.get("source_url") or "")) and r.get("source_url") not in cached_pages]
                elif verifier is None:
                    verification=EVIDENCE_VERIFY.verify(str(item.get('domain') or ''),rows,
                                                        max_sources=min(4,remaining))
                else:
                    verification=verifier(str(item.get('domain') or ''),rows)
                remaining=max(0,remaining-int(verification.get('source_attempts') or 0))
                if agent_plan is not None or native_account is not None:
                    pass # verified against the same authorized originals above
                elif secondary_verifier is not None:
                    verification['secondary']=secondary_verifier(str(item.get('name') or ''),str(item.get('domain') or ''),rows)
                elif verifier is None:
                    secondary_rows=rows
                    if prefetch is not None:
                        # An HTTP model cannot discover new external URLs by
                        # itself. Only already supplied public secondary leads
                        # are eligible for an independent fresh source check.
                        allowed={r.get("source_url") for r in context.get("secondary_public_references",[]) if isinstance(r,dict)}
                        secondary_rows=[r for r in rows if isinstance(r,dict) and r.get("source_url") in allowed]
                    verification['secondary']=EVIDENCE_VERIFY.verify_secondary(
                        str(item.get('name') or ''),str(item.get('domain') or ''),secondary_rows,
                        max_sources=min(4,remaining))
                phase='persistence'
                persistence = _persist(conn, item, result, verification=verification)
                status = ('verified_original_source_review'
                          if verification.get('verified_count') else
                          'unverified_research_review')
            except Exception as exc:
                conn.rollback()
                cause=exc.__cause__
                if phase=='provider' and (isinstance(exc,AI.ProviderQuotaError) or
                        (isinstance(exc,AI.ProviderPausedError) and (
                        cause is None or isinstance(cause,AI.RECEIPTS.CircuitPausedNoCall)))):
                    persistence=_defer_known_no_call_or_uncertain(conn,item,reason='provider_paused_no_call')
                    status='provider_paused_no_call'
                elif (phase == 'persistence' or isinstance(exc,AI.ProviderResultUncertain) or isinstance(cause,
                        (AI.RECEIPTS.OutcomeUncertain,AI.RECEIPTS.DuplicatePending))):
                    persistence=_defer_known_no_call_or_uncertain(conn,item,
                         reason='provider_or_result_persistence_uncertain',uncertain=True)
                    status='result_uncertain_needs_human'
                else:
                    persistence = _persist(conn, item, {}, failure=type(exc).__name__)
                    status = 'retry_or_human'
            conn.commit()
            if budget_run:
                POST.finish_canary_round(conn,budget_run,budget_item,
                    'researched' if status=='verified_original_source_review' else 'waiting',status)
            processed.append({'task_id': item['task_id'],
                              'customer_id': item['customer_id'], 'status': status,
                              'processing_state':persistence['state'],
                              'next_action':persistence['handoff'],
                              'provider_audit_id':persistence.get('provider_audit_id'),
                              'new_verified_evidence_count':persistence.get('new_verified_evidence_count',0)})
    finally:
        conn.close()
    return {'enabled': True, 'processed': len(processed), 'items': processed,
            'outbound_created': 0, 'approved': False, 'sent': False}
