"""Deterministic and explainable V2 prospect scoring."""
from __future__ import annotations
import json
from db import now_str
import prospect_trade_evidence as PTE

SCORE_VERSION='v2.1'
ROLE_POINTS={'procurement':10,'supply_chain':8,'rd':8,'technical':8,'product':5,'commercial':5,'management':4,'sales_referral':2,'general':2,'unknown':0}

def calculate(conn,candidate_id:str)->dict:
    row=conn.execute('SELECT * FROM prospect_candidates WHERE id=?',(candidate_id,)).fetchone()
    if not row: raise ValueError('prospect not found')
    c=dict(row); reasons=[]; signals=[]
    matches=[dict(x) for x in conn.execute('SELECT * FROM prospect_product_matches WHERE candidate_id=?',(candidate_id,))]
    # Existing product evidence is the compatibility anchor: strong 35, medium category 25, application 15.
    product=0
    for m in matches:
        typ=m.get('match_type'); ms=int(m.get('match_score') or 0)
        pts=35 if typ=='strong' else 25 if ms>=25 else 15 if ms>=15 else 0
        product=max(product,pts)
    if product: reasons.append(f'product evidence +{product}'); signals.append('product_match')
    fit=c.get('buyer_fit') or 'unknown'; industry={'target_buyer':15,'distributor_buyer':15,'mixed_peer_buyer':8,'unknown':3,'supplier_peer':0}.get(fit,0)
    if industry: reasons.append(f'buyer fit {fit} +{industry}'); signals.append('buyer_fit:'+fit)
    country_status=c.get('country_validation_status') or 'unknown'; country_points=10 if country_status=='confirmed' else 5 if country_status=='likely' else 0
    trade=country_points
    if country_points: reasons.append(f'country evidence +{country_points}'); signals.append('country:'+country_status)
    import prospect_multisource_v3 as MS
    trade_rows=[]
    for row in conn.execute("SELECT evidence_type,metadata_json,observed_at,source_url,raw_text FROM prospect_evidence WHERE candidate_id=? AND evidence_type IN ('importyeti_trade','manual_trade_public')",(candidate_id,)):
        x=dict(row)
        try: x['metadata']=json.loads(x.pop('metadata_json') or '{}')
        except (TypeError,json.JSONDecodeError): x['metadata']={}
        x["v3_record"]=MS.validated_trade(conn,c,x)
        trade_rows.append(x)
    trade_eval=PTE.score_trade_evidence(trade_rows)
    trade=min(35,trade+int(trade_eval['trade_bonus']))
    reasons.extend(trade_eval['reasons']); signals.extend(trade_eval['signals'])
    contacts=[dict(x) for x in conn.execute("SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status IN ('accepted','verified')",(candidate_id,))]
    contact=0
    for x in contacts:
        rp=ROLE_POINTS.get(x.get('role_type') or 'unknown',0)
        cp=rp
        email=str(x.get('email') or '')
        if email and x.get('role_type') not in ('general','unknown'): cp+=5
        elif email: cp+=2
        if x.get('whatsapp'): cp+=2
        if x.get('linkedin'): cp+=1
        if x.get('phone'): cp+=1
        contact=max(contact,min(cp,18))
    if contact: reasons.append(f'accepted/verified contact +{contact}'); signals.append('qualified_contact')
    china=int(trade_eval['china_source_score']); freshness=int(trade_eval['freshness_score'])
    total=trade+product+industry+contact+china+freshness
    # Hard-risk caps preserve current safety semantics; rich contacts cannot mask these conditions.
    if fit=='supplier_peer': total=min(total,39); reasons.append('supplier_peer cap 39'); signals.append('hard_risk:supplier_peer')
    if country_status=='mismatch': total=min(total,29); reasons.append('country mismatch cap 29'); signals.append('hard_risk:country_mismatch')
    total=max(0,min(total,100)); grade='A' if total>=80 else 'B' if total>=60 else 'C' if total>=45 else 'D'
    return {'candidate_id':candidate_id,'trade_score':trade,'product_score':product,'industry_score':industry,'contact_score':contact,'china_source_score':china,'freshness_score':freshness,'total_score':total,'grade':grade,'score_reason':reasons,'score_signals':signals,'calculated_at':now_str(),'score_version':SCORE_VERSION}

def recalculate(conn,candidate_id:str)->dict:
    r=calculate(conn,candidate_id)
    conn.execute('''INSERT INTO prospect_scores(candidate_id,trade_score,product_score,industry_score,contact_score,china_source_score,freshness_score,total_score,grade,score_reason_json,score_signals_json,calculated_at,score_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO UPDATE SET trade_score=excluded.trade_score,product_score=excluded.product_score,industry_score=excluded.industry_score,contact_score=excluded.contact_score,china_source_score=excluded.china_source_score,freshness_score=excluded.freshness_score,total_score=excluded.total_score,grade=excluded.grade,score_reason_json=excluded.score_reason_json,score_signals_json=excluded.score_signals_json,calculated_at=excluded.calculated_at,score_version=excluded.score_version''',(r['candidate_id'],r['trade_score'],r['product_score'],r['industry_score'],r['contact_score'],r['china_source_score'],r['freshness_score'],r['total_score'],r['grade'],json.dumps(r['score_reason'],ensure_ascii=False),json.dumps(r['score_signals'],ensure_ascii=False),r['calculated_at'],r['score_version']))
    return r

def get_score(conn,candidate_id:str,recalculate_if_missing=True):
    row=conn.execute('SELECT * FROM prospect_scores WHERE candidate_id=?',(candidate_id,)).fetchone()
    if not row and recalculate_if_missing: return recalculate(conn,candidate_id)
    if not row:return None
    d=dict(row); d['score_reason']=json.loads(d.pop('score_reason_json') or '[]'); d['score_signals']=json.loads(d.pop('score_signals_json') or '[]'); return d
