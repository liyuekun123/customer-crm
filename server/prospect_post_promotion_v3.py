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
COMMERCIAL_REVIEW="v3_commercial_review"
AI_COMMERCIAL_REJECTED="v3_ai_commercial_rejected"
AI_RELEASE_ACTOR="ai_google_decision:gemini-decision-1"
AI_COMMERCIAL_REVIEW_ENV="CRM_AI_COMMERCIAL_REVIEW_AUTO_RELEASE"
MAX_AI_COMMERCIAL_DECISIONS_PER_TICK=3
MAX_ATTEMPTS=2

def _ai_commercial_review_enabled() -> bool:
    raw = str(os.environ.get(AI_COMMERCIAL_REVIEW_ENV, "1")).strip().lower()
    return raw not in {"0", "false", "no", "off"}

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
        WHERE t.status='open' AND c.source_primary IN ('Prospect Discovery','Hunter Discover AI')
        AND c.excluded=0 AND COALESCE(c.merged_into,'')=''
        AND t.task_type='prospect_business_research_v2'
        AND t.processing_state IN ('research_due','research_retry_due')
        AND (t.lease_until IS NULL OR t.lease_until='' OR t.lease_until<=?)
        ORDER BY t.created_at,t.id""",(now_str(),))]


def _ensure_official_contact_mx(conn, cid: str, *, max_checks: int = 2, mx_checker=None) -> int:
    """Run bounded DNS MX check on unverified official same-domain contacts for a
    post-promotion prospect so completed procurement research can advance into
    human commercial review without ever bypassing QEV or human approval.
    """
    link = STAGE.linked(conn, cid)
    if not link:
        return 0
    import emailcheck as EC
    import lanjing_contact_priority as PURPOSE
    check_fn = mx_checker or EC.check
    rows = [
        dict(r) for r in conn.execute(
            """SELECT * FROM contacts
               WHERE customer_id=? AND COALESCE(is_do_not_send,0)=0
                 AND email IS NOT NULL AND email <> ''
                 AND (verify_result IS NULL OR verify_result='')
                 AND email_mx IS NULL
               ORDER BY id""",
            (cid,),
        ).fetchall()
    ]
    checked = 0
    stamp = now_str()
    for c in rows:
        if checked >= max_checks:
            break
        if not PURPOSE.cold_referral_eligible(c):
            continue
        if not STAGE.source_proof(conn, link, c):
            continue
        res = check_fn(c["email"])
        result = str((res or {}).get("result") or "")
        mx_status = str((res or {}).get("mx_status") or "")
        note = str((res or {}).get("note") or "")
        if result == "通过" and mx_status == "ok":
            new_note = c.get("verify_note") or note or "MX 可达"
            conn.execute(
                "UPDATE contacts SET email_mx=1, verify_result='通过', verified_at=?, verify_note=? WHERE id=?",
                (stamp, new_note, c["id"]),
            )
            SV.log_change(
                conn, "contacts", c["id"], "verify_result", c.get("verify_result") or "", "通过",
                reason="v3_post_promotion_official_contact_mx_check", actor="prospect_post_promotion_v3",
            )
            checked += 1
        elif result in {"无MX", "语法非法"}:
            conn.execute(
                "UPDATE contacts SET email_mx=0, verify_result=?, verified_at=?, verify_note=? WHERE id=?",
                (result, stamp, note or result, c["id"]),
            )
            SV.log_change(
                conn, "contacts", c["id"], "verify_result", c.get("verify_result") or "", result,
                reason="v3_post_promotion_official_contact_mx_check", actor="prospect_post_promotion_v3",
            )
            checked += 1
    return checked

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
        action_text=(
            "V3 晋升后：企业证据补充" if state in {DUE,RUNNING,REVIEW}
            else "V3 类别入库商业审核：核对官网类别证据与已验证联系人，人工确认后生成待审批开发信" if state==COMMERCIAL_REVIEW
            else "V3 晋升后：采购联系人研究及核验"
        )
        repo._lookup("post_transition",*(TYPE,state,stamp if state==DUE else None,stamp,
           action_text,
           "V3 post-promotion: "+reason,t["id"]))
        if state==COMMERCIAL_REVIEW:
            conn.execute(
                "UPDATE tasks SET kind='action',requires_approval=1,is_send=0,updated_at=? WHERE id=? AND status='open'",
                (stamp,t["id"]),
            )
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
        AND t.processing_state IN (?,?,?,?) ORDER BY t.updated_at,t.id""",(TYPE,WAIT,DUE,REVIEW,COMMERCIAL_REVIEW))]
    changed=0
    ai_decisions_used=0
    for t in rows:
        if changed>=limit:break
        cid=t["customer_id"]
        import pg_advisory_locks as PG_LOCKS
        import database_access as DB_ACCESS
        is_pg = DB_ACCESS.db_dialect(conn) == "postgresql"
        if is_pg:
            conn.execute("SAVEPOINT v3_reconcile_item")
        try:
            if is_pg:
                PG_LOCKS.acquire_xact_lock(
                    conn, PG_LOCKS.COMMERCIAL_RELEASE_LOCK_NS,
                    subkey=f"cust:{cid}", timeout_ms=2000,
                )
            fresh_t = conn.execute(
                "SELECT * FROM tasks WHERE id=? AND status='open' AND task_type=?" + (" FOR UPDATE" if is_pg else ""),
                (t["id"], TYPE),
            ).fetchone()
            if not fresh_t:
                if is_pg:
                    conn.execute("RELEASE SAVEPOINT v3_reconcile_item")
                continue
            t = dict(fresh_t)
            if _has_bound_active_outbox(conn,t.get("id")):
                counts["preserved_bound_outbox"]+=1
                if is_pg:
                    conn.execute("RELEASE SAVEPOINT v3_reconcile_item")
                continue
            if FT.communication(conn,cid) or FT.outboxes(conn,cid) or FT.tasks(conn,cid):
                transition(conn,t,"done","existing_communication_outbox_or_initial_task",close=True);counts["retired_after_handoff"]+=1;changed+=1
                if is_pg:
                    conn.execute("RELEASE SAVEPOINT v3_reconcile_item")
                continue
            e=evidence(conn,cid)
            if not e["ready"]:
                if t["processing_state"] in {WAIT,COMMERCIAL_REVIEW}:
                    transition(conn,t,DUE if e["reason"]=="missing_official_business_evidence" else REVIEW,e["reason"]);changed+=1
                elif (
                    t["processing_state"]==REVIEW
                    and e["reason"]=="missing_official_business_evidence"
                    and "promotion_link_unverified" in str(t.get("note") or "")
                ):
                    transition(conn,t,DUE,e["reason"]);counts["reopened_after_link_fix"]+=1;changed+=1
                if is_pg:
                    conn.execute("RELEASE SAVEPOINT v3_reconcile_item")
                continue
            if t["processing_state"] in {DUE,REVIEW}:
                transition(conn,t,WAIT,e["reason"],refs=e["refs"]);counts["evidence_reused"]+=1;changed+=1
                t["processing_state"] = WAIT
            STAGE.seed(conn,cid)
            if t["processing_state"]==WAIT:
                mx_done=_ensure_official_contact_mx(conn,cid,max_checks=2)
                if mx_done:
                    counts["official_contact_mx_checked"]+=mx_done
            a=STAGE.assessment(conn,cid)
            # Human category approvals retain their existing category-specific
            # first-touch worker, which also enforces procurement-first admission.
            if a["ready"] and actors(conn,cid)&FT.AUTO_ACTORS:
                if PRODUCT.research_only_admission(conn,cid):
                    # Route into COMMERCIAL_REVIEW first, then let Google Decision
                    # autonomously adjudicate release/reject (never auto-approving
                    # or auto-sending any email; human gate stays on final drafts).
                    if t["processing_state"]!=COMMERCIAL_REVIEW:
                        transition(
                            conn,t,COMMERCIAL_REVIEW,
                            f"category_research_ready_for_commercial_review:{a['state']}:{a.get('selected_contact_id') or ''}",
                            refs=e.get("refs"),
                        )
                        t["processing_state"] = COMMERCIAL_REVIEW
                        counts["routed_to_commercial_review"]+=1;changed+=1
                    if _ai_commercial_review_enabled() and ai_decisions_used < MAX_AI_COMMERCIAL_DECISIONS_PER_TICK:
                        now_ts = now_str()
                        if t.get("next_worker_at") and str(t["next_worker_at"]) > now_ts:
                            counts["ai_commercial_cooldown_skip"] += 1
                        else:
                            ai_res = _run_ai_commercial_adjudication(
                                conn, cid, t, evidence_result=e, assessment_result=a,
                            )
                            st = str(ai_res.get("status") or "")
                            if st != "unavailable":
                                ai_decisions_used += 1
                            if st == "released":
                                counts["ai_commercial_released"] += 1; changed += 1
                            elif st == "rejected":
                                counts["ai_commercial_rejected"] += 1; changed += 1
                            elif st == "held":
                                counts["ai_commercial_held"] += 1; changed += 1
                else:
                    link=STAGE.linked(conn,cid)
                    if FT.promote_next_action(conn,cid,link["id"],t["id"],actor="daily_acquisition",category_mode=False,research_only=False)=="first_touch":
                        counts["converted_to_first_touch"]+=1;changed+=1
            if is_pg:
                conn.execute("RELEASE SAVEPOINT v3_reconcile_item")
        except Exception:
            if is_pg:
                conn.execute("ROLLBACK TO SAVEPOINT v3_reconcile_item")
                conn.execute("RELEASE SAVEPOINT v3_reconcile_item")
                counts["lock_or_concurrent_skip"]+=1
                continue
            raise
    return {"enabled":True,"counts":dict(counts),"sent":False}


def pending_commercial_reviews(conn,*,owner_user_id: str | None=None,limit: int=50) -> list[dict]:
    """Read-only queue of research-only admitted customers whose procurement
    research is complete and waiting for human commercial release."""
    params: list = [TYPE, COMMERCIAL_REVIEW]
    owner_sql = ""
    if owner_user_id:
        owner_sql = " AND c.owner_user_id=?"
        params.append(owner_user_id)
    params.append(max(1, min(int(limit), 200)))
    rows = conn.execute(
        f"""SELECT t.id AS task_id, t.customer_id, t.updated_at AS task_updated_at,
                   c.name AS customer_name, c.country, c.domain, c.owner_user_id, c.source_ref AS candidate_id
            FROM tasks t JOIN customers c ON c.id=t.customer_id
            WHERE t.task_type=? AND t.status='open' AND t.processing_state=?
              AND COALESCE(c.excluded,0)=0 AND COALESCE(c.merged_into,'')=''
              {owner_sql}
            ORDER BY t.updated_at, t.id LIMIT ?""",
        tuple(params),
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        cid = item["customer_id"]
        if not PRODUCT.research_only_admission(conn, cid):
            continue
        e = evidence(conn, cid)
        a = STAGE.assessment(conn, cid)
        ct = None
        if a.get("selected_contact_id"):
            crow = conn.execute(
                "SELECT id,name,role,email,verify_result,email_mx FROM contacts WHERE id=? AND customer_id=?",
                (a["selected_contact_id"], cid),
            ).fetchone()
            ct = dict(crow) if crow else None
        out.append({
            **item,
            "evidence_ready": e["ready"],
            "evidence_reason": e["reason"],
            "evidence_refs": e.get("refs") or [],
            "procurement_ready": a["ready"],
            "procurement_state": a["state"],
            "selected_contact": ct,
            "contact_purpose": a.get("purpose"),
            "sku_purchase_proven": False,
            "auto_send": False,
        })
    return out


def release_research_only_commercial_review(
    conn, customer_id: str, *, actor_user_id: str, actor_role: str | None = None, note: str,
) -> dict:
    """Explicit human commercial review release for a research-only category
    admission. Uses formal PG17 advisory xact lock + FOR UPDATE + conditional
    snapshot update + atomic task conversion check (rolls back if task
    conversion fails). Never auto-approves or auto-sends.
    """
    import database_access as DB_ACCESS
    import pg_advisory_locks as PG_LOCKS

    actor_clean = str(actor_user_id or "").strip()
    if not actor_clean or actor_clean.lower() in PRODUCT.NON_HUMAN_RELEASE_ACTORS:
        raise ValueError("商业审核放行必须由已验证的人工操作账号执行")
    note_clean = str(note or "").strip()
    if len(note_clean) < 4:
        raise ValueError("请填写商业审核意见（至少 4 个字符）")

    is_pg = DB_ACCESS.db_dialect(conn) == "postgresql"
    for_update = " FOR UPDATE" if is_pg else ""
    if is_pg:
        PG_LOCKS.acquire_xact_lock(
            conn, PG_LOCKS.COMMERCIAL_RELEASE_LOCK_NS,
            subkey=f"cust:{customer_id}", timeout_ms=5000,
        )

    customer = conn.execute(
        f"SELECT * FROM customers WHERE id=?{for_update}", (customer_id,)
    ).fetchone()
    if not customer:
        raise ValueError("客户不存在")
    customer = dict(customer)
    if actor_role is not None and str(actor_role).lower() != "admin":
        if str(customer.get("owner_user_id") or "").strip() != actor_clean:
            raise PermissionError("无权放行其他员工负责的客户")
    if customer.get("excluded") or customer.get("merged_into"):
        raise ValueError("客户已排除或已合并，禁止放行")
    snap_row = conn.execute(
        f"SELECT snapshot_json FROM crm_prospect_research_snapshots WHERE customer_id=?{for_update}",
        (customer_id,),
    ).fetchone()
    if not snap_row:
        raise ValueError("缺少入库研究快照，无法记录可审计商业放行")
    raw_snap_before = snap_row["snapshot_json"]
    if not PRODUCT.research_only_admission(conn, customer_id):
        raise ValueError("该客户当前不处于类别研究型入库锁定状态（或已由他人放行）")
    if FT.communication(conn, customer_id) or FT.outboxes(conn, customer_id):
        raise ValueError("客户已存在外联记录或草稿，禁止重复放行首触达")
    e = evidence(conn, customer_id)
    if not e["ready"]:
        raise ValueError(f"企业类别/业务证据尚未就绪：{e['reason']}")
    a = STAGE.assessment(conn, customer_id)
    if not a["ready"] or not a.get("selected_contact_id"):
        raise ValueError(f"采购联系人研究与合规通道尚未就绪：{a['state']}")
    link = STAGE.linked(conn, customer_id)
    if not link:
        raise ValueError("缺少关联潜客记录，无法完成商业放行")
    task = conn.execute(
        f"""SELECT * FROM tasks WHERE customer_id=? AND status='open'
            AND task_type IN (?,'prospect_business_research_v2')
            ORDER BY updated_at DESC, id DESC LIMIT 1{for_update}""",
        (customer_id, TYPE),
    ).fetchone()
    if not task:
        raise ValueError("缺少待转换的研究/商业审核任务，拒绝部分放行")
    task = dict(task)

    snap = PRODUCT.obj(raw_snap_before)
    admission = dict(snap.get("product_admission_v3") or {})
    if (admission.get("commercial_review_release") or {}).get("released") is True:
        raise ValueError("该客户商业审核已放行，禁止重复提交")
    stamp = now_str()
    admission["research_only"] = True
    admission["commercial_review_release"] = {
        "released": True,
        "decision": "approve_first_touch_draft",
        "released_by": actor_clean,
        "released_role": str(actor_role or "unknown"),
        "released_at": stamp,
        "note": note_clean,
        "selected_contact_id": a["selected_contact_id"],
        "contact_purpose": a.get("purpose"),
        "procurement_state": a["state"],
        "evidence_reason": e["reason"],
        "sku_purchase_proven": False,
        "auto_approve": False,
        "auto_send": False,
    }
    snap["product_admission_v3"] = admission
    new_snap_json = json.dumps(snap, ensure_ascii=False)
    updated_snap = conn.execute(
        """UPDATE crm_prospect_research_snapshots
           SET snapshot_json=?
           WHERE customer_id=? AND snapshot_json=?""",
        (new_snap_json, customer_id, raw_snap_before),
    ).rowcount
    if updated_snap != 1:
        raise ValueError("研究快照已被并发更新，请刷新后重试")

    next_act = FT.promote_next_action(
        conn, customer_id, link["id"], task["id"],
        actor="daily_acquisition", category_mode=False, research_only=False,
    )
    verified_task = conn.execute(
        "SELECT task_type, status FROM tasks WHERE id=? AND customer_id=?",
        (task["id"], customer_id),
    ).fetchone()
    if next_act != "first_touch" or not verified_task or verified_task["task_type"] != "first_touch" or verified_task["status"] != "open":
        raise ValueError("研究任务未能原子转换为 first_touch，已回滚商业放行")

    SV.log_change(
        conn, "customers", customer_id, "research_only_commercial_release",
        "research_only", "commercial_released",
        reason=note_clean, actor=f"human:{actor_clean}",
        evidence={"selected_contact_id": a["selected_contact_id"], "purpose": a.get("purpose"), "task_id": task["id"], "refs": e.get("refs") or []},
    )
    return {
        "ok": True,
        "customer_id": customer_id,
        "candidate_id": link["id"],
        "released_by": actor_clean,
        "released_at": stamp,
        "selected_contact_id": a["selected_contact_id"],
        "contact_purpose": a.get("purpose"),
        "task_id": task["id"],
        "converted_to_first_touch": True,
        "research_only_admission": PRODUCT.research_only_admission(conn, customer_id),
        "auto_approved": False,
        "auto_sent": False,
    }


def _run_ai_commercial_adjudication(
    conn,
    customer_id: str,
    task: dict,
    *,
    evidence_result: dict,
    assessment_result: dict,
) -> dict:
    """Autonomous Google Decision 1 adjudication for `v3_commercial_review`.

    Fail-closed on API unavailability or borderline confidence. Never bypasses
    deterministic identity/contact/DNC/QEV gates and NEVER auto-approves or
    auto-sends any outbound email.
    """
    import gemini_decision_engine as GDEC

    if not GDEC.available():
        return {"status": "unavailable"}

    link = STAGE.linked(conn, customer_id)
    if not link:
        return {"status": "unavailable"}
    cand_row = conn.execute(
        "SELECT * FROM prospect_candidates WHERE id=?", (link["id"],)
    ).fetchone()
    cust_row = conn.execute(
        "SELECT * FROM customers WHERE id=?", (customer_id,)
    ).fetchone()
    snap_row = conn.execute(
        "SELECT snapshot_json FROM crm_prospect_research_snapshots WHERE customer_id=?",
        (customer_id,),
    ).fetchone()
    if not cand_row or not cust_row or not snap_row:
        return {"status": "unavailable"}
    cand = dict(cand_row)
    cust = dict(cust_row)
    raw_snap_before = snap_row["snapshot_json"]

    pages = PRODUCT.original_pages(conn, cand)
    excerpt_parts = [
        f"[{pg.get('source_url') or ''}] {str(pg.get('text') or '')[:1400]}"
        for pg in pages[:4]
    ]
    website_excerpt = "\n\n".join(excerpt_parts)
    if not website_excerpt.strip():
        return {"status": "unavailable"}

    ct_summary = "none"
    sel_cid = assessment_result.get("selected_contact_id")
    if sel_cid:
        crow = conn.execute(
            "SELECT name,role,role_class,email_type,verify_result,email_mx FROM contacts WHERE id=? AND customer_id=?",
            (sel_cid, customer_id),
        ).fetchone()
        if crow:
            cd = dict(crow)
            ct_summary = (
                f"purpose={assessment_result.get('purpose')}, "
                f"state={assessment_result.get('state')}, "
                f"role={cd.get('role') or cd.get('role_class') or 'general'}, "
                f"mx={cd.get('email_mx')}, verify={cd.get('verify_result')}"
            )
    triage_refs = "; ".join(
        str(r.get("excerpt") or "")[:180]
        for r in (evidence_result.get("refs") or [])[:3]
        if isinstance(r, dict)
    )

    verdict = GDEC.adjudicate_commercial_release(
        company_name=str(cust.get("name") or cand.get("company_name") or ""),
        domain=str(cust.get("domain") or cand.get("domain") or ""),
        country=str(cust.get("country") or cand.get("target_country") or ""),
        website_excerpt=website_excerpt,
        contact_summary=ct_summary,
        buyer_fit=str(cand.get("buyer_fit") or ""),
        triage_summary=triage_refs,
    )
    if not verdict:
        return {"status": "unavailable"}

    decision = str(verdict.get("decision") or "hold_insufficient_evidence")
    stamp = now_str()
    compact_evidence = {
        "model": verdict.get("model"),
        "decision": decision,
        "action_confidence": verdict.get("action_confidence"),
        "buyer_prob": verdict.get("is_genuine_additive_buyer_prob"),
        "quality_score": verdict.get("fit_and_contact_quality_score"),
        "competitor_prob": verdict.get("is_competitor_or_irrelevant_reseller_prob"),
        "latency_ms": verdict.get("latency_ms"),
    }
    snap = PRODUCT.obj(raw_snap_before)
    admission = dict(snap.get("product_admission_v3") or {})

    if decision == "approve_first_touch_draft":
        if (admission.get("commercial_review_release") or {}).get("released") is True:
            return {"status": "already_released", "verdict": compact_evidence}
        admission["research_only"] = True
        admission["commercial_review_release"] = {
            "released": True,
            "decision": "approve_first_touch_draft",
            "released_by": AI_RELEASE_ACTOR,
            "released_role": "ai_google_decision",
            "released_at": stamp,
            "note": (
                f"Google Decision({verdict.get('model')}) 自动商业放行："
                f"conf={verdict.get('action_confidence')}, "
                f"buyer={verdict.get('is_genuine_additive_buyer_prob')}, "
                f"score={verdict.get('fit_and_contact_quality_score')}/3"
            ),
            "decision_evidence": compact_evidence,
            "selected_contact_id": sel_cid,
            "contact_purpose": assessment_result.get("purpose"),
            "procurement_state": assessment_result.get("state"),
            "evidence_reason": evidence_result.get("reason"),
            "sku_purchase_proven": False,
            "auto_approve": False,
            "auto_send": False,
        }
        snap["product_admission_v3"] = admission
        updated = conn.execute(
            "UPDATE crm_prospect_research_snapshots SET snapshot_json=? WHERE customer_id=? AND snapshot_json=?",
            (json.dumps(snap, ensure_ascii=False), customer_id, raw_snap_before),
        ).rowcount
        if updated != 1:
            return {"status": "conflict"}
        next_act = FT.promote_next_action(
            conn, customer_id, link["id"], task["id"],
            actor="daily_acquisition", category_mode=False, research_only=False,
        )
        if next_act != "first_touch":
            raise ValueError("AI commercial release failed to convert task to first_touch")
        SV.log_change(
            conn, "customers", customer_id, "research_only_commercial_release",
            "research_only", "commercial_released",
            reason=admission["commercial_review_release"]["note"],
            actor=AI_RELEASE_ACTOR,
            evidence=compact_evidence,
        )
        return {"status": "released", "verdict": compact_evidence}

    if decision == "reject_nonbuyer_or_competitor":
        admission["commercial_review_release"] = {
            "released": False,
            "decision": "reject_nonbuyer_or_competitor",
            "adjudicated_by": AI_RELEASE_ACTOR,
            "adjudicated_at": stamp,
            "decision_evidence": compact_evidence,
            "auto_approve": False,
            "auto_send": False,
        }
        snap["product_admission_v3"] = admission
        conn.execute(
            "UPDATE crm_prospect_research_snapshots SET snapshot_json=? WHERE customer_id=? AND snapshot_json=?",
            (json.dumps(snap, ensure_ascii=False), customer_id, raw_snap_before),
        )
        transition(
            conn, task, AI_COMMERCIAL_REJECTED,
            f"ai_google_decision_reject:conf={verdict.get('action_confidence')}:buyer={verdict.get('is_genuine_additive_buyer_prob')}",
            close=True,
        )
        conn.execute(
            "UPDATE tasks SET processing_state=? WHERE id=?",
            (AI_COMMERCIAL_REJECTED, task["id"]),
        )
        SV.log_change(
            conn, "customers", customer_id, "research_only_commercial_release",
            "research_only", "ai_commercial_rejected",
            reason=f"Google Decision 自动否决非目标买家/竞品(conf={verdict.get('action_confidence')})",
            actor=AI_RELEASE_ACTOR,
            evidence=compact_evidence,
        )
        return {"status": "rejected", "verdict": compact_evidence}

    # Borderline / hold_insufficient_evidence: stay in COMMERCIAL_REVIEW with 24h cooldown
    next_due = (dt.datetime.now() + dt.timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    transition(
        conn, task, COMMERCIAL_REVIEW,
        f"ai_google_decision_hold:conf={verdict.get('action_confidence')}:score={verdict.get('fit_and_contact_quality_score')}",
    )
    conn.execute(
        "UPDATE tasks SET next_worker_at=? WHERE id=?",
        (next_due, task["id"]),
    )
    SV.log_change(
        conn, "tasks", task["id"], "ai_commercial_review_hold",
        "pending", "held_24h",
        reason=f"Google Decision 边界样本暂缓24h(conf={verdict.get('action_confidence')})",
        actor=AI_RELEASE_ACTOR,
        evidence=compact_evidence,
    )
    return {"status": "held", "verdict": compact_evidence}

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
