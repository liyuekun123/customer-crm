"""Read-only V3-04 inventory routing. Never releases holds or authorizes outbound."""
import hashlib
import json
from collections import Counter, defaultdict
from urllib.parse import urlsplit
from prospect_category_promotion_service import eligible_contact
import prospect_held_evidence_gap as HELD
import customer_lifecycle_service as CLS

VERSION="prospect-inventory-v3"
ACTIVE={"discovered","qualified"}
RESEARCH={"contacts","deep_research","cached_channel_verification","review_triage"}
VALID={"target_buyer","distributor_buyer"}
ORDER={"contact_research":0,"application_evidence":1,"identity_country":2,"promotion_review":3,
       "first_touch_existing_task":4,"first_touch_missing_task":5,"triage":6}

def host(raw):
    try:
        v=str(raw or "").strip().lower()
        if not v:return ""
        return (urlsplit(v if "://" in v else "//"+v).hostname or "").removeprefix("www.").strip(".")
    except ValueError:return ""

def _obj(raw):
    try:
        v=json.loads(raw or "{}")
        return v if isinstance(v,dict) else {}
    except (ValueError,TypeError):return {}

def _hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()

def _rows(conn,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    return [dict(r) for r in repo._lookup("inventory_rows",*())]

def _domain_key(p):
    domain=host(p.get("domain") or p.get("website"))
    country=str(p.get("country") or p.get("target_country") or "").strip().casefold()
    return ("domain_country",domain,country) if domain and country else None

def canonical(conn, rows=None):
    rows=_rows(conn) if rows is None else rows
    groups=defaultdict(list)
    linked={}
    for p in rows:
        key=_domain_key(p)
        if p.get("crm_customer_id") and key:linked.setdefault(key,p["id"])
        key=("crm",p["crm_customer_id"]) if p.get("crm_customer_id") else key or ("candidate",p["id"])
        groups[key].append(p)
    duplicates={}
    for key,items in groups.items():
        # No merging; shared domain across different countries is not a proven duplicate.
        winner=min(items,key=lambda p:(p.get("origin") in {"ds04_pilot","lookalike_pilot"},
            {"promoted_to_crm":0,"qualified":1,"discovered":2,"on_hold":3,"rejected":4}.get(p["discovery_status"],5),
            -int(p.get("review_priority") or 0),-int(p.get("total_score") or 0),p["id"]))["id"]
        winner=linked.get(key,winner)
        for p in items:
            if p["id"]!=winner:duplicates[p["id"]]=winner
    return {p["id"] for p in rows}-set(duplicates),duplicates

def new_evidence_since(conn,p,since):
    # Reuse QG-13 canonical source/content, independent-origin and freshness rules.
    import qg13_held_evidence as QG13
    return QG13._new_material_evidence(conn,p,since=since) if since else False

def material(conn,p,*,preloaded_contacts:list[dict]|None=None):
    import qg13_held_evidence as QG13
    cid=p["id"];domain=host(p.get("domain") or p.get("website"))
    facts={x["key"] for x in QG13._material_evidence_snapshot(conn,p) if x["fresh"]}
    contacts=(list(preloaded_contacts) if preloaded_contacts is not None else [dict(r) for r in conn.execute("SELECT * FROM prospect_contacts WHERE candidate_id=?",(cid,))])
    accepted=[c for c in contacts if eligible_contact(c,domain) and c.get("role_type")!="sales_referral"]
    for c in contacts:
        if (domain and host(c.get("source_url"))==domain
                and str(c.get("source_type") or "").startswith("company_")
                and c.get("role_type")!="sales_referral"):
            facts.add(_hash(["contact",str(c.get("email") or "").strip().lower(),
                c.get("phone"),c.get("name"),c.get("job_title"),c.get("role_type"),
                c.get("verification_status"),c.get("is_gateway"),host(c.get("source_url"))]))
    last=str(p.get("last_contact_research_at") or "")
    # A saved contact timestamp alone is not proof of new facts. The
    # dedicated held-contact reassessment worker validates the original page.
    new_contact=False
    if p.get("discovery_status")=="on_hold" and p.get("contact_research_outcome")=="relevant_no_verified_contact":
        import prospect_held_verified_contact_reassessment as REASSESS
        new_contact=bool(REASSESS._proof(conn,p))
    fp=_hash([p.get(k) for k in ("company_name","domain","website","country","target_country",
             "discovery_status","buyer_fit","country_validation_status","contact_research_attempts","contact_research_outcome")]+[sorted(facts)])
    return {"fingerprint":fp,"new_material":bool(new_contact or (
            p.get("discovery_status")=="on_hold" and new_evidence_since(conn,p,last))),
            "official_contacts":len(accepted),"fact_count":len(facts)}

def recheck(conn,item):
    fp=item.get("inventory_fingerprint")
    if not fp:return True
    row=conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(item.get("source_ref"),)).fetchone()
    if not row or row["crm_customer_id"] or row["discovery_status"] not in ACTIVE|{"on_hold"}:return False
    _,duplicates=canonical(conn)
    if row["id"] in duplicates:return False
    if material(conn,dict(row))["fingerprint"]!=fp:return False
    return row['contact_research_outcome']=='provider_retry' or not unchanged_exhausted(previous_attempts(conn),item)

_PREV_ATTEMPTS_CACHE: dict[str, tuple[tuple, Counter]] = {}


def _attempts_cache_scope(conn) -> str:
    import os
    dialect = getattr(conn, "dialect", "sqlite")
    if dialect == "postgresql":
        return f"pg:{getattr(conn, 'schema', 'public')}"
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        db_file = str(row[2] or "") if row and len(row) > 2 else ""
    except Exception:
        db_file = ""
    return f"sqlite:{db_file or os.environ.get('CRM_DB') or ''}"


def previous_attempts(conn):
    from database_access import sql_for
    dirty = bool(getattr(conn, "_dirty_writes", False))
    scope = None if dirty else _attempts_cache_scope(conn)
    marker = None
    if scope is not None:
        try:
            row = conn.execute(
                """SELECT COUNT(*), COALESCE(MAX(id), ''), COALESCE(MAX(finished_at), '')
                   FROM agent_work_runs
                   WHERE status IN ('completed','completed_with_errors')"""
            ).fetchone()
            if row is not None:
                marker = (int(row[0] or 0), str(row[1] or ""), str(row[2] or ""))
                cached = _PREV_ATTEMPTS_CACHE.get(scope)
                if cached is not None and cached[0] == marker:
                    return Counter(cached[1])
        except Exception:
            scope = None
            marker = None
    counts=Counter()
    for r in conn.execute(sql_for(conn,
        sqlite="""SELECT result_json FROM agent_work_runs
            WHERE status IN ('completed','completed_with_errors') AND instr(result_json,'inventory_fingerprint')>0""",
        pg="""SELECT result_json FROM agent_work_runs
            WHERE status IN ('completed','completed_with_errors') AND pg_catalog.strpos(COALESCE(result_json,''),'inventory_fingerprint')>0""",
    )):
        for v in _obj(r[0]).get("results") or []:
            if not isinstance(v,dict) or v.get("inventory_skipped"):continue
            item=v.get("item") or {};fp=item.get("inventory_fingerprint")
            if fp and item.get("source_ref") and item.get("state") in RESEARCH:
                counts[(item["source_ref"],item["state"],fp)]+=1
    if scope is not None and marker is not None:
        _PREV_ATTEMPTS_CACHE[scope] = (marker, Counter(counts))
    return counts

def unchanged_exhausted(attempts,item):
    key=(item.get("source_ref"),item.get("state"),item.get("inventory_fingerprint"))
    return bool(key[2] and attempts.get(key,0)>=(1 if key[1] in {"review_triage","cached_channel_verification"} else 2))

def communication_exists(conn,cid):
    import prospect_first_touch_v3 as FT
    return FT.communication(conn,cid)

def outbox_exists(conn,cid):
    return any(conn.execute(f"SELECT 1 FROM {table} WHERE customer_id=? LIMIT 1",(cid,)).fetchone()
               for table in ("email_outbox","whatsapp_outbox"))

def initial_tasks(conn,cid):
    return [dict(r) for r in conn.execute("""SELECT id,status,is_send,processing_state,COALESCE(task_type,inferred_task_type) AS task_type
        FROM tasks WHERE customer_id=? AND (COALESCE(task_type,inferred_task_type)='first_touch'
        OR note LIKE 'agent_source=prospect:%:initial%') ORDER BY id""",(cid,))]

def first_touch_clear(conn,cid,*,task_id=None):
    return not communication_exists(conn,cid) and not outbox_exists(conn,cid) and not any(
        t["id"]!=task_id for t in initial_tasks(conn,cid))

def promoted_action(conn,p):
    cid=p.get("crm_customer_id")
    if not cid:return "repair_promotion_link","missing_crm_customer"
    c=conn.execute("SELECT id,excluded,merged_into FROM customers WHERE id=?",(cid,)).fetchone()
    if not c:return "repair_promotion_link","missing_crm_customer"
    if c["excluded"] or c["merged_into"]:return "terminal","customer_excluded_or_merged"
    if not CLS.automatic_outreach_guard(conn,cid)["allowed"]:return "wait_owner_release","lifecycle_guard"
    if communication_exists(conn,cid):return "existing_communication","communication_already_exists"
    if outbox_exists(conn,cid):
        import prospect_first_touch_v3 as FT
        return "existing_outbox",FT.state(conn,cid)["state"]
    import prospect_product_readiness_v3 as PRODUCT
    if PRODUCT.research_only_admission(conn,cid):return "wait_business_research_review","category_research_only_admission"
    tasks=initial_tasks(conn,cid)
    if len(tasks)>1:return "review_duplicate_task","multiple_initial_tasks"
    if tasks:
        t=tasks[0]
        if t["status"]=="open" and t["is_send"] and t["task_type"]=="first_touch":
            return "first_touch_existing_task","reuse_existing_initial_task"
        return "wait_existing_task","initial_task_not_reusable"
    return "first_touch_missing_task","no_initial_task_or_outbox"

def action(p,m,profile=None):
    status=p["discovery_status"]
    if status=="rejected":return "terminal","rejected"
    if status=="on_hold":
        if not str(p.get("hold_reason") or "").strip() and not str(p.get("contact_research_outcome") or "").strip():
            return "review_missing_hold_reason","hold_reason_missing"
        return "wait_new_evidence","held_requires_existing_recovery_gate"
    if status not in ACTIVE:return "manual_review","unknown_status"
    if p.get("country_validation_status")=="mismatch" or p.get("buyer_fit")=="supplier_peer":
        return "manual_review","identity_or_buyer_conflict"
    if p.get("buyer_fit") not in VALID or p.get("country_validation_status")!="confirmed":
        return "identity_country","verify_company_country_buyer"
    if not m["official_contacts"]:
        if int(p.get("contact_research_attempts") or 0)>=2:return "triage","contact_attempts_exhausted"
        return "contact_research","relevant_buyer_without_verified_official_contact"
    if not (profile or {}).get("application_ready"):return "application_evidence","verified_contact_missing_application_evidence"
    return "promotion_review","existing_promotion_guard_required"

def report(conn,*,limit=100,include_items=True):
    import prospect_purchase_application_evidence as HPE
    rows=_rows(conn);ids,duplicates=canonical(conn,rows);counts=Counter();reasons=Counter();items=[]
    for p in rows:
        cid=p["id"];status=p["discovery_status"];m=material(conn,p)
        if cid in duplicates:a,reason="duplicate_review","same_entity_candidate"
        elif p.get("origin") in {"ds04_pilot","lookalike_pilot"}:a,reason="pilot_isolated","explicit_source_pilot"
        elif p.get("crm_customer_id") or status=="promoted_to_crm":a,reason=promoted_action(conn,p)
        elif status=="on_hold":
            a,reason=action(p,m)
            if a!="review_missing_hold_reason":
                reason=HELD.classify(conn,p)
                if reason in {"accepted_contact_reassessment","original_evidence_ready_for_reassessment"} and m["new_material"]:a="evidence_reassessment"
                elif reason=="category_or_promotion_guard":a="application_evidence_review"
                elif reason in {"bounded_original_company_page","review_saved_contact_evidence","bounded_official_contact_research"}:a="bounded_recovery_review"
        else:
            profile=HPE.read_profile(conn,cid) if m["official_contacts"] and status in ACTIVE else {}
            if m["official_contacts"] and status in ACTIVE and not profile.get("application_ready"):
                import prospect_category_production as CATEGORY
                if CATEGORY._evidence(conn,cid,CATEGORY._host(p.get("domain") or p.get("website")),include_downstream=True)[0]:
                    profile={**profile,"application_ready":True}
            a,reason=action(p,m,profile)
        if a=="first_touch_missing_task":
            actors={r[0] for r in conn.execute("""SELECT actor FROM change_log WHERE entity='prospect_candidates'
                AND entity_id=? AND field='discovery_status' AND new_value='promoted_to_crm'""",(cid,))}
            if "human_category_review" in actors:
                reason="human_category_first_touch_route" if m["official_contacts"] else "human_category_contact_gap"
            elif "daily_acquisition" in actors:
                reason="daily_acquisition_first_touch_route" if m["official_contacts"] else "daily_acquisition_contact_gap"
            else:reason="promotion_origin_requires_review"
        counts[a]+=1;reasons[reason]+=1
        items.append({"candidate_id":cid,"company_name":p["company_name"],"customer_id":p.get("crm_customer_id"),
            "status":status,"next_action":a,"reason":reason,"duplicate_of":duplicates.get(cid),
            "priority":int(p.get("review_priority") or 0),"attempts":int(p.get("contact_research_attempts") or 0),
            "new_material_evidence":m["new_material"],"official_contacts":m["official_contacts"],
            "unresearched":status in ACTIVE and int(p.get("contact_research_attempts") or 0)==0})
    ready=first_touch_candidates(conn)
    import category_first_touch_service as CATEGORY_TOUCH
    category_pending={r["id"] for r in CATEGORY_TOUCH.pending(conn)}
    first_touch_diagnosis=Counter()
    for item in items:
        if item["next_action"]!="first_touch_missing_task":continue
        candidate=item["candidate_id"];cid=item["customer_id"]
        if candidate in ready["candidates"]:reason="ordinary_source_bound_route_ready"
        elif candidate in category_pending:reason="human_category_preflight_due"
        elif item["reason"].startswith("human_category"):reason="human_category_wait_or_contact_gap"
        else:
            reason="existing_research_or_review" if conn.execute("SELECT 1 FROM tasks WHERE customer_id=? AND status='open' LIMIT 1",(cid,)).fetchone() else "missing_contact_research_task"
        item["first_touch_readiness"]=reason
        first_touch_diagnosis[reason]+=1
    items.sort(key=lambda x:(ORDER.get(x["next_action"],50),-x["priority"],x["candidate_id"]))
    return {"version":VERSION,"candidate_rows":len(rows),"canonical_entities":len(ids),"duplicate_rows":len(duplicates),
        "counts":dict(counts),"reasons":dict(reasons),"unresearched":sum(x["unresearched"] for x in items),
        "promoted_without_initial_outbox_or_task":counts["first_touch_missing_task"],
        "items":items[:max(1,min(int(limit),1000))] if include_items else [],
        "first_touch_executable":{"tasks":len(ready["tasks"]),"candidates":len(ready["candidates"])},
        "first_touch_missing_diagnosis":dict(first_touch_diagnosis),
        "read_only":True,"routes_are_advisory":True,"existing_worker_guards_required":True,
        "no_auto_approve":True,"no_outbound":True,"no_budget_reset":True}

def priority(item):
    state=item.get("state")
    if state=="cached_channel_verification":return 0
    if item.get("qg08_research_only"):return 1
    if state in {"contacts","deep_research"} and item.get("buyer_fit") in VALID:
        if item.get("qg03_next_action")=="find_official_contact":return 2
        if int(item.get("contact_research_attempts") or 0)==0:return 3
        return 4
    if state in {"contacts","deep_research"}:return 5
    if state=="review_triage":return 6
    return 7


def first_touch_candidates(conn):
    """Read-only shared selection for count and controller. Do not add tasks."""
    import lanjing_contact_priority as PURPOSE
    import prospect_product_readiness_v3 as PRODUCT
    import prospect_first_touch_v3 as FT
    task_rows=[];cand_rows=[];seen=set()
    for row in conn.execute("""SELECT t.id,t.customer_id,t.due_date
           FROM tasks t JOIN customers c ON c.id=t.customer_id
           WHERE t.status='open' AND t.is_send=1
             AND COALESCE(t.task_type,t.inferred_task_type)='first_touch'
             AND t.note LIKE ?
             AND c.source_primary='Prospect Discovery'
             AND COALESCE(c.excluded,0)=0 AND c.merged_into IS NULL
           ORDER BY t.due_date,t.created_at,t.id""",("agent_source=prospect:%:initial\n%",)):
        cid=row["customer_id"]
        if cid not in seen and FT.state(conn,cid,task_id=row["id"])["eligible"]:
            task_rows.append({"id":row["id"],"customer_id":cid,"due_date":row["due_date"]});seen.add(cid)
    ids,duplicates=canonical(conn)
    for row in conn.execute("""SELECT DISTINCT pc.id,pc.crm_customer_id,pc.created_at
           FROM prospect_candidates pc
           JOIN change_log cl ON cl.entity='prospect_candidates' AND cl.entity_id=pc.id
              AND cl.field='discovery_status' AND cl.new_value='promoted_to_crm' AND cl.actor IN ('daily_acquisition','agent','worker')
           JOIN customers c ON c.id=pc.crm_customer_id
           WHERE pc.discovery_status='promoted_to_crm'
             AND c.source_primary='Prospect Discovery' AND c.source_ref=pc.id AND COALESCE(c.excluded,0)=0 AND c.merged_into IS NULL
           ORDER BY pc.created_at,pc.id"""):
        cid=row["crm_customer_id"]
        if PRODUCT.research_only_admission(conn,cid):continue
        candidate=dict(conn.execute("SELECT * FROM prospect_candidates WHERE id=?",(row["id"],)).fetchone())
        import prospect_procurement_first_v3 as PROCUREMENT_STAGE
        route_ready=(PROCUREMENT_STAGE.assessment(conn,cid)["ready"] if PROCUREMENT_STAGE.enabled() and PROCUREMENT_STAGE.linked(conn,cid) else bool(FT.legacy_routes(conn,candidate,cid)))
        if row["id"] not in duplicates and cid not in seen and FT.state(conn,cid)["state"]=="task_missing" and route_ready:
            cand_rows.append({"id":row["id"],"customer_id":cid,"due_date":row["created_at"]});seen.add(cid)
    import daily_outreach_planner as PLANNER
    task_rows=PLANNER.reorder_with_country_cap(conn,task_rows,customer_key="customer_id",due_key="due_date")
    cand_rows=PLANNER.reorder_with_country_cap(conn,cand_rows,customer_key="customer_id",due_key="due_date")
    return {"tasks":[r["id"] for r in task_rows],"candidates":[r["id"] for r in cand_rows]}


def touched_ids(result):
    """Candidate identities actually selected by existing worker result payloads."""
    found=set()
    if isinstance(result,dict):
        for r in result.get("results") or []:
            if isinstance(r,dict):
                item=r.get("item") or {}
                cid=r.get("candidate_id") or (item.get("source_ref") if item.get("kind","prospect")=="prospect" else None)
                if cid:found.add(str(cid))
    return found

def sidecar_history(conn,key):
    # Use existing completed orchestrator results; no new ledger or worker.
    from database_access import sql_for
    history=set()
    for row in conn.execute(sql_for(conn,
        sqlite="""SELECT result_json FROM worker_orchestrator_steps
            INDEXED BY idx_wos_daily_acq_inv
            WHERE step_name='daily_acquisition' AND instr(result_json,'inventory_fingerprint')>0""",
        pg="""SELECT result_json FROM worker_orchestrator_steps
            WHERE step_name='daily_acquisition' AND pg_catalog.strpos(result_json,'inventory_fingerprint')>0""",
    )):
        payload=_obj(row[0])
        block=payload.get(key) or {}
        for r in block.get("results") or []:
            if r.get("candidate_id") and r.get("inventory_fingerprint"):
                history.add((r["candidate_id"],r["inventory_fingerprint"]))
    return history
