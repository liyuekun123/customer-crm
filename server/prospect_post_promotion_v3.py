"""V3-owned post-promotion business evidence / procurement handoff.
Reuses existing tasks, production official-page researcher and budget ledger.
No implicit contact, copy, approval or sending authority.
"""
from __future__ import annotations
import datetime as dt
import json
import os
import prospect_product_readiness_v3 as PRODUCT
import prospect_category_production as CATEGORY
import prospect_research_v2_worker as V2
import prospect_first_touch_v3 as FT
import prospect_procurement_first_v3 as STAGE
import prospect_discovery_service as DISCOVERY
from db import now_str,IdGen
import services as SV

TYPE="prospect_post_promotion_v3"
DUE="v3_business_evidence_due"
RUNNING="v3_business_evidence_running"
REVIEW="v3_business_evidence_review"
WAIT="v3_procurement_wait"
MAX_ATTEMPTS=2

def enabled():
    return STAGE.enabled() and os.environ.get("CRM_PROSPECT_POST_PROMOTION_V3")=="1"

def evidence(conn,cid,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    link=STAGE.linked(conn,cid,repository=repo)
    if not link:return {"ready":False,"reason":"promotion_link_unverified","refs":[]}
    p=dict(repo._lookup("post_candidate",*(link["id"],)).fetchone())
    c=dict(repo._lookup("post_customer",*(cid,)).fetchone())
    domain=PRODUCT.host(p.get("domain") or p.get("website"))
    if not domain or PRODUCT.host(c.get("domain"))!=domain:return {"ready":False,"reason":"identity_domain_mismatch","refs":[]}
    quality=DISCOVERY.company_identity_quality(p.get("company_name"),domain)
    if quality.get("suspicious") or p.get("country_validation_status")!="confirmed" or p.get("buyer_fit") not in {"target_buyer","distributor_buyer"}:
        return {"ready":False,"reason":"identity_or_buyer_fit_unconfirmed","refs":[]}
    pages=PRODUCT.original_pages(conn,p,repository=repo)
    semantic=PRODUCT.semantic_verdict(conn,p,pages,repository=repo)
    if semantic and semantic["decision"]=="nonbuyer":
        return {"ready":False,"reason":"source_bound_nonbuyer_conflict","refs":[]}
    grade=PRODUCT.grade_profile(conn,p,pages=pages,repository=repo)
    category,_=CATEGORY._evidence(conn,p["id"],domain,include_downstream=True,repository=repo)
    refs=grade["official_grade_evidence"] or category or (semantic["refs"] if semantic and semantic["decision"]=="relevant_buyer" else [])
    if not refs:
        import shared_business_evidence as SHARED
        independent=SHARED.stored(conn,c,repository=repo)
        if independent["ready"]:
            return {"ready":True,"reason":"independent_business_category_corroborated",
                "refs":[{"source_url":x["source_url"],"category":", ".join(independent["categories"]),"source_type":x["source_type"]} for x in independent["sources"]]}
    return {"ready":bool(refs),"reason":"verified_grade_evidence" if grade["explicit_grade_verified"] else "source_bound_business_category" if refs else "missing_official_business_evidence",
            "refs":[{k:x.get(k) for k in ("source_url","evidence_id","category","product_code") if x.get(k)} for x in refs[:6]]}

def actors(conn,cid):
    link=STAGE.linked(conn,cid)
    if not link:return set()
    return {x[0] for x in conn.execute("""SELECT actor FROM change_log WHERE entity='prospect_candidates'
        AND entity_id=? AND field='discovery_status' AND new_value='promoted_to_crm'""",(link["id"],))}

def _has_bound_active_outbox(conn,task_id):
    """Never close a task while an active outbox draft/schedule is bound to it."""
    if not task_id:return False
    row=conn.execute("""SELECT 1 FROM email_outbox
        WHERE task_id=? AND status IN ('draft','awaiting_approval','approved','scheduled','sending')
        LIMIT 1""",(task_id,)).fetchone()
    return bool(row)

def plan(conn,t,*,repository=None):
    cid=t["customer_id"]
    if V2.cohort_allows(cid):return {"action":"preserve_v2_canary"}
    if _has_bound_active_outbox(conn,t.get("id")):return {"action":"preserve_bound_outbox"}
    if not STAGE.linked(conn,cid,repository=repository):return {"action":"hold_unlinked"}
    if FT.communication(conn,cid,repository=repository) or FT.outboxes(conn,cid,repository=repository) or FT.tasks(conn,cid,repository=repository):
        return {"action":"retire_redundant","reason":"existing_communication_outbox_or_initial_task"}
    e=evidence(conn,cid,repository=repository)
    return {"action":"procurement" if e["ready"] else "business_research",**e}

def candidates(conn):
    return [dict(x) for x in conn.execute("""SELECT t.* FROM tasks t JOIN customers c ON c.id=t.customer_id
        WHERE t.status='open' AND c.source_primary='Prospect Discovery'
        AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
        AND t.task_type='prospect_business_research_v2'
        AND t.processing_state IN ('research_due','research_retry_due')
        AND (t.lease_until IS NULL OR t.lease_until='' OR t.lease_until<=?)
        ORDER BY t.created_at,t.id""",(now_str(),))]

def preview(conn):
    return [{"task_id":t["id"],"customer_id":t["customer_id"],**plan(conn,t)} for t in candidates(conn)]

def transition(conn,t,state,reason,*,close=False,refs=None,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    stamp=now_str()
    old=t.get("processing_state")
    if close:
        repo._lookup("post_close",*(stamp,stamp,"V3 post-promotion: "+reason,t["id"]))
    else:
        repo._lookup("post_transition",*(TYPE,state,stamp if state==DUE else None,stamp,
           "V3 晋升后：企业证据补充" if state in {DUE,RUNNING,REVIEW} else "V3 晋升后：采购联系人研究及核验",
           "V3 post-promotion: "+reason,t["id"]))
    SV.log_change(conn,"tasks",t["id"],"post_promotion_v3",old,"closed" if close else state,
                  reason=reason,actor="prospect_post_promotion_v3",evidence={"refs":refs or []},write_row=repo.audit_row)

def migrate_one(conn,t,*,repository=None):
    p=plan(conn,t,repository=repository);a=p["action"]
    if a in {"preserve_v2_canary","preserve_bound_outbox"}:return p
    if a=="retire_redundant":transition(conn,t,"done",p["reason"],close=True,repository=repository)
    elif a=="procurement":
        STAGE.seed(conn,t["customer_id"],repository=repository)
        transition(conn,t,WAIT,p["reason"],refs=p.get("refs"),repository=repository)
    elif a=="business_research":
        state=REVIEW if p["reason"] in {"identity_domain_mismatch","identity_or_buyer_fit_unconfirmed","source_bound_nonbuyer_conflict"} else DUE
        transition(conn,t,state,p["reason"],refs=p.get("refs"),repository=repository)
    else:transition(conn,t,REVIEW,"promotion_link_unverified",repository=repository)
    return p

def reconcile(conn,limit=50):
    if not enabled():return {"enabled":False}
    from collections import Counter
    counts=Counter()
    for t in [x for x in candidates(conn) if not V2.cohort_allows(x["customer_id"])][:limit]:
        p=migrate_one(conn,t);counts[p["action"]]+=1
    # No re-creation of a draft: existing category or initial route is authoritative.
    rows=[dict(x) for x in conn.execute("""SELECT t.* FROM tasks t WHERE t.task_type=? AND t.status='open'
        AND t.processing_state IN (?,?,?) ORDER BY t.updated_at,t.id""",(TYPE,WAIT,DUE,REVIEW))]
    changed=0
    for t in rows:
        if changed>=limit:break
        cid=t["customer_id"]
        if _has_bound_active_outbox(conn,t.get("id")):
            counts["preserved_bound_outbox"]+=1;continue
        if FT.communication(conn,cid) or FT.outboxes(conn,cid) or FT.tasks(conn,cid):
            transition(conn,t,"done","existing_communication_outbox_or_initial_task",close=True);counts["retired_after_handoff"]+=1;changed+=1;continue
        e=evidence(conn,cid)
        if not e["ready"]:
            if t["processing_state"]==WAIT:
                transition(conn,t,DUE if e["reason"]=="missing_official_business_evidence" else REVIEW,e["reason"]);changed+=1
            continue
        if t["processing_state"] in {DUE,REVIEW}:
            transition(conn,t,WAIT,e["reason"],refs=e["refs"]);counts["evidence_reused"]+=1;changed+=1
        STAGE.seed(conn,cid)
        a=STAGE.assessment(conn,cid)
        # Human category approvals retain their existing category-specific
        # first-touch worker, which also enforces procurement-first admission.
        if a["ready"] and actors(conn,cid)&FT.AUTO_ACTORS and not PRODUCT.research_only_admission(conn,cid):
            link=STAGE.linked(conn,cid)
            if FT.promote_next_action(conn,cid,link["id"],t["id"],actor="daily_acquisition",category_mode=False,research_only=False)=="first_touch":
                counts["converted_to_first_touch"]+=1;changed+=1
    return {"enabled":True,"counts":dict(counts),"sent":False}

def blocks_business(conn,cid,*,repository=None):
    if repository is not None:
        if repository.conn is not conn:raise ValueError("Post-promotion connection mismatch")
        return enabled() and bool(repository.row("procurement_business_block",cid,TYPE,DUE,RUNNING,REVIEW))
    return enabled() and bool(conn.execute("""SELECT 1 FROM tasks WHERE customer_id=? AND task_type=?
        AND status='open' AND processing_state IN (?,?,?) LIMIT 1""",(cid,TYPE,DUE,RUNNING,REVIEW)).fetchone())

def reserve_canary_round(conn,customer_id,task_id):
    """Charge new V2 business/contact rounds to the SAME prospect daily
    budget; cached preflight never calls this. Off for legacy test rollout.
    Returns (run_id, item), or (None,None) on budget denial.
    """
    import prospect_research_continuity as B
    import account_limit_config as C
    if not enabled():return (None,{"unmetered_legacy_canary":True})
    p=STAGE.linked(conn,customer_id)
    if not p or not C.enabled(conn):return (None,None)
    item={"source_ref":p["id"],"state":"deep_research","task_id":task_id}
    if not B.eligible_items(conn,[item]):return (None,None)
    run=IdGen(conn,"agent_work_runs","AWR").next()
    conn.execute("INSERT INTO agent_work_runs(id,status,requested_limit,actor,started_at,result_json) VALUES(?,'running',1,'prospect_v2_canary',?,'{}')",(run,now_str()))
    conn.commit()
    reserved=B.reserve(conn,run,item)
    if not reserved:
        conn.execute("UPDATE agent_work_runs SET status='completed',finished_at=? WHERE id=?",(now_str(),run))
        conn.commit()
        return (None,None)
    return run,reserved

def finish_canary_round(conn,run,item,status,reason):
    if not run:return
    result={"item":item,"status":status,"reason":reason,"research":{"action":"v2_canary_research_round"}}
    conn.execute("UPDATE agent_work_runs SET status='completed',finished_at=?,result_json=? WHERE id=?",
        (now_str(),json.dumps({"prospect_budget_ledger":1,"results":[result]},ensure_ascii=False),run))
    conn.commit()

def run_due(conn,*,limit=1,fetch=None):
    """One bounded supplement per cycle, persisted budget before network.
    Existing V2 AI research remains canary-only; no new paid AI lane.
    """
    if not enabled():return {"enabled":False}
    import prospect_research_continuity as B
    import prospect_website_research as WEB
    import account_limit_config as C
    rows=[dict(x) for x in conn.execute("""SELECT t.*,p.id candidate_id,p.website,p.domain
        FROM tasks t JOIN customers c ON c.id=t.customer_id JOIN prospect_candidates p ON p.id=c.source_ref AND p.crm_customer_id=c.id
        WHERE t.task_type=? AND t.status='open' AND t.processing_state=? AND c.excluded=0
        AND COALESCE(c.merged_into,'')='' AND p.discovery_status='promoted_to_crm'
        AND (t.next_worker_at IS NULL OR t.next_worker_at<=?)
        ORDER BY t.next_worker_at,t.created_at,t.id""",(TYPE,DUE,now_str()))]
    # Interrupted fetches are uncertain, never immediately repeated.
    cutoff=(dt.datetime.fromisoformat(now_str())-dt.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    for t in [dict(x) for x in conn.execute("SELECT * FROM tasks WHERE task_type=? AND status='open' AND processing_state=? AND updated_at<?",(TYPE,RUNNING,cutoff))]:
        transition(conn,t,REVIEW,"business_research_result_uncertain")
    conn.commit()
    results=[]
    for t in rows:
        if len(results)>=limit:break
        if not C.enabled(conn):break # production budget is mandatory
        if int(t.get("attempt_index") or 0)>=MAX_ATTEMPTS:
            transition(conn,t,REVIEW,"bounded_business_research_exhausted");conn.commit();continue
        if evidence(conn,t["customer_id"])["ready"]:
            transition(conn,t,WAIT,"existing_evidence_now_sufficient");conn.commit();continue
        if not B.eligible_items(conn,[{"source_ref":t["candidate_id"],"state":"deep_research"}]):continue
        # Claim before reserving; a crash after claiming is reviewed, not replayed.
        claimed=conn.execute("UPDATE tasks SET processing_state=?,updated_at=? WHERE id=? AND status='open' AND task_type=? AND processing_state=?",
            (RUNNING,now_str(),t["id"],TYPE,DUE)).rowcount
        conn.commit()
        if not claimed:continue
        run=IdGen(conn,"agent_work_runs","AWR").next()
        conn.execute("INSERT INTO agent_work_runs(id,status,requested_limit,actor,started_at,result_json) VALUES(?,'running',1,'prospect_post_promotion_v3',?,'{}')",(run,now_str()))
        conn.commit()
        item=B.reserve(conn,run,{"source_ref":t["candidate_id"],"state":"deep_research","task_id":t["id"]})
        if item is None:
            conn.execute("UPDATE agent_work_runs SET status='completed',finished_at=? WHERE id=?",(now_str(),run));transition(conn,{**t,"processing_state":RUNNING},DUE,"daily_research_budget_wait");conn.commit();continue
        transition(conn,{**t,"processing_state":DUE},RUNNING,"budget_reserved:"+run)
        conn.execute("UPDATE tasks SET attempt_index=COALESCE(attempt_index,0)+1 WHERE id=?",(t["id"],));conn.commit()
        try:
            products=[dict(x) for x in conn.execute("SELECT * FROM discovery_products WHERE is_active=1")]
            # Scope starting URL to the already linked official company.
            website=t["website"] if PRODUCT.host(t["website"])==PRODUCT.host(t["domain"]) else t["domain"]
            from shared_business_transport import enabled as shared_enabled
            research=(fetch(website,products,max_pages=6) if fetch else
                WEB.research_website(website,products,max_pages=6,rescue_403=True,recovery_transport=shared_enabled()))
            for page in research.get("pages") or []:
                url=str(page.get("url") or "");raw=str(page.get("text") or "").strip()[:12000]
                if not url.startswith(("https://","http://")) or PRODUCT.host(url)!=PRODUCT.host(t["domain"]) or not raw:continue
                if conn.execute("SELECT 1 FROM prospect_evidence WHERE candidate_id=? AND source_url=? AND raw_text=?",(t["candidate_id"],url,raw)).fetchone():continue
                stamp=now_str()
                conn.execute("""INSERT INTO prospect_evidence(id,candidate_id,evidence_type,source_url,source_title,raw_text,confidence,provenance,observed_at,created_at)
                    VALUES(?,?,'website_page',?,?,?,0.85,'v3_post_promotion_official_refresh',?,?)""",
                    (IdGen(conn,"prospect_evidence","PEV").next(),t["candidate_id"],url,page.get("page_type"),raw,stamp,stamp))
            e=evidence(conn,t["customer_id"])
            import shared_business_evidence as SHARED
            if SHARED.enabled() and not fetch and not e["ready"] and e["reason"]=="missing_official_business_evidence":
                conn.commit()
                c=dict(conn.execute("SELECT * FROM customers WHERE id=?",(t["customer_id"],)).fetchone())
                ext=SHARED.collect(conn,c)
                SHARED.record(conn,c,ext)
                e=evidence(conn,t["customer_id"])
            state=WAIT if e["ready"] else REVIEW if int(t.get("attempt_index") or 0)+1>=MAX_ATTEMPTS or e["reason"]!="missing_official_business_evidence" else DUE
            transition(conn,{**t,"processing_state":RUNNING},state,e["reason"],refs=e["refs"])
            if state==DUE:
                due=(dt.datetime.fromisoformat(now_str())+dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
                conn.execute("UPDATE tasks SET next_worker_at=? WHERE id=?",(due,t["id"]))
            if state==WAIT:STAGE.seed(conn,t["customer_id"])
            result={"item":item,"status":"researched" if e["ready"] else "waiting","research":{"action":"v3_post_promotion_official_refresh","website_requests":len(research.get("pages") or [])},"reason":e["reason"]}
        except Exception as exc:
            conn.rollback()
            transition(conn,{**t,"processing_state":RUNNING},REVIEW,"business_research_error:"+type(exc).__name__)
            result={"item":item,"status":"error","reason":type(exc).__name__}
        conn.execute("UPDATE agent_work_runs SET status='completed',finished_at=?,result_json=? WHERE id=?",(now_str(),json.dumps({"prospect_budget_ledger":1,"results":[result]},ensure_ascii=False),run))
        conn.commit();results.append(result)
    return {"enabled":True,"processed":len(results),"results":results,"sent":False}
