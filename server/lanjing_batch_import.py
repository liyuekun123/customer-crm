"""LJ-04 atomic, audited, explicitly confirmed history import. No outbound."""
from __future__ import annotations
import json
import uuid
from datetime import datetime, timezone
from customer_knowledge_service import history, _connect
from contextlib import closing
from lanjing_workspace_service import WorkspaceError, _open, next_lanjing_customer_id

MAX_BATCH=20

def _identities(values):
    if not isinstance(values,list) or not 1<=len(values)<=MAX_BATCH:
        raise WorkspaceError('Select between 1 and 20 historical identities')
    if any(not isinstance(v,str) or not v.startswith('KID:CUS-') or not v[8:].isdigit() for v in values):
        raise WorkspaceError('Exact historical identity IDs required')
    if len(values)!=len(set(values)):
        raise WorkspaceError('Duplicate identity in batch')
    return values

def _facts(values, knowledge_file=None):
    return [(identity,history(identity,database=knowledge_file,max_evidence=15)) for identity in _identities(values)]

def _hold(facts):
    from lanjing_country_only_policy import country_blocked
    country=str(facts['company'].get('country') or '').strip().casefold()
    return not country or country_blocked(country)

def preview(identities, *, knowledge_file=None):
    result=[]
    for identity,facts in _facts(identities,knowledge_file):
        result.append({'identity_id':identity,'legacy_customer_id':facts['company']['legacy_customer_id'],
                       'name':facts['company']['name'],'domain':facts['company']['domain'],
                       'country':facts['company']['country'],'requires_manual_review':_hold(facts),
                       'historical_product_mentions':facts['historical_product_mentions'][:8],
                       'historical_evidence_count':len(facts['evidence']),
                       'lanjing_relation':'not_contacted','outbound_enabled':False})
    return {'ok':True,'preview_only':True,'requires_explicit_confirmation':True,'items':result,'count':len(result)}

def import_selected(identities, *, confirmed=False, knowledge_file=None, dbfile=None):
    if confirmed is not True:
        raise WorkspaceError('Explicit human confirmation required')
    candidates=_facts(identities,knowledge_file)
    return _import_candidates(candidates,dbfile=dbfile)


def all_target_candidates(*, knowledge_file=None):
    """The entire frozen customer population, not the paginated search results."""
    with closing(_connect(knowledge_file)) as conn:
        identities=[r[0] for r in conn.execute('SELECT identity_id FROM customer_identity ORDER BY identity_id')]
    if not identities:
        raise WorkspaceError('Historical target population is empty')
    return [(identity,history(identity,database=knowledge_file,max_evidence=15)) for identity in identities]


def import_all_targets(*, confirmed=False, knowledge_file=None, dbfile=None):
    """Explicit user authorization for all targets; never activates a channel.

    Separate from the 20-item manual selection endpoint. All companies are
    committed atomically, while existing Lanjing progress is left untouched.
    """
    if confirmed is not True:
        raise WorkspaceError('Explicit confirmation of all historical targets required')
    return _import_candidates(all_target_candidates(knowledge_file=knowledge_file),
                              dbfile=dbfile,operator='user_all_targets')


def _import_candidates(candidates, *, dbfile=None, operator='authenticated_CRM_human'):
    identities=[identity for identity,_ in candidates]
    now=datetime.now(timezone.utc).isoformat()
    batch_id='LJB-'+uuid.uuid4().hex[:20]
    conn=_open(writable=True,dbfile=dbfile)
    try:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('''CREATE TABLE IF NOT EXISTS lanjing_import_batches (
            batch_id TEXT PRIMARY KEY, confirmed_by TEXT NOT NULL, confirmed_at TEXT NOT NULL,
            requested_identities_json TEXT NOT NULL, created_count INTEGER NOT NULL,
            existing_count INTEGER NOT NULL, status TEXT NOT NULL, results_json TEXT NOT NULL)''')
        results=[]
        for identity,facts in candidates:
            company=facts['company']; old_id=company['legacy_customer_id']
            existing=conn.execute('''SELECT c.id,c.name,c.status,c.excluded FROM lanjing_history_links l
                JOIN customers c ON c.id=l.lanjing_customer_id WHERE l.legacy_customer_id=?''',(old_id,)).fetchone()
            if existing:
                results.append({'existing':True,'account':dict(existing)})
                continue
            if not company['name']:
                raise WorkspaceError('Historical company name missing: '+identity)
            norm=''.join(ch for ch in company['name'].lower() if ch.isalnum())
            collision=conn.execute('''SELECT c.id FROM customers c LEFT JOIN lanjing_history_links l
                ON l.lanjing_customer_id=c.id WHERE l.legacy_customer_id IS NULL AND
                (c.norm_name=? OR (?<>'' AND lower(c.domain)=lower(?))) LIMIT 1''',
                (norm,company.get('domain') or '',company.get('domain') or '')).fetchone()
            if collision:
                raise WorkspaceError('Unlinked Lanjing identity requires review: '+str(collision[0]))
            hold=_hold(facts)
            cid=next_lanjing_customer_id(conn, old_id)
            conn.execute('''INSERT INTO customers
                (id,name,norm_name,domain,country,customer_type,status,excluded,exclude_reason,
                 source_primary,source_ref,first_touch_at,last_touch_at,owner,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (cid,company['name'],norm,
                 company['domain'],company['country'],company['customer_type'],
                 '待人工审核' if hold else '待开发',int(hold),
                 '需审查洛可历史联系限制（不代表澜晶已接触）' if hold else None,
                 'shared_knowledge_luoke','LUOKE:'+old_id,None,None,'Alex Li',now,now))
            shared_id='LUK-'+old_id
            conn.execute('''INSERT INTO lanjing_history_links
                (lanjing_customer_id,legacy_customer_id,shared_identity_id,verified_at,verified_by,linked_at)
                VALUES(?,?,?,?,?,?)''',(cid,old_id,shared_id,now,operator,now))
            for evidence in facts['evidence'][:15]:
                conn.execute('''INSERT INTO lanjing_knowledge_usage_log
                    (customer_id,shared_identity_id,legacy_evidence_ref,action,used_at,reviewer)
                    VALUES(?,?,?,?,?,?)''',
                    (cid,shared_id,evidence['evidence_id'],'account_created_with_legacy_background',now,operator))
            results.append({'existing':False,'account':{'id':cid,'name':company['name'],
                'status':'待人工审核' if hold else '待开发','excluded':int(hold),'legacy_customer_id':old_id}})
        created=sum(not r['existing'] for r in results)
        conn.execute('''INSERT INTO lanjing_import_batches
            (batch_id,confirmed_by,confirmed_at,requested_identities_json,created_count,existing_count,status,results_json)
            VALUES(?,?,?,?,?,?,?,?)''',
            (batch_id,operator,now,json.dumps(identities),created,len(results)-created,
             'committed',json.dumps(results,ensure_ascii=False)))
        conn.commit()
        return {'ok':True,'batch_id':batch_id,'results':results,'count':len(results),
                'created':created,'existing':len(results)-created,'sent':False,'queued':False,
                'historical_business_progress_imported':False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
