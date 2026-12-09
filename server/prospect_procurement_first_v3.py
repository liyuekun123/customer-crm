"""Evidence-led procurement stage for newly promoted prospects.
No network, model calls, approvals or sending in this module.
"""
from __future__ import annotations
import json, os, re
from collections import Counter, defaultdict
from urllib.parse import urlsplit
import lanjing_contact_priority as P
from db import now_str

FLAG="CRM_PROSPECT_PROCUREMENT_FIRST_V3"
BUYER={"named_procurement","procurement_department"}
RELATED={"named_technical","named_management","technical_department"}
PROSPECT_SOURCES={"Prospect Discovery","Hunter Discover AI"}
_NONPERSON_MARKETING_TOKENS=frozenset((
    "products","product","quality","trust","experience","home","contact","about",
    "chemical","chemicals","solutions","solution","services","service","menu",
    "welcome","plastics","plastic","polymers","polymer","masterbatch","speciality",
    "specialty","years","southern","northern","eastern","western","global","world",
    "group","company","industries","industry","manufacturing","packaging","supply",
    "hotline","support","careers","privacy","cookie","cookies","terms","copyright",
))
_NONPERSON_EXACT_PHRASES=frozenset((
    "high quality high","hong kong high","years experience high","you can trust",
    "home products","southern products","speciality chemical","specialty chemical",
    "contact us","about us","read more","learn more","our team","view all",
))


def is_nonperson_marketing_name(name: str | None) -> bool:
    """Reject obvious scraped marketing/UI slogans mistaken for person names."""
    clean = " ".join(str(name or "").split()).strip()
    if not clean:
        return True
    low = clean.casefold()
    if low in _NONPERSON_EXACT_PHRASES:
        return True
    words = re.findall(r"[a-z]+", low)
    if not words:
        return False
    if len(words) >= 2 and (words[0] == words[-1] or len(set(words)) == 1):
        return True
    if any(w in _NONPERSON_MARKETING_TOKENS for w in words):
        return True
    if low.startswith(("you can ", "we are ", "our ", "why ", "how ", "get ", "high ")):
        return True
    return False

def enabled():
    return os.environ.get(FLAG)=="1"

def table(conn,name,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    return bool(repo._lookup("post_link_table",*(name,)).fetchone())

def arr(raw):
    try:
        out=json.loads(raw or "[]")
        return out if isinstance(out,list) else []
    except (TypeError,ValueError):return []

def host(url):
    try:return (urlsplit(str(url) if "://" in str(url) else "//"+str(url)).hostname or "").lower().removeprefix("www.")
    except ValueError:return ""

def same_domain(url,domain):
    h=host(url);d=host(domain)
    return bool(d and h and (h==d or h.endswith("."+d)))

def norm(s):
    return " ".join(str(s or "").casefold().split())

def linked(conn,cid,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if not table(conn,"prospect_candidates",repository=repo):return None
    row=repo._lookup("post_link",*(cid,)).fetchone()
    return dict(row) if row else None

def technical(contact):
    return bool(contact.get("email") and contact.get("verify_result")=="通过"
        and contact.get("email_mx")==1 and contact.get("verified_at")
        and not contact.get("is_do_not_send")
        and norm(contact.get("email_status")) not in {"hard_bounce","invalid","bounce","退信","封禁"})

def official_prospect_contact(conn,p,contact,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    email=norm(contact.get("email"))
    purpose=P.classification(contact)
    cached_pages=None
    for row in repo.rows("official_accepted_contact",p["id"],email):
        r=dict(row)
        if not str(r.get("source_type") or "").startswith("company_"):continue
        if not same_domain(r.get("source_url"),p["domain"]):continue
        excerpt=norm(r.get("source_text"))
        matched_text=excerpt
        if email not in excerpt:
            # General/department company_* contacts often have source_text truncated
            # to the homepage header before the footer email; verify the literal
            # email on a stored same-domain website_page in prospect_evidence.
            # Named contacts keep the strict excerpt + page-span proof below.
            if purpose not in {"general_inquiry","procurement_department","technical_department"}:
                continue
            if cached_pages is None:
                try:
                    cached_pages=[dict(x) for x in repo.rows("category_pages",p["id"])] if table(conn,"prospect_evidence",repository=repo) else []
                except Exception:
                    cached_pages=[]
            page_hit=next(
                (norm(pg.get("raw_text")) for pg in cached_pages
                 if same_domain(pg.get("source_url"),p["domain"]) and email in norm(pg.get("raw_text"))),
                None,
            )
            if not page_hit:continue
            matched_text=page_hit
        role=norm(r.get("job_title") or r.get("department"))
        name=norm(r.get("name"))
        if purpose in {"named_procurement","named_technical","named_management"}:
            if not name or name!=norm(contact.get("name")) or name not in excerpt or not role or role not in excerpt or role!=norm(contact.get("role")):continue
            # Reuse the discovery role verifier's tight page-span proof; the
            # linked customer has since been promoted, not a second prospect.
            import prospect_contact_role_intelligence as RI
            if purpose=="named_management":
                # Management is not a purchasing role; require a fresh
                # independent named-role verifier instead of a loose excerpt.
                continue
            if not RI.named_buyer_page_proof(conn,{**p,"discovery_status":"qualified"},r,repository=repo):continue
        if purpose=="procurement_department" and not (P.BUYER.search(matched_text) or P.BUYER_ALIAS.fullmatch(email.partition("@")[0])):continue
        return True
    return False

def _qev_verified_enrichment_proof(conn,email,contact,*,repository=None,evidence=None):
    """Accept QEV-verified corporate personal emails enriched via B2B finder or pattern QEV."""
    if not technical(contact):
        return False
    raw_notes=str(contact.get("notes") or "")
    if ("【B2B邮箱查寻】" not in raw_notes and "【企业邮箱推断+QEV验证】" not in raw_notes):
        return False
    if email not in norm(raw_notes):
        return False
    name=str(contact.get("name") or "").strip()
    if not name or is_nonperson_marketing_name(name):
        return False
    if not table(conn,"crm_qev_verifications",repository=repository):
        return False
    if evidence is None:
        from approval_evidence_repository import EvidenceRepository
        evidence=EvidenceRepository(conn)
    q=evidence.qev(email)
    if not q:
        return False
    qd=dict(q)
    return bool(
        str(qd.get("verdict") or "").strip().lower()=="valid"
        and qd.get("accept_all")==0
        and qd.get("disposable")==0
        and qd.get("safe_to_send")==1
    )

def source_proof(conn,p,contact,*,repository=None,evidence=None):
    purpose=P.classification(contact)
    email=norm(contact.get("email"))
    if not email or not same_domain(email.rpartition("@")[2],p["domain"]):return False
    note=str(contact.get("verify_note") or "")
    source=str(contact.get("source") or "")
    notes=norm(contact.get("notes"))
    if purpose in {"named_procurement","named_technical","named_management"}:
        first_party_note_ok = (
            note == "current_first_party_named_role_and_mx_verified"
            or (note == "MX 可达" and "证据等级：已读取源页面" in str(contact.get("notes") or ""))
        )
        if (first_party_note_ok
                and source.startswith("External Agent API:public_procurement_research:")
                and same_domain(source.split("public_procurement_research:",1)[1],p["domain"])
                and norm(contact.get("name")) in notes
                and norm(contact.get("role")) in notes and email in notes):
            return True
        if _qev_verified_enrichment_proof(conn,email,contact,repository=repository,evidence=evidence):
            return True
    if purpose=="procurement_department" and note.startswith("公开名录采购部门邮箱MX技术通过") and "证据等级：已读取源页面" in str(contact.get("notes") or ""):
        return True
    if official_prospect_contact(conn,p,contact,repository=repository):return True
    if source.startswith("Agent官网研究:") and same_domain(source.split(":",1)[1],p["domain"]) and email in notes:
        if purpose=="general_inquiry":return True
        if purpose=="procurement_department" and P.BUYER.search(notes):return True
        # Named roles must have independent current name/role/email verification.
    return False

def research_complete(row):
    # Completed native AI research counts as valid coverage even when keyless
    # third-party search engines (Bing/DDG) are degraded or rate-limited.
    if not row or row["status"]!="done_no_buyer":return False
    coverage=arr(row.get("queries_json"))
    return any(x.get("category")=="ai_live_public_source" and x.get("status")=="completed" for x in coverage if isinstance(x,dict))

def _bounded_held_referral(conn,cid,research,contacts):
    """Reuse an independently verified first-party address after completed AI research.

    Unopenable 403 hints (e.g. login-walled LinkedIn snippets) no longer
    permanently veto generic info@ referral fallback.
    """
    if not research or research["status"]!="done_no_buyer":return set()
    coverage=arr(research.get("queries_json"))
    if not any(isinstance(x,dict) and x.get("category")=="ai_live_public_source"
               and x.get("status")=="completed" for x in coverage):return set()
    if not table(conn,"lanjing_generic_draft_reviews"):return set()
    from approval_evidence_repository import EvidenceRepository
    import lanjing_generic_recipient_review as G
    from email_outbox_service import compute_content_hash
    approved=set()
    for row in conn.execute("""SELECT m.*,g.started_at AS review_started_at
         FROM lanjing_generic_draft_reviews g JOIN email_outbox m ON m.id=g.email_id
         WHERE g.customer_id=? AND g.state IN ('research','ready_for_fallback_rewrite')
         AND g.held_at=m.review_held_at AND m.review_held_at IS NOT NULL""",(cid,)):
        mail=dict(row)
        if not G._unapproved_untouched(mail) or not G._eligible_cold_review(conn,mail):continue
        if compute_content_hash(mail)!=mail.get("content_hash"):continue
        if G._completed_ai_research_count(conn,cid,mail["review_started_at"])<G.RESEARCH_ATTEMPT_LIMIT:continue
        for ct in contacts:
            if norm(ct.get("email"))!=norm(mail.get("to_addr")):continue
            if EvidenceRepository(conn).linked_official_contact(cid,ct):
                approved.add(ct["id"])
    return approved


def assessment(conn,cid,*,repository=None,evidence=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    p=linked(conn,cid,repository=repo)
    if not p:
        customer=repo._lookup("procurement_customer_source",*(cid,)).fetchone()
        if customer and customer["source_primary"] in PROSPECT_SOURCES:
            return {"scoped":True,"ready":False,"state":"promotion_link_unverified","selected_contact_id":None}
        return {"scoped":False,"ready":True,"state":"not_prospect"}
    row=repo._lookup("procurement_row",*(cid,)).fetchone() if table(conn,"crm_procurement_research",repository=repo) else None
    research=dict(row) if row else None
    contacts=[dict(x) for x in repo._lookup("procurement_contacts",*(cid,))]
    import quickemailverification_service as QEV
    verified=[x for x in contacts if technical(x)]
    if evidence is not None:
        from postgres_qev_gate import RecoveryDraftEvidence,GenericPrewriteEvidence,RecoveryClaimEvidence,RecoverySwapEvidence,ProcurementAdmissionEvidence,DependencyEvidence
        if type(evidence) not in (RecoveryDraftEvidence,GenericPrewriteEvidence,RecoveryClaimEvidence,RecoverySwapEvidence,ProcurementAdmissionEvidence,DependencyEvidence) or evidence.conn is not conn or repo.conn is not conn or not repo.index:
            raise PermissionError("Isolated procurement evidence required")
    if repo.index and verified and evidence is None and not getattr(conn,"_is_pg_compat",False):
        raise NotImplementedError("PostgreSQL procurement verified-contact evidence repository not yet integrated")
    from approval_evidence_repository import EvidenceRepository
    if evidence is None:evidence=EvidenceRepository(conn)
    usable=[x for x in verified if not QEV.explicitly_invalid(conn,x["email"],repository=evidence)]
    # A terminal address review is NOT a DNC or a role downgrade. Exclude
    # that exact address from automatic route selection only while the
    # original task owns its unresolved, already-attempted dependency.
    import prospect_first_touch_qev as QDEP
    held=set()
    for t in repo._lookup("procurement_held_tasks",*(cid,)):
        d=QDEP.active(t)
        if d and d.get("state")=="review" and d.get("reason")=="qev_paid_or_terminal_evidence_review":
            ct=next((x for x in usable if x["id"]==d.get("contact_id") and QEV.normalize(x["email"])==d.get("email")),None)
            if ct and table(conn,"crm_qev_verifications",repository=repo):
                q=evidence.qev(d["email"])
                if not QEV.assess_cached(conn,q,d["email"],customer_id=cid,contact_id=ct["id"],repository=evidence)["allowed"]:held.add(ct["id"])
    usable=[x for x in usable if x["id"] not in held]
    proved=[x for x in usable if P.cold_referral_eligible(x) and source_proof(conn,p,x,repository=repo,evidence=evidence)]
    qev_ready=[]
    if table(conn,"crm_qev_verifications",repository=repo):
        for x in usable:
            verdict=evidence.qev(norm(x["email"]))
            if verdict and QEV.assess_cached(conn,verdict,x["email"],customer_id=cid,contact_id=x["id"],repository=evidence)["allowed"]:
                qev_ready.append(x)
    buyers=sorted([x for x in proved if P.classification(x) in BUYER],key=P.priority)
    related=sorted([x for x in proved if P.classification(x) in RELATED and not P.SALES_ROLE.search(str(x.get("role") or ""))],key=P.priority)
    generic=sorted([x for x in proved if P.classification(x)=="general_inquiry"],key=P.priority)
    # All role evidence and technical checks are exposed separately; never
    # call a name-only lead verified, or infer a person from a shared alias.
    # Ignore obvious scraped marketing/UI slogans without an email so they
    # cannot pollute named-lead counts or block verified routes.
    hints=[x for x in contacts if x.get("name") and not x.get("is_do_not_send")
        and (x.get("email") or not is_nonperson_marketing_name(x.get("name")))
        and (P.BUYER.search(str(x.get("role") or "")) or P.RELATED.search(str(x.get("role") or "")) or P.MANAGEMENT.search(str(x.get("role") or "")))]
    pending_buyer=[x for x in contacts if not x.get("is_do_not_send") and P.classification(x) in BUYER and x.get("email") and x not in buyers and norm(x.get("email_status")) not in {"hard_bounce","invalid","bounce","退信","封禁"}]
    ready=[];state="research_due"
    enrichment_state={"pending":False,"reason":"not_evaluated","unattempted_domain_b2b":False,"unattempted_named_count":0}
    complete=research_complete(research)
    limited=set()
    if not complete and not buyers and not related and not pending_buyer:
        limited=_bounded_held_referral(conn,cid,research,[x for x in generic if x in qev_ready])
    if buyers:ready=buyers;state="buyer_route_ready"
    elif (complete or limited) and not pending_buyer and not any(
            P.BUYER.search(str(x.get("role") or "")) for x in hints):
        if related:
            ready=related
            state="related_route_ready"
        else:
            # Before falling back to generic info@ referral, enforce that B2B
            # domain/person lookup and non-catch-all pattern+QEV have run.
            try:
                import procurement_b2b_email_finder_service as B2B
                import procurement_enrichment_hints as HINTS
                enrichment_state=HINTS.enrichment_pending_summary(
                    conn,
                    cid,
                    p.get("domain"),
                    research,
                    contacts,
                    b2b_configured=bool(B2B.active_configured_providers(conn)),
                    qev_configured=bool(QEV.configured()),
                )
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("prospect_procurement_first_v3 enrichment check failed for %s: %s", cid, exc)
                enrichment_state={"pending":False,"reason":"enrichment_check_error:"+type(exc).__name__,"unattempted_domain_b2b":False,"unattempted_named_count":0}
            if enrichment_state.get("pending"):
                ready=[]
                state="enrichment_pending"
            else:
                ready=generic if complete else [x for x in generic if x["id"] in limited]
                state="referral_ready" if ready else "human_contact_review"
    elif pending_buyer and research and research["status"] in {"done","done_no_buyer"}:state="buyer_verification_pending"
    elif research:
        state={"done":"buyer_evidence_review","done_no_buyer":"coverage_or_contact_review","deferred":"research_deferred","retry":"research_retry","identity_hold":"identity_hold","running":"researching","superseded":"identity_hold"}.get(research["status"],"research_due")
    import prospect_post_promotion_v3 as POST
    post=repo._lookup("procurement_post",*(POST.TYPE,cid)).fetchone() if POST.enabled() else None
    if post and post["processing_state"] in (POST.DUE,POST.RUNNING,POST.REVIEW):
        state=post["processing_state"];ready=[]
    return {"scoped":True,"candidate_id":p["id"],"ready":bool(ready),"state":state,
        "enrichment_pending":enrichment_state,
        "post_promotion_state":post["processing_state"] if post else None,
        "business_next_due_at":post["next_worker_at"] if post else None,
        "business_reason":str(post["note"] or "").rsplit("V3 post-promotion: ",1)[-1][:200] if post else None,
        "route_ids":[x["id"] for x in ready],"selected_contact_id":ready[0]["id"] if ready else None,
        "purpose":P.classification(ready[0]) if ready else None,
        "coverage_basis":"completed_research_with_sources" if complete else
            "bounded_held_referral_with_retained_first_party_source" if ready and limited else None,
        "research_status":research["status"] if research else None,
        "next_due_at":research.get("next_due_at") if research else None,
        "last_error":research.get("last_error") if research else None,
        "attempts":research.get("attempt_count",0) if research else 0,
        "verified_buyer_count":len(buyers),"named_buyer_verified":any(P.classification(x)=="named_procurement" for x in buyers),
        "buyer_role_lead":any(P.classification(x) in BUYER or P.BUYER.search(str(x.get("role") or "")) for x in contacts),
        "named_buyer_lead":any(P.BUYER.search(str(x.get("role") or "")) for x in hints),
        "technical_email_count":len(verified),"qev_eligible_email_count":len(qev_ready),"pending_buyer_count":len(pending_buyer),
        "named_leads_without_ready_email":[{"contact_id":x["id"],"name":x["name"],"role":x.get("role"),"source":x.get("source")} for x in hints if not technical(x) or x not in proved]}

def admission(conn,cid,contact,*,repository=None,evidence=None):
    if not enabled():return {"allowed":True,"scoped":False}
    a=assessment(conn,cid,repository=repository,evidence=evidence)
    if not a["scoped"]:return {"allowed":True,**a}
    import prospect_post_promotion_v3 as POST
    if POST.enabled() and POST.blocks_business(conn,cid,repository=repository):
        return {**a,"allowed":False,"reason":"business_evidence_review"}
    allowed=a["ready"] and contact.get("id")==a["selected_contact_id"]
    return {"allowed":allowed,**a,"reason":None if allowed else "procurement_first:"+a["state"]}

def seed(conn,cid,*,repository=None):
    if not enabled():return
    import lanjing_procurement_contact_research_service as R
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    if not repo.index:R.ensure_schema(conn)
    stamp=now_str()
    repo._lookup("procurement_seed",cid,R.VERSION,stamp,stamp,stamp)

def reconcile(conn,limit=5):
    """Reuse one open original research task; only automatic admissions.
    Never convert category/canary/manual tasks or touch historical outbox.
    """
    if not enabled():return {"converted":0}
    import prospect_first_touch_v3 as FT
    import prospect_product_readiness_v3 as PRODUCT
    converted=[]
    seeded=[]
    if table(conn,"crm_procurement_research"):
        for r in conn.execute("""SELECT c.id FROM customers c JOIN prospect_candidates p ON p.crm_customer_id=c.id AND c.source_ref=p.id
             LEFT JOIN crm_procurement_research r ON r.customer_id=c.id
             WHERE c.source_primary IN ('Prospect Discovery','Hunter Discover AI') AND p.discovery_status='promoted_to_crm'
               AND c.excluded=0 AND coalesce(c.merged_into,'')='' AND c.status IN ('待背调','待开发','已发邮件','已发WhatsApp','已双渠道发送')
               AND r.customer_id IS NULL ORDER BY c.created_at,c.id LIMIT ?""",(limit,)).fetchall():
            seed(conn,r["id"]);seeded.append(r["id"])
    rows=conn.execute("""SELECT t.id,t.customer_id,p.id candidate_id FROM tasks t
      JOIN prospect_candidates p ON p.crm_customer_id=t.customer_id
      JOIN customers c ON c.id=t.customer_id AND c.source_ref=p.id
      WHERE t.task_type='prospect_business_research_v2' AND t.status='open'
      AND t.processing_state='research_due' AND c.source_primary='Prospect Discovery'
      AND c.excluded=0 AND coalesce(c.merged_into,'')=''
      AND p.discovery_status='promoted_to_crm'
      AND EXISTS(SELECT 1 FROM change_log cl WHERE cl.entity='prospect_candidates' AND cl.entity_id=p.id
           AND cl.field='discovery_status' AND cl.new_value='promoted_to_crm' AND cl.actor IN ('agent','daily_acquisition','worker'))
      ORDER BY t.created_at,t.id""").fetchall()
    for r in rows:
        if len(converted)>=limit:break
        cid=r["customer_id"]
        if PRODUCT.research_only_admission(conn,cid) or FT.v2_review_required(cid):continue
        if not assessment(conn,cid)["ready"]:continue
        if FT.promote_next_action(conn,cid,r["candidate_id"],r["id"],actor="daily_acquisition",category_mode=False,research_only=False)=="first_touch":
            converted.append(r["id"])
    return {"converted":len(converted),"task_ids":converted,"seeded":seeded}

def report(conn):
    import acquisition_commercial_feedback_v3 as FEEDBACK
    import datetime as dt
    from collections import defaultdict
    counts=Counter();states=Counter();items=[];leads=[];by_role=defaultdict(Counter)
    deadline=dt.datetime.fromisoformat(now_str())
    for r in conn.execute("""SELECT p.*,c.name crm_name,c.excluded,c.merged_into FROM prospect_candidates p
      JOIN customers c ON c.id=p.crm_customer_id WHERE p.discovery_status='promoted_to_crm'
      AND c.source_primary='Prospect Discovery' AND c.source_ref=p.id ORDER BY p.id""").fetchall():
        p=dict(r);cid=p["crm_customer_id"];a=assessment(conn,cid)
        counts["customers"]+=1;states[a["state"]]+=1
        for k in ("buyer_role_lead","named_buyer_lead","named_buyer_verified","ready"):counts[k]+=int(bool(a[k]))
        counts["verified_buyer_customers"]+=int(a["verified_buyer_count"]>0)
        counts["technical_email_customers"]+=int(a["technical_email_count"]>0)
        counts["qev_eligible_customers"]+=int(a["qev_eligible_email_count"]>0)
        sent=conn.execute("SELECT * FROM email_outbox WHERE customer_id=? AND sent_at IS NOT NULL ORDER BY sent_at,id LIMIT 1",(cid,)).fetchone()
        e=FEEDBACK.events(conn,p,dt.datetime.min,deadline,Counter())
        counts["sent_customers"]+=int(bool(sent))
        counts["human_reply_after_send"]+=int(bool(sent and any(x>=FEEDBACK.C.stamp(sent["sent_at"]) for x in e.get("human_reply",[]))))
        if sent:
            s=dict(sent);ct=conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=? AND lower(email)=lower(?)",(s.get("contact_id"),cid,s.get("to_addr"))).fetchone()
            purpose=P.classification(dict(ct) if ct else {"email":s.get("to_addr")})
            by_role[purpose]["sent"]+=1
            # Historical role and customer-level reply attribution are explicitly
            # descriptive, never causal or sufficient to change priority.
            by_role[purpose]["positive_customer_after_send"]+=int(bool(e.get("positive_reply_after_sent")))
        item={"customer_id":cid,"company":p["crm_name"],**a,"has_sent_email":bool(sent)}
        items.append(item)
        if not p["excluded"] and not p["merged_into"]:
            for lead in a["named_leads_without_ready_email"]:
                u=str(lead.get("source") or "")
                m=re.search(r"https://(?:[a-z]{2,3}\.)?linkedin\.com/in/[^\s<>'\"]+",u,re.I)
                leads.append({"customer_id":cid,"company":p["crm_name"],**lead,"linkedin_url":m.group(0) if m else None,"current_role_verified":False})
    def metric(n,d):
        return {"numerator":counts[n],"denominator":counts[d],
                "rate":round(counts[n]/counts[d],4) if counts[d] else None}
    import outcome_stability_service as LEARNING
    # Existing stable contact-role recommendations require mature positive
    # outcomes, not the new snapshot or historical mutable role labels.
    learning=LEARNING.calculate(conn)
    recommendations=[x for x in learning.get("stable_apply_candidates",[]) if x.get("dimension")=="contact_role"]
    return {"version":"procurement-first-v3","enabled":enabled(),"checked_at":now_str(),
        "counts":dict(counts),"states":dict(states),"items":items,"linkedin_leads":leads,
        "rates":{"named_buyer_discovery":metric("named_buyer_lead","customers"),
                 "verified_buyer_route":metric("verified_buyer_customers","customers"),
                 "technical_email":metric("technical_email_customers","customers"),
                 "qev_eligible_email":metric("qev_eligible_customers","customers"),
                 "human_reply_after_email":metric("human_reply_after_send","sent_customers")},
        "role_learning":{"status":learning.get("status"),"recommendations":recommendations,"auto_apply":False},
        "historical_first_sent_by_current_role":{k:dict(v) for k,v in by_role.items()},
        "learning":"advisory_only; historical role may have changed; reuse V3-11 mature attributed positive replies; no auto rank changes",
        "safety":{"read_only":True,"auto_approve":False,"auto_send":False}}
