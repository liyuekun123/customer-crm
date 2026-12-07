"""M720 shared acquisition funnel for every active Lanjing salesperson.

Company discovery candidates and evidence are shared. Existing CRM customer
engagement and drafts are not: do not return another owner's promoted customer
names/IDs or private messages in a shared prospect report.
"""
from __future__ import annotations

from fastapi import HTTPException
import json

import acquisition_business_workbench as FUNNEL
import multi_sales_original_views_m631 as VIEWS
import prospect_promotion_service as PPS
import prospect_category_promotion_service as CATEGORY
import qg07_commercial_review as REVIEW
import qg07_ai_review as AI_REVIEW
import prospect_purchase_application_evidence as EVIDENCE
import prospect_score_service as SCORE
import prospect_discovery_service as DISCOVERY
import multi_sales_private_channels as PRIVATE


def today_results(conn, actor_user_id: str) -> dict:
    """Persisted results only: no qualification, evidence scoring or audit."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    VIEWS._verified(conn, actor_user_id)
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    today = now.date().isoformat()
    since = (now.date() - timedelta(days=13)).isoformat()
    stages = {r[0]: int(r[1]) for r in conn.execute(
        "SELECT discovery_status, COUNT(*) FROM prospect_candidates GROUP BY discovery_status")}
    new = conn.execute("""SELECT
        COUNT(CASE WHEN created_at>=? THEN 1 END),
        COUNT(CASE WHEN created_at>=? THEN 1 END)
        FROM prospect_candidates""", (today, since)).fetchone()
    # Distinct linked customers, restricted by current owner and independently
    # verified mailbox provenance. Held drafts are not active approvals.
    predicate, args = PRIVATE.email_row(conn, actor_user_id, "e", "email_outbox")
    mail = conn.execute("""SELECT
        COUNT(DISTINCT CASE WHEN e.status='awaiting_approval'
            AND COALESCE(e.review_held_at,'')='' THEN e.customer_id END),
        COUNT(DISTINCT CASE WHEN e.status='scheduled' THEN e.customer_id END),
        COUNT(DISTINCT CASE WHEN e.status IN ('sent','sent_archive_failed')
            THEN e.customer_id END)
        FROM email_outbox e JOIN customers c ON c.id=e.customer_id
        WHERE c.owner_user_id=? AND e.sales_owner_user_id=?
        AND COALESCE(c.merged_into,'')='' AND """ + predicate + """
        AND EXISTS (SELECT 1 FROM prospect_candidates p WHERE
            p.discovery_status='promoted_to_crm' AND p.crm_customer_id=c.id)
        """, (actor_user_id, actor_user_id, *args)).fetchone()
    owned = conn.execute("""SELECT COUNT(*) FROM customers c
        WHERE c.owner_user_id=? AND COALESCE(c.merged_into,'')=''
        AND EXISTS (SELECT 1 FROM prospect_candidates p WHERE
            p.discovery_status='promoted_to_crm' AND p.crm_customer_id=c.id)
        """, (actor_user_id,)).fetchone()[0]
    return {
        "ok": True, "as_of": now.isoformat(timespec="seconds"),
        "scope": "company_shared_prospect_pool",
        "headline": {"new_today": int(new[0]), "new_14d": int(new[1]),
            "discoveries_total": sum(stages.values()),
            "discovered": stages.get("discovered", 0),
            "qualified": stages.get("qualified", 0),
            "active_research": stages.get("discovered",0)+stages.get("qualified",0),
            "promoted_to_crm": stages.get("promoted_to_crm",0),
            "held_for_evidence": stages.get("on_hold",0),
            "rejected": stages.get("rejected",0)},
        "own_promoted": {"customers": int(owned), "waiting_approval": int(mail[0]),
            "scheduled": int(mail[1]), "sent": int(mail[2])},
        "mail_scope": "owner_and_mailbox", "read_only": True,
    }


def report(conn, actor_user_id:str, *, compact=False)->dict:
    VIEWS._verified(conn,actor_user_id)
    full=FUNNEL.report(conn,compact=compact)
    # This is company-wide discovery volume, NOT employee production. Only
    # the promoted customer detail list is personal; aggregate company stats
    # retain precisely the same denominators as the Alex Today dashboard.
    converted=full["discovery_outreach"]
    items=converted.get("customers") or []
    promoted_ids=[str(r.get("customer_id")) for r in items if r.get("customer_id")]
    allowed=set()
    if promoted_ids:
        marks=",".join("?" for _ in promoted_ids)
        allowed={row[0] for row in conn.execute(
            "SELECT id FROM customers WHERE owner_user_id=? AND id IN ("+
            marks+")",(actor_user_id,*promoted_ids))}
    converted["customers"]=[
        entry for entry in items if entry.get("customer_id") in allowed
    ]
    # Only authenticated employee mailbox provenance can contribute to
    # personal actionable email counts. A shared customer directory alone
    # does not authorize reading another employee's outbound records.
    predicate,params=PRIVATE.email_row(conn,actor_user_id,"e","email_outbox")
    statuses={r[0]:int(r[1]) for r in conn.execute(
        """SELECT e.status,COUNT(*)
           FROM email_outbox e JOIN customers c ON c.id=e.customer_id
           WHERE c.owner_user_id=? AND """+predicate+
        " GROUP BY e.status",(actor_user_id,*params))}
    full["mail_crm"]={
        **{key:statuses.get(key,0) for key in (
            "awaiting_approval","scheduled","sent","delivery_unconfirmed")},
        "customers_with_reply_status":int(conn.execute(
            """SELECT COUNT(*) FROM customers WHERE owner_user_id=?
               AND status='已回复'""",(actor_user_id,)).fetchone()[0]),
        "population":"Current employee's own customers and authenticated mailboxes",
    }
    return {
        **full,
        "scope":"company_shared_prospect_pipeline",
        "aggregate_metrics_scope":"company_not_personal_performance",
        "promoted_customer_detail_scope":"current_employee_only",
        "mail_crm_scope":"own_mailbox_only",
        "can_trigger_discovery":False,
        "can_auto_approve_or_send":False,
    }


def _local_duplicate_check(conn,actor_user_id:str,candidate:dict,
                           linked_crm_customer_id:str|None=None,
                           *,dup_cache:dict|None=None,repository=None)->dict:
    """Check local exact identity only; never count the candidate itself.

    Does not fetch public websites, rerun research or change CRM state.
    A matching CRM ID owned by another salesperson is never disclosed.
    """
    cid=candidate["id"]
    identity=DISCOVERY.normalize_candidate_identity(
        candidate.get("company_name"),
        candidate.get("domain") or candidate.get("website"))
    domain=identity["domain"]
    normalized=identity["normalized_name"]
    if domain:
        if dup_cache is not None:
            match_id=next((x for x in dup_cache["by_domain"].get(domain,()) if x!=cid),None)
        else:
            row=conn.execute(
                """SELECT id FROM prospect_candidates WHERE id<>? AND domain=?
                   ORDER BY id LIMIT 1""",(cid,domain)).fetchone()
            match_id=row["id"] if row else None
        if match_id:
            return {"status":"possible_duplicate","prospect_id":match_id,
                    "crm_customer_id":None,"check_scope":"local_exact_readonly"}
    if normalized:
        if dup_cache is not None:
            match_id=next((x for x in dup_cache["by_norm"].get(normalized,()) if x!=cid),None)
        else:
            row=conn.execute(
                """SELECT id FROM prospect_candidates WHERE id<>? AND normalized_name=?
                   ORDER BY id LIMIT 1""",(cid,normalized)).fetchone()
            match_id=row["id"] if row else None
        if match_id:
            return {"status":"possible_duplicate","prospect_id":match_id,
                    "crm_customer_id":None,"check_scope":"local_exact_readonly"}
    crm_id=DISCOVERY.find_customer(
        conn,name=candidate.get("company_name"),domain=domain,repository=repository)
    if crm_id and crm_id!=linked_crm_customer_id:
        if dup_cache is not None:
            owner_uid=dup_cache["customer_owners"].get(crm_id)
            if owner_uid is None and crm_id not in dup_cache["customer_owners"]:
                owner_row=conn.execute(
                    "SELECT owner_user_id FROM customers WHERE id=?",(crm_id,)
                ).fetchone()
                owner_uid=owner_row["owner_user_id"] if owner_row else ""
                dup_cache["customer_owners"][crm_id]=owner_uid
            visible=bool(owner_uid and owner_uid==actor_user_id)
        else:
            owner=conn.execute(
                "SELECT owner_user_id FROM customers WHERE id=?",(crm_id,)
            ).fetchone()
            visible=bool(owner and owner["owner_user_id"]==actor_user_id)
        return {"status":"existing_crm_customer",
                "crm_customer_id":crm_id if visible else None,
                "prospect_id":None,"check_scope":"local_exact_readonly"}
    return {"status":"new","crm_customer_id":None,
            "prospect_id":None,"check_scope":"local_exact_readonly"}


def prospects(conn,actor_user_id:str,*,compact:int=0,summary_only:int=1,
              **query)->dict:
    """Company-shared candidate research, with private CRM links redacted.

    The original app issues a light summary request and then one compact
    detail request for selected candidates. Do not replace the selected
    cards with a bare 14-field stub, which hides the real official evidence
    and mistakenly shows researched candidates as not yet researched.
    """
    data=VIEWS.prospect_summaries(conn,actor_user_id,**query)
    result=[]
    # A summary page already has every field it needs. Batch only ownership
    # proof; don't load the candidate's full text/evidence for a list.
    if summary_only and not query.get("ids"):
        linked=list(dict.fromkeys(r["crm_customer_id"] for r in data["items"] if r["crm_customer_id"]))
        owners={}
        if linked:
            slots=",".join("?" for _ in linked)
            owners=dict(conn.execute("SELECT id,owner_user_id FROM customers WHERE id IN ("+slots+")",linked))
        for entry in data["items"]:
            cid=entry["crm_customer_id"]
            if cid and owners.get(cid)!=actor_user_id:
                entry["crm_customer_id"]=None
                entry["promoted_customer_owned_by_other"]=True
        return {**data,"scope":"company_shared_prospect_facts",
                "customer_links":"current_employee_only","no_research_triggered":True}
    cids=list(dict.fromkeys(str(e["id"]) for e in data["items"] if e.get("id")))
    if not cids:
        return {**data,"items":[],"scope":"company_shared_prospect_facts",
                "customer_links":"current_employee_only",
                "no_research_triggered":True}
    from prospect_promotion_repository import PromotionRepository
    repo=(
        PromotionRepository(conn)
        .preload_candidates(
            cids,
            include_matches=False,
            include_original_pages=False,
            include_candidates=True,
            include_scores=True,
            include_quality_scores=True,
            include_profiles=True,
        )
        .preload_crm_lookup()
    )
    candidates_by_id={}
    linked_crm_ids=[]
    matches_by_cid={c:[] for c in cids}
    cat_ev_by_cid={c:[] for c in cids}
    urls_by_cid={c:[] for c in cids}
    trade_ev_by_cid={c:[] for c in cids}
    contacts_by_cid={c:[] for c in cids}
    chunk_size=400
    for i in range(0,len(cids),chunk_size):
        chunk=cids[i:i+chunk_size]
        marks=",".join("?" for _ in chunk)
        params=tuple(chunk)
        for c_id in chunk:
            cand=repo.candidate(c_id)
            if cand:
                d=dict(cand)
                candidates_by_id[c_id]=d
                if d.get("crm_customer_id"):
                    linked_crm_ids.append(d["crm_customer_id"])
        for r in conn.execute(
            "SELECT candidate_id,product_code,match_type,match_score,reason,evidence_count "
            f"FROM prospect_product_matches WHERE candidate_id IN ({marks}) "
            "ORDER BY match_score DESC,product_code",params):
            d=dict(r)
            cid_k=str(d.pop("candidate_id"))
            matches_by_cid.setdefault(cid_k,[]).append(d)
        for r in conn.execute(
            "SELECT candidate_id,evidence_type,source_title,source_url,metadata_json,"
            "CASE WHEN evidence_type='category_opportunity' THEN substr(COALESCE(raw_text,''),1,320) ELSE '' END AS raw_text "
            f"FROM prospect_evidence WHERE candidate_id IN ({marks}) "
            "AND evidence_type IN ('category_opportunity','importyeti_trade','manual_trade_public') "
            "ORDER BY created_at DESC,id DESC",params):
            d=dict(r)
            cid_k=str(d["candidate_id"])
            if d["evidence_type"]=="category_opportunity":
                cat_ev_by_cid.setdefault(cid_k,[]).append(d)
            else:
                bucket=trade_ev_by_cid.setdefault(cid_k,[])
                if len(bucket)<8:
                    bucket.append(d)
        for r in conn.execute(
            "SELECT DISTINCT candidate_id,source_url FROM prospect_evidence "
            f"WHERE candidate_id IN ({marks}) AND source_url IS NOT NULL "
            "ORDER BY candidate_id,source_url",params):
            cid_k=str(r[0])
            bucket=urls_by_cid.setdefault(cid_k,[])
            if len(bucket)<5:
                bucket.append(r[1])
        for r in conn.execute(
            "SELECT candidate_id,id,name,job_title,department,role_type,email,phone,"
            "whatsapp,linkedin,is_gateway,confidence,verification_status,is_primary,is_fallback "
            f"FROM prospect_contacts WHERE candidate_id IN ({marks}) "
            "ORDER BY is_primary DESC,confidence DESC,id",params):
            d=dict(r)
            cid_k=str(d.pop("candidate_id"))
            contacts_by_cid.setdefault(cid_k,[]).append(d)
    owners={}
    uniq_linked=list(dict.fromkeys(linked_crm_ids))
    for i in range(0,len(uniq_linked),chunk_size):
        chunk=uniq_linked[i:i+chunk_size]
        marks=",".join("?" for _ in chunk)
        for r in conn.execute(
            f"SELECT id,owner_user_id FROM customers WHERE id IN ({marks})",tuple(chunk)):
            owners[r[0]]=r[1]
    domains_to_check=[]
    norms_to_check=[]
    for cand in candidates_by_id.values():
        ident=DISCOVERY.normalize_candidate_identity(
            cand.get("company_name"),cand.get("domain") or cand.get("website"))
        if ident["domain"]:domains_to_check.append(ident["domain"])
        if ident["normalized_name"]:norms_to_check.append(ident["normalized_name"])
    by_domain: dict[str, list[str]] = {}
    uniq_doms=list(dict.fromkeys(domains_to_check))
    for i in range(0,len(uniq_doms),chunk_size):
        chunk=uniq_doms[i:i+chunk_size]
        marks=",".join("?" for _ in chunk)
        for r in conn.execute(
            f"SELECT domain,id FROM prospect_candidates WHERE domain IN ({marks}) ORDER BY id",
            tuple(chunk)):
            by_domain.setdefault(r[0],[]).append(r[1])
    by_norm: dict[str, list[str]] = {}
    uniq_norms=list(dict.fromkeys(norms_to_check))
    for i in range(0,len(uniq_norms),chunk_size):
        chunk=uniq_norms[i:i+chunk_size]
        marks=",".join("?" for _ in chunk)
        for r in conn.execute(
            f"SELECT normalized_name,id FROM prospect_candidates WHERE normalized_name IN ({marks}) ORDER BY id",
            tuple(chunk)):
            by_norm.setdefault(r[0],[]).append(r[1])
    dup_cache={"by_domain":by_domain,"by_norm":by_norm,"customer_owners":dict(owners)}
    for entry in data["items"]:
        cid_k=str(entry["id"])
        candidate_raw=candidates_by_id.get(cid_k)
        if not candidate_raw:continue
        candidate=dict(candidate_raw)
        crm_id=candidate.get("crm_customer_id")
        if crm_id:
            if owners.get(crm_id)!=actor_user_id:
                # The fact that the prospect has been converted is company
                # shared; another employee's customer record is not.
                candidate["crm_customer_id"]=None
                entry["crm_customer_id"]=None
                entry["promoted_customer_owned_by_other"]=True
        item={**candidate,**entry}
        item["matches"]=matches_by_cid.get(cid_k,[])
        item["product_match_count"]=len(item["matches"])
        categories={}
        for ev in cat_ev_by_cid.get(cid_k,[]):
            try:meta=json.loads(ev["metadata_json"] or "{}")
            except (TypeError,ValueError):meta={}
            cat=str(meta.get("category") or ev["source_title"] or "").strip()
            if cat and cat not in categories:
                categories[cat]={"category":cat,
                                 "reason":str(ev["raw_text"] or "")[:300]}
        item["category_opportunities"]=list(categories.values())
        item["evidence_urls"]=urls_by_cid.get(cid_k,[])
        item["evidence_details"]=[]
        for ev in trade_ev_by_cid.get(cid_k,[]):
            try:meta=json.loads(ev["metadata_json"] or "{}")
            except (ValueError,TypeError):meta={}
            item["evidence_details"].append({
                "evidence_type":ev["evidence_type"],
                "source_url":ev["source_url"],"metadata":meta})
        item["v2_score"]=SCORE.get_score_from_repository(
            repo,cid_k,recalculate_if_missing=False) or {}
        item["evidence_profile"]=EVIDENCE.read_profile(conn,cid_k,repository=repo)
        item["v3_quality_score"]=EVIDENCE.get_v3(
            conn,cid_k,recalculate_if_missing=False,repository=repo) or {}
        contacts=contacts_by_cid.get(cid_k,[])
        accepted=[c for c in contacts if c["verification_status"]=="accepted"]
        relevant=[c for c in accepted if c.get("role_type") in (
            "procurement","supply_chain","rd","technical","product",
            "management")]
        gateway=[c for c in contacts if c.get("is_gateway")]
        accepted_gateway=[c for c in accepted if c.get("is_gateway")]
        item["contact_summary"]={
            "total":len(contacts),"accepted":len(accepted),
            "gateway":len(gateway),"accepted_gateway":len(accepted_gateway),
            "accepted_relevant":len(relevant),
            "primary_relevant":next(iter(relevant),None),
            "primary_gateway":next(iter(accepted_gateway),None),
            "primary":next(iter(accepted),None),
        }
        item["contacts"]=contacts
        item["duplicate"]=_local_duplicate_check(
            conn,actor_user_id,candidate,linked_crm_customer_id=crm_id,
            dup_cache=dup_cache,repository=repo)
        result.append(item)
    return {**data,"items":result,"scope":"company_shared_prospect_facts",
            "customer_links":"current_employee_only",
            "no_research_triggered":True}


def discovery_runs(conn,actor_user_id:str,*,limit:int=30)->dict:
    """Shared automatic discovery progress without full internal settings.

    Never reveal provider configuration, error stack traces, private keys or
    other staff's customer communications through company run metadata.
    """
    VIEWS._verified(conn,actor_user_id)
    lim=max(1,min(100,int(limit)))
    rows=conn.execute(
        """SELECT id,status,started_at,completed_at,
                  product_scope,country_scope,queries_json,
                  progress_json,funnel_stats_json,new_candidates,
                  qualified_candidates,created_by
           FROM discovery_runs
           ORDER BY started_at DESC,id DESC LIMIT ?""",(lim,)).fetchall()
    result=[]
    for row in rows:
        d=dict(row)
        def parsed(key,default):
            try:return json.loads(d.get(key) or json.dumps(default))
            except (TypeError,ValueError):return default
        funnel=parsed("funnel_stats_json",{})
        result.append({
            "id":d["id"],"status":d["status"],
            "started_at":d["started_at"],
            "completed_at":d["completed_at"],
            "product_scope":parsed("product_scope",[]),
            "country_scope":parsed("country_scope",[]),
            "queries":[{
                "query_type":str(x.get("query_type") or "")[:40],
                "query":str(x.get("query") or "")[:200],
            } for x in parsed("queries_json",[])[:60]
              if isinstance(x,dict)],
            "progress":parsed("progress_json",{}),
            "new_candidates":int(d["new_candidates"] or 0),
            "summary":{
                "new_candidates":int(d["new_candidates"] or 0),
                "qualified_created":int(d["qualified_candidates"] or 0),
                "existing_prospect_enriched":int(funnel.get(
                    "existing_prospect_enriched") or 0),
                "filtered_count":sum(int(funnel.get(k) or 0) for k in (
                    "excluded_host","duplicate_domain_in_run",
                    "noncommercial_result","existing_prospect_or_crm",
                    "website_fetch_failed","directory_or_portal",
                    "nonbuyer_service","country_mismatch",
                    "supplier_peer","no_worthy_product_match",
                    "research_budget_skipped","final_duplicate")),
            },
            "created_by":d["created_by"],
        })
    return {"ok":True,"items":result,
            "scope":"company_shared_discovery_run_status",
            "no_new_discovery_triggered":True}


def category_preflight(conn,actor_user_id:str,candidate_id:str)->dict:
    VIEWS._verified(conn,actor_user_id)
    try:
        return PPS.category_promotion_preflight(conn,candidate_id)
    except PPS.PromotionError:
        raise HTTPException(404,"潜客不存在或无法读取审核条件")


def commercial_review_queue(conn,actor_user_id:str)->dict:
    """Company-shared candidate evidence, not private customer replies."""
    VIEWS._verified(conn,actor_user_id)
    report=REVIEW.report(conn)
    report["ai_summary"]=AI_REVIEW.summary(conn)
    for candidate in report.get("candidates") or []:
        review=AI_REVIEW.lookup(
            conn,candidate["candidate_id"],candidate["review_hash"])
        if review:
            review["provider_error_present"]=bool(review.pop("provider_error",None))
        candidate["ai_review"]=review
    report["scope"]="company_shared_candidate_evidence"
    return report


def commercial_review_detail(conn,actor_user_id:str,candidate_id:str)->dict:
    VIEWS._verified(conn,actor_user_id)
    try:
        return REVIEW.preflight(conn,candidate_id)
    except ValueError as exc:
        raise HTTPException(404,"潜客不存在或无法复核") from exc


def record_commercial_review(conn,actor_user_id:str,candidate_id:str,
                             *,decision:str,review_hash:str,note:str)->dict:
    VIEWS._verified(conn,actor_user_id)
    try:
        result=REVIEW.record(conn,candidate_id,decision=decision,
                             review_hash=review_hash,note=note,
                             actor="web_human")
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc
    # The legacy QG07 actor column is the constant web_human.
    # Keep the signed employee in the ordinary field-level audit.
    if result.get("created"):
        import services as AUDIT
        AUDIT.log_change(conn,"prospect_candidates",candidate_id,
                         "commercial_review",None,decision,
                         reason="签名员工人工商业证据复核（非客户晋升和发信）",
                         actor=actor_user_id)
    return result


def add_to_customer_pool(conn,actor_user_id:str,candidate_id:str)->dict:
    """Explicit employee click, same production human policy as Alex.

    Caller holds BEGIN IMMEDIATE. Never auto-approve drafts or send email.
    The newly promoted customer belongs to the employee who clicked, not
    implicitly to Alex. A promoted customer owned by another employee is
    intentionally not treated as an idempotent self-owned customer.
    """
    VIEWS._verified(conn,actor_user_id)
    row=conn.execute(
        "SELECT discovery_status,crm_customer_id FROM prospect_candidates WHERE id=?",
        (candidate_id,)).fetchone()
    if not row:
        raise HTTPException(404,"潜客不存在")
    if row[0]=="promoted_to_crm":
        existing=conn.execute(
            """SELECT c.id FROM customers c
               WHERE c.id=? AND c.owner_user_id=?
                 AND c.source_primary='Prospect Discovery'
                 AND c.source_ref=?""",
            (row[1],actor_user_id,candidate_id)).fetchone()
        if existing:
            return {"ok":True,"created":False,"already_in_pool":True,
                    "customer_id":existing[0],"outbound_authorized":False}
        raise HTTPException(409,"潜客已进入 CRM，请通过客户共享或归属调整流程处理")
    try:
        gate=PPS.category_promotion_preflight(conn,candidate_id)
        if not gate["eligible"]:
            raise PPS.PromotionError(
                "暂不能加入客户池："+"；".join(gate.get("reasons") or []))
        result=PPS.promote_candidate(
            conn,candidate_id,actor="human_category_review",
            actor_user_id=actor_user_id,
            category_review_hash=gate["review_hash"],
            category_confirmation=CATEGORY.REQUIRED_CONFIRMATION,
            category_note="员工亲自点击加入 CRM；系统重新核对企业主体、类别、官网联系人及重复记录。"
                          "不代表具体牌号采购，也不批准或发送任何开发邮件。",
        )
    except PPS.PromotionError as exc:
        raise HTTPException(409,str(exc)) from exc
    return {**result,"already_in_pool":False,
            "outbound_authorized":False,"sent":False}
