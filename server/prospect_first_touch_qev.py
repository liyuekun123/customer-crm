"""Persist the exact pre-writer QEV dependency on the original prospect task.
Uses existing task/audit storage; never approves, sends or invokes paid QEV.
"""
from __future__ import annotations
import json
from collections import Counter
from db import now_str
import services as SV
import quickemailverification_service as Q
import prospect_first_touch_v3 as FT
import task_gate_service as G

ACTOR='prospect_first_touch_qev_v1'
PREFIX='v3_qev_dependency='
WAIT={'qev_verification_pending','qev_verification_running','qev_mx_check_running','qev_mx_retry','qev_queued','qev_retry','qev_verifying','qev_mx_checking','qev_api_key_missing'}
FAIL={'qev_blocked','qev_mx_blocked','qev_email_syntax_invalid','qev_uncertain','qev_attempt_recorded_manual_review','historical_reachability_requires_review'}

def dependency(task):
    for line in reversed(str(task['note'] or '').splitlines()):
        if line.startswith(PREFIX):
            try:return json.loads(line[len(PREFIX):])
            except (TypeError,ValueError):return None
    return None

def active(task):
    d=dependency(task)
    # Any later operator note/state change requires fresh human review.
    last=str(task['note'] or '').rstrip().splitlines()
    return d if last and last[-1].startswith(PREFIX) and d and d.get('state') in {'waiting','review','alternative'} else None

def table(conn,name):
    from database_access import table_exists
    return table_exists(conn,name)

def _record(conn,t,d,state,reason,*,repository=None):
    prev=dependency(t)
    payload={**d,'state':state,'reason':reason}
    if prev==payload:return False
    stamp=now_str()
    if repository is not None:
        if repository.conn is not conn:raise ValueError("QEV dependency connection mismatch")
        changed=repository.record(t,payload,stamp)
        if changed:SV.log_change(conn,'tasks',t['id'],'qev_dependency',prev,payload,reason=reason,actor=ACTOR,evidence=payload,write_row=repository.audit)
        return bool(changed)
    if state=='resumed':
        sql="processing_state='idle',kind='action',is_send=1,requires_approval=1,worker_state='pending',next_worker_at=?,due_date=?"
        args=(stamp,stamp)
    else:
        # Pending verification and bounded alternative research are internal
        # waiting, not user-owned manual work. Review is explicit uncertainty.
        sql="processing_state=?,kind='waiting',is_send=0,requires_approval=1,worker_state='pending',next_worker_at=NULL"
        args=('needs_human' if state=='review' else 'deferred',)
    from database_access import sql_for
    nl = sql_for(conn, sqlite="char(10)", pg="chr(10)")
    changed=conn.execute(f"UPDATE tasks SET {sql},note=COALESCE(note,'')||{nl}||?,updated_at=? WHERE id=? AND status='open' AND note=? AND processing_state=? AND is_send=?",(*args,PREFIX+json.dumps(payload,ensure_ascii=False,sort_keys=True),stamp,t['id'],t['note'],t['processing_state'],t['is_send'])).rowcount
    if changed:SV.log_change(conn,'tasks',t['id'],'qev_dependency',prev,payload,reason=reason,actor=ACTOR,evidence=payload)
    return bool(changed)

def park(conn,tid,customer,contact,reason):
    t=conn.execute('SELECT * FROM tasks WHERE id=? AND customer_id=?',(tid,customer['id'])).fetchone()
    addr=Q.normalize(contact.get('email'))
    if not t or not addr or not customer.get('owner_user_id') or not FT.MARKER.search(t['note'] or '') or t['status']!='open' or t['processing_state']!='prospect_draft_running':return False
    return _record(conn,t,{'contact_id':contact['id'],'email':addr,'owner':customer.get('owner_user_id'),'addresses':[addr]},'waiting' if reason in WAIT else 'review',reason)

def _safe(conn,t,c,*,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError('First touch connection mismatch')
    return bool(c and t['status']=='open' and t['task_type']=='first_touch' and not t['is_send'] and t['processing_state'] in ('needs_human','deferred','idle') and not c['excluded'] and not c['merged_into'] and len(FT.tasks(conn,c['id'],repository=repository.procurement if repository else None))==1 and not FT.outboxes(conn,c['id'],repository=repository.procurement if repository else None) and not FT.communication(conn,c['id'],repository=repository.procurement if repository else None) and not (repository.open_task_gate(t['id']) if repository else G.current_gate(conn,t['id'])) and (not t['lease_until'] or t['lease_until']<=now_str()) and FT.CLS.automatic_outreach_guard(conn,c['id'],repository=repository.lifecycle if repository else None)['allowed'])

def _legacy(conn,t,c,*,repository=None):
    # Exact old automatic preflight failure only. No manual hold or uncertain writer receipt.
    if dependency(t) or t['processing_state'] not in ('needs_human','deferred') or not (t['note'] or '').rstrip().endswith('v3_first_touch_result=pre_provider_admission'):return None
    marker=FT.MARKER.search(t['note'] or '')
    if not marker:return None
    gates=repository.humans(c["id"],'agent_source=prospect:'+marker.group(1)+':initial-blocked\n原因：qev_%',pattern=True) if repository else conn.execute("SELECT * FROM tasks WHERE customer_id=? AND status='open' AND task_type='human_review' AND note LIKE ?",(c['id'],'agent_source=prospect:'+marker.group(1)+':initial-blocked\n原因：qev_%')).fetchall()
    if len(gates)!=1:return None
    h=gates[0]; reason=(h['note'] or '').splitlines()[1].removeprefix('原因：')
    if reason not in WAIT|FAIL or (repository.open_task_gate(h['id']) if repository else G.current_gate(conn,h['id'])):return None
    tail=(h['note'] or '').splitlines()[2:]
    if tail not in ([],['这不是发送授权。处理完缺口后再由 Agent 重新准备待审批草稿。']):return None
    if (repository.provider_called(c["id"],h["created_at"]) if repository else conn.execute("SELECT 1 FROM provider_call_audit WHERE customer_id=? AND task_name='generate_initial_outreach_v1' AND started_at>=? LIMIT 1",(c['id'],h['created_at'])).fetchone()):return None
    contacts=repository.verification_contacts(c['id']) if repository else conn.execute("SELECT ct.* FROM contacts ct JOIN crm_qev_verifications q ON lower(trim(ct.email))=q.email WHERE ct.customer_id=?",(c['id'],)).fetchall()
    if len(contacts)!=1:return None
    ct=contacts[0]
    d={'contact_id':ct['id'],'email':Q.normalize(ct['email']),'owner':c['owner_user_id'],'addresses':[Q.normalize(ct['email'])]}
    if not _record(conn,t,d,'waiting' if reason in WAIT else 'review',reason,repository=repository):return None
    if repository:repository.close_human(h,'QEV dependency transferred to '+t['id'])
    else:
        from database_access import sql_for
        nl = sql_for(conn, sqlite="char(10)", pg="chr(10)")
        conn.execute(f"UPDATE tasks SET status='closed',processing_state='done',done_at=?,updated_at=?,note=note||{nl}||? WHERE id=? AND status='open'",(now_str(),now_str(),'QEV dependency transferred to '+t['id'],h['id']))
    return d

def reconcile(conn,limit=30,*,repository=None):
    if not Q.required():return {}
    if repository is not None and repository.conn is not conn:raise ValueError('QEV dependency connection mismatch')
    if not (repository.identity.available('crm_qev_verifications') if repository else table(conn,'crm_qev_verifications')):return {}
    from lanjing_contact_priority import cold_referral_eligible
    from lanjing_initial_outreach_service import _contact_errors
    from prospect_procurement_first_v3 import admission
    evidence=repository.identity if repository else None
    procurement=repository.procurement if repository else None
    qev_repo=repository.qev_repo if repository else None
    def customer(cid):return repository.customer(cid) if repository else conn.execute('SELECT * FROM customers WHERE id=?',(cid,)).fetchone()
    def contact(ct,cid):return repository.contact(ct,cid) if repository else conn.execute('SELECT * FROM contacts WHERE id=? AND customer_id=?',(ct,cid)).fetchone()
    def qev(addr):return evidence.qev(addr) if evidence else conn.execute('SELECT * FROM crm_qev_verifications WHERE email=?',(addr,)).fetchone()
    def gate(addr,cid,ct):
        if repository:return repository.admit(addr,cid,ct)
        return Q.gate(conn,addr,customer_id=cid,contact_id=ct,lane='prospect_first_touch_dependency')
    def record(t,d,state,reason):return _record(conn,t,d,state,reason,repository=repository)
    counts=Counter()
    rows=repository.due() if repository else conn.execute("SELECT * FROM tasks WHERE status='open' AND task_type='first_touch' AND (note LIKE '%v3_qev_dependency=%' OR note LIKE '%v3_first_touch_result=pre_provider_admission%') ORDER BY updated_at,id").fetchall()
    for t in rows:
        if sum(counts.values())>=limit:break
        c=customer(t['customer_id'])
        if not _safe(conn,t,c,repository=repository):continue
        d=active(t)
        if not d:
            if dependency(t):continue
            d=_legacy(conn,t,c,repository=repository)
            if not d:continue
            t=repository.task(t['id']) if repository else conn.execute('SELECT * FROM tasks WHERE id=?',(t['id'],)).fetchone()
        if d['owner']!=c['owner_user_id'] or t['processing_state'] not in ('needs_human','deferred','idle') or t['is_send']:continue
        ct=contact(d['contact_id'],c['id'])
        if not ct or Q.normalize(ct['email'])!=d['email']:
            if record(t,d,'review','contact_changed_requires_review'):counts['review']+=1
            continue
        q=qev(d['email'])
        if q and q['verdict']=='invalid' and q['status']=='blocked':
            # Existing Invalid recovery exclusively owns this alternative path.
            if record(t,d,'alternative','qev_invalid_existing_recovery'):counts['alternative']+=1
            continue
        policy=Q.attempt_policy(conn,d['email'],q,repository=qev_repo)
        # Recover old timeout-review dependencies before the contact selector
        # can exclude the original address. No new verification here.
        if policy['retryable'] and not Q.assess_cached(conn,q,d['email'],customer_id=c['id'],contact_id=ct['id'],repository=evidence)['allowed']:
            if record(t,d,'waiting','qev_verification_pending'):counts['waiting']+=1
            continue
        # Respect the canonical procurement selector rather than re-ranking
        # names by MX or QEV. On terminal uncertainty a genuinely stronger
        # selected alternative can take over this exact original task.
        from prospect_procurement_first_v3 import assessment
        stage=assessment(conn,c['id'],repository=procurement,evidence=evidence)
        selected=stage.get('selected_contact_id') if stage.get('scoped') else None
        if selected and selected!=ct['id']:
            alt=contact(selected,c['id'])
            if alt and Q.normalize(alt['email']) and cold_referral_eligible(dict(alt)) and not _contact_errors(dict(alt)) and admission(conn,c['id'],dict(alt),repository=procurement,evidence=evidence)['allowed']:
                addr=Q.normalize(alt['email'])
                addresses=d.get('addresses') or [d['email']]
                if addr in addresses or len(addresses)>=3:
                    if record(t,d,'review','bounded_alternative_addresses_exhausted'):counts['review']+=1
                    continue
                next_dep={**d,'contact_id':selected,'email':addr,'previous_contact_id':ct['id'],'addresses':addresses+[addr]}
                prior=qev(addr)
                verdict=Q.assess_cached(conn,prior,addr,customer_id=c['id'],contact_id=selected,repository=evidence)
                if verdict['allowed']:
                    if record(t,next_dep,'resumed','verified_alternative_selected'):counts['resumed']+=1
                    continue
                if not prior:
                    gate(addr,c['id'],selected)
                if record(t,next_dep,'waiting','alternative_address_verification'):counts['waiting']+=1
                continue
        q=qev(d['email'])
        proof=Q.assess_cached(conn,q,d['email'],customer_id=c['id'],contact_id=ct['id'],repository=evidence)
        if proof['allowed'] and cold_referral_eligible(dict(ct)) and not _contact_errors(dict(ct)) and admission(conn,c['id'],dict(ct),repository=procurement,evidence=evidence)['allowed']:
            if record(t,d,'resumed','exact_address_verified'):counts['resumed']+=1
            continue
        paid=policy['has_attempt']
        if q and q['status'] in ('queued','retry','verifying','mx_checking','mx_retry') and (not paid or policy['retryable'] or q['status']=='verifying'):
            if record(t,d,'waiting','qev_verification_pending'):counts['waiting']+=1
        elif q is None and not paid:
            gate(d['email'],c['id'],ct['id'])
            if record(t,d,'waiting','qev_verification_pending'):counts['waiting']+=1
        else:
            # A terminal/uncertain result is not proof of Invalid. Keep it
            # on the original task, and ask the EXISTING bounded procurement
            # worker for a different evidence-backed person once per address.
            # A new terminal dependency may wake a completed research record
            # ONCE, but never reset counts, retry/deferred cooldown or active runs.
            import lanjing_procurement_contact_research_service as R
            from temporary_delivery_policy import research_paused
            if not research_paused(conn,c['id'],repository=procurement) and c['domain'] and not d.get('alternative_requested'):
                stamp=now_str()
                if repository:repository.request_research(c['id'],R.VERSION,stamp)
                else:
                    from database_access import sql_for
                    R.ensure_schema(conn)
                    conn.execute(
                        sql_for(
                            conn,
                            sqlite="""INSERT OR IGNORE INTO crm_procurement_research(customer_id,version,status,next_due_at,created_at,updated_at)
                            VALUES(?,?,'deferred',?,?,?)""",
                            pg="""INSERT INTO crm_procurement_research(customer_id,version,status,next_due_at,created_at,updated_at)
                            VALUES(%s,%s,'deferred',%s,%s,%s)
                            ON CONFLICT (customer_id) DO NOTHING""",
                        ),
                        (c['id'],R.VERSION,stamp,stamp,stamp),
                    )
                    conn.execute("""UPDATE crm_procurement_research SET status='deferred',next_due_at=?,updated_at=?
                    WHERE customer_id=? AND status IN ('done','done_no_buyer')""",(stamp,stamp,c['id']))
                d={**d,'alternative_requested':True}
            if record(t,d,'review','qev_paid_or_terminal_evidence_review'):counts['review']+=1
    return dict(counts)


def reconcile_legacy_contact_review(conn,limit=20,*,repository=None):
    """Restore only the old automatic generic prewrite gate once the current
    procurement stage has a verified business route. No model or QEV calls.
    Keep true user holds, ambiguous company links and other failures intact.
    """
    from prospect_procurement_first_v3 import enabled,assessment,admission
    from lanjing_initial_outreach_service import _contact_errors
    if not enabled():return {"restored":0,"waiting":0}
    if repository is not None and repository.conn is not conn:raise ValueError("QEV dependency connection mismatch")
    procurement=repository.procurement if repository else None
    evidence=repository.identity if repository else None
    restored=waiting=0
    for t in (repository.due(legacy=True) if repository else conn.execute("""SELECT * FROM tasks WHERE status='open' AND task_type='first_touch'
        AND is_send=0 AND processing_state='needs_human' AND note LIKE '%v3_first_touch_result=pre_provider_admission'
        ORDER BY updated_at,id""").fetchall()):
        if restored>=limit:break
        if dependency(t):continue
        c=repository.customer(t['customer_id']) if repository else conn.execute('SELECT * FROM customers WHERE id=?',(t['customer_id'],)).fetchone()
        marker=FT.MARKER.search(t['note'] or '')
        if not marker or not _safe(conn,t,c,repository=repository):continue
        note='agent_source=prospect:'+marker.group(1)+':initial-blocked\n原因：better_contact_requires_review\n这不是发送授权。处理完缺口后再由 Agent 重新准备待审批草稿。'
        h=repository.humans(c['id'],note) if repository else conn.execute("""SELECT * FROM tasks WHERE customer_id=? AND status='open' AND task_type='human_review' AND note=?""",(c['id'],note)).fetchall()
        if len(h)!=1 or (repository.open_task_gate(h[0]['id']) if repository else G.current_gate(conn,h[0]['id'])):continue
        if (repository.provider_called(c['id'],h[0]['created_at']) if repository else conn.execute("SELECT 1 FROM provider_call_audit WHERE customer_id=? AND task_name='generate_initial_outreach_v1' AND started_at>=? LIMIT 1",(c['id'],h[0]['created_at'])).fetchone()):continue
        a=assessment(conn,c['id'],repository=procurement,evidence=evidence)
        if not a.get('scoped') or not a.get('ready') or not a.get('selected_contact_id'):
            waiting+=1;continue
        ct=repository.contact(a['selected_contact_id'],c['id']) if repository else conn.execute('SELECT * FROM contacts WHERE id=? AND customer_id=?',(a['selected_contact_id'],c['id'])).fetchone()
        if not ct or _contact_errors(dict(ct)) or not admission(conn,c['id'],dict(ct),repository=procurement,evidence=evidence)['allowed']:
            waiting+=1;continue
        if not _record(conn,t,{'contact_id':ct['id'],'email':Q.normalize(ct['email']),'owner':c['owner_user_id']},'resumed','legacy_contact_review_canonical_route_ready',repository=repository):continue
        if repository:repository.close_human(h[0],'Current procurement route restored original '+t['id'])
        else:conn.execute("UPDATE tasks SET status='closed',processing_state='done',done_at=?,updated_at=?,note=note||char(10)||? WHERE id=? AND status='open'",(now_str(),now_str(),'Current procurement route restored original '+t['id'],h[0]['id']))
        restored+=1
    return {'restored':restored,'waiting':waiting}
