#!/usr/bin/env python3
"""Reconcile original ledger, live contact IDs, intake provenance and DNC audit.
Read-only unless explicitly --execute-repair. No network, approval or sending.
"""
import argparse,collections,json,os,re,sqlite3,sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
REPORT=ROOT/'reports/exhibition_card_import_20261113'
DB=ROOT/'server/data/lanjing_crm.db'
os.environ['CRM_ACTIVE_COMPANY']='LANJING'
os.environ['CRM_OUTBOUND_BRAND']='lanjing'
os.environ['CRM_DB']=str(DB)
sys.path.insert(0,str(ROOT/'server'))
import lanjing_intake_trial_service as T
import quickemailverification_service as Q
import lanjing_contact_priority as P
from lanjing_qev_contact_recovery import _hard_bounced
# Explicit identity review evidence from CRM ALOK research, not a guessed
# cross-company association. Keep original provenance but do not admit route.
IDENTITY_REVIEW={'CON-0994':'Existing CRM research identifies alokindustries.com as a potentially different legal entity; original card affiliation requires verification.'}

def ro(path):
    c=sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True,timeout=15)
    c.row_factory=sqlite3.Row;c.execute('PRAGMA query_only=ON');return c

def exact_receipt(c,l,ct):
    rows=l.execute("""SELECT v.*,e.company_name,e.crm_returned_customer_id,e.crm_existing_customer_id,
                      e.source_photo_sha256 FROM vision_contacts v JOIN vision_entities e ON v.entity_key=e.entity_key
                      WHERE v.crm_returned_contact_id=? AND v.sync_status IN ('succeeded','existing')""",(ct['id'],)).fetchall()
    matches=[]
    for r in rows:
        addr=Q.normalize(ct.get('email'))
        emails={Q.normalize(x) for x in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}",r['email'] or '')}
        if (not addr or addr not in emails or str(ct.get('name') or '').strip().casefold()!=str(r['person_name'] or '').strip().casefold()
                or ct['customer_id']!=(r['crm_returned_customer_id'] or r['crm_existing_customer_id'])
                or '源联系人键：'+r['contact_key'] not in str(ct.get('notes') or '')
                or not r['source_photo_sha256'] or len(r['source_photo_sha256'])!=64):continue
        if not c.execute("""SELECT 1 FROM change_log WHERE entity='contacts' AND entity_id=? AND field='email'
            AND actor='web' AND reason=? AND lower(trim(new_value))=?""",(ct['id'],T.CARD_IMPORT_AUDIT,addr)).fetchone():continue
        matches.append(r)
    if len(matches)!=1:return None
    r=matches[0]
    return dict(customer_id=ct['customer_id'],contact_id=ct['id'],name=str(ct.get('name') or '').strip(),
                email=Q.normalize(ct['email']),source_key=r['contact_key'],company=r['company_name'],
                source_photo_sha256=r['source_photo_sha256'],identity_resolved=ct['id'] not in IDENTITY_REVIEW,
                identity_review_reason=IDENTITY_REVIEW.get(ct['id']))

def all_contact_ids(c,l):
    ids={r[0] for r in l.execute("SELECT crm_returned_contact_id FROM vision_contacts WHERE sync_status IN ('succeeded','existing') AND crm_returned_contact_id IS NOT NULL")}
    ids.update(r[0] for r in l.execute("SELECT existing_contact_id FROM vision_contacts WHERE sync_status='existing' AND existing_contact_id IS NOT NULL AND crm_returned_contact_id IS NULL"))
    ids.update(r[0] for r in c.execute("SELECT id FROM contacts WHERE notes LIKE '%历史展会名片%' OR source LIKE 'Customer Intake business card:%' AND customer_id IN (SELECT customer_id FROM crm_customer_intake WHERE notes LIKE '%EXHIBITION-ARCHIVE-ID:%')"))
    ids.update(r[0] for r in c.execute("SELECT DISTINCT entity_id FROM change_log WHERE entity='contacts' AND field='is_do_not_send' AND new_value='1' AND (reason LIKE '%名片%' OR reason LIKE '%展会%')"))
    return ids

def source_plan(c,l,ct):
    if not ct.get('email') or ct.get('source'):return None,'not_source_gap'
    if ct.get('is_do_not_send') or ct.get('verify_result') not in (None,'','待核验') or ct.get('verified_at') or ct.get('email_mx') is not None:
        return None,'verification_or_restriction'
    if T._contact_has_operator_restriction(c,ct,card_claim=True):return None,'operator_restriction'
    addr=Q.normalize(ct['email'])
    if not addr or Q.explicitly_invalid(c,addr) or _hard_bounced(c,addr) or c.execute("SELECT 1 FROM events WHERE lower(trim(coalesce(bounce_addr,'')))=? LIMIT 1",(addr,)).fetchone():
        return None,'invalid_or_bounce'
    proof=exact_receipt(c,l,ct)
    claim=T._original_claim(c,ct['customer_id'],ct)
    if not claim and not proof:return None,'source_not_proven'
    source=claim['source'] if claim else T.LEDGER_CARD_PREFIX+proof['source_key']
    reason='identity_review' if proof and not proof['identity_resolved'] else 'source_restored'
    return dict(id=ct['id'],customer_id=ct['customer_id'],source=source,proof=proof,reason=reason),reason

def repair_sources(c,l,apply=False):
    fixed=[];retained=[];requeued=[]
    for id in sorted(all_contact_ids(c,l)):
        row=c.execute('SELECT * FROM contacts WHERE id=?',(id,)).fetchone()
        if not row:continue
        ct=dict(row)
        if not ct.get('email') or ct.get('source'):continue
        plan,why=source_plan(c,l,ct)
        if not plan:
            retained.append(dict(id=id,customer_id=ct['customer_id'],reason=why));continue
        if apply:
            pending_note=T.CARD_PENDING_NOTE if why!='identity_review' else 'original_card_company_identity_pending'
            changed=c.execute("""UPDATE contacts SET source=?,verify_result='待核验',verify_note=?
                WHERE id=? AND customer_id=? AND coalesce(source,'')='' AND is_do_not_send=0
                AND email=? AND coalesce(verify_result,'') IN ('','待核验') AND email_mx IS NULL AND verified_at IS NULL""",
                (plan['source'],pending_note,id,ct['customer_id'],ct['email'])).rowcount
            if changed!=1:raise RuntimeError('source changed concurrently: '+id)
            T.SV.log_change(c,'contacts',id,'source',ct['source'],plan['source'],actor=T.LEDGER_CARD_ACTOR,
                reason=T.LEDGER_CARD_REASON if plan['source'].startswith(T.LEDGER_CARD_PREFIX) else 'Exact original supplied contact; independent verification required',
                evidence=plan['proof'])
            T.SV.log_change(c,'contacts',id,'verify_result',ct['verify_result'],'待核验',actor=T.LEDGER_CARD_ACTOR,reason='Original source restored; no verification claim')
            T.SV.log_change(c,'contacts',id,'verify_note',ct['verify_note'],pending_note,actor=T.LEDGER_CARD_ACTOR,reason='Original source restored; no verification claim')
        fixed.append({k:plan[k] for k in ('id','customer_id','source','reason')})
    if apply:
        for cid in sorted({r['customer_id'] for r in fixed if r['reason']=='source_restored'}):
            account=T._entry(c,cid)
            if not account or T.HARD_STOP.search(str(account.get('notes') or '')):continue
            candidate=T._candidate(c,account)
            if not candidate or not candidate.get('_original_first'):continue
            if T.FIRST._has_touch(c,cid) or T.FIRST._has_customer_inbound(c,cid) or T.FIRST._active_draft(c,cid) or T.FIRST._pending_whatsapp(c,cid):continue
            job=c.execute('SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?',(cid,)).fetchone()
            if not job or job['outbox_id']:continue
            allowed=job['stage'] in ('category_evidence_waiting','contact_research_pending','auto_deferred_no_contact','evidence_insufficient_no_contact','domain_research_pending','auto_deferred_no_domain','evidence_insufficient_no_domain')
            # Do not reopen arbitrary manual or provider-receipt reviews.
            if not allowed:continue
            stamp=T.now_str()
            changed=c.execute("""UPDATE crm_intake_trial_jobs SET stage='card_first_touch_pending',contact_id=?,last_error='original_card_source_restored',
                next_attempt_at=?,updated_at=? WHERE customer_id=? AND stage=? AND outbox_id IS NULL AND coalesce(last_error,'')=?""",
                (candidate['id'],stamp,stamp,cid,job['stage'],job['last_error'] or '')).rowcount
            if changed:
                T.SV.log_change(c,'crm_intake_trial_jobs',cid,'stage',job['stage'],'card_first_touch_pending',actor=T.LEDGER_CARD_ACTOR,reason='Exact original material source recovered; ordinary verification only')
                requeued.append(cid)
    return dict(eligible=fixed,retained=retained,requeued=requeued)

def audit(c,l):
    ids=all_contact_ids(c,l)
    rows=[dict(r) for i in sorted(ids) for r in c.execute('SELECT * FROM contacts WHERE id=?',(i,))]
    companies={r[0] for r in l.execute('SELECT customer_id FROM daily_company_import WHERE customer_id IS NOT NULL')}
    companies.update(r[0] for r in c.execute("SELECT customer_id FROM crm_customer_intake WHERE notes LIKE '%EXHIBITION-ARCHIVE-ID:%'"))
    refs=[r[0] for r in l.execute("SELECT coalesce(crm_returned_contact_id,existing_contact_id) FROM vision_contacts WHERE sync_status IN ('succeeded','existing')")]
    conflicts=[dict(r) for r in l.execute("SELECT contact_key,sync_status,failure_or_block_reason FROM vision_contacts WHERE sync_status IN ('needs_review','conflict')")]
    holds=T.repair_card_import_holds(c)
    gaps=repair_sources(c,l)
    drafts=[]
    for cid in sorted(companies):
        account=c.execute('SELECT * FROM customers WHERE id=?',(cid,)).fetchone()
        if not account:continue
        for m in c.execute("""SELECT e.id,e.contact_id,e.to_addr,e.review_held_at FROM email_outbox e
            JOIN tasks t ON t.id=e.task_id WHERE e.customer_id=? AND t.task_type='first_touch'
            AND e.status='awaiting_approval' AND e.approval_status='awaiting_approval'""",(cid,)):
            if T.FIRST._has_touch(c,cid):continue
            picked=T._candidate(c,dict(account))
            if picked and picked.get('_original_first') and picked['id']!=m['contact_id']:
                drafts.append(dict(id=m['id'],customer_id=cid,held=bool(m['review_held_at']),original_contact_id=picked['id']))
    return dict(companies=len(companies),contact_union=len(rows),
        missing_companies=sorted(i for i in companies if not c.execute('SELECT 1 FROM customers WHERE id=?',(i,)).fetchone()),
        missing_synced_contact_refs=[i for i in refs if not i or not c.execute('SELECT 1 FROM contacts WHERE id=?',(i,)).fetchone()],
        missing_union_contact_ids=sorted(ids-{r['id'] for r in rows}),
        state_counts=dict(collections.Counter(('no_email' if not r['email'] else str(r['verify_result'] or 'missing_verification'))+(':held' if r['is_do_not_send'] else ':not_held') for r in rows)),
        erroneous_holds=holds['eligible'],retained_holds=holds['retained'],
        source_gaps=gaps['eligible']+gaps['retained'],identity_review=[dict(id=r['id'],customer_id=r['customer_id'],reason=IDENTITY_REVIEW[r['id']]) for r in rows if r['id'] in IDENTITY_REVIEW and r.get('verify_note')=='original_card_company_identity_pending'],
        mismatched_pending_drafts=drafts,unresolved_import_rows=conflicts,
        local_time=T.now_str())

def main():
    p=argparse.ArgumentParser();p.add_argument('--execute-repair',action='store_true');p.add_argument('--report',action='store_true');args=p.parse_args()
    l=ro(REPORT/'crm_sync_ledger.sqlite3')
    c=sqlite3.connect(str(DB),timeout=15) if args.execute_repair else ro(DB);c.row_factory=sqlite3.Row
    try:
        if args.execute_repair:
            c.execute('PRAGMA foreign_keys=ON');c.execute('BEGIN IMMEDIATE')
            T.FIRST._scope(c)
            result=dict(hold_repair=T.repair_card_import_holds(c,apply=True),source_repair=repair_sources(c,l,apply=True))
            result['replacement_claims']=T.reconcile_named_priority_existing_reviews(c,limit=10)
            c.commit()
            result['audit']=audit(c,l)
        else:result=audit(c,l)
        if args.report or args.execute_repair:
            path=REPORT/('card_crm_repair_followup_20261127.json' if args.execute_repair else 'card_crm_crosscheck_latest.json')
            tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8');tmp.replace(path)
        print(json.dumps(result,ensure_ascii=False))
    except BaseException:
        c.rollback();raise
    finally:c.close();l.close()
if __name__=='__main__':main()
