"""Intake-owned dependency states, exact-address QEV recovery and business evidence.
No mail generation, external calls, or implicit contact/send authority.
"""
from __future__ import annotations
import json,datetime as dt
from collections import Counter
import customer_intake as INTAKE
import lanjing_intake_progress_service as PROGRESS
import quickemailverification_service as Q
import services as SV
from db import now_str

WAIT="qev_wait"
REVIEW="qev_evidence_review"
OLD="copy_generation:qev_"
WAIT_REASONS={"qev_verification_pending","qev_verification_running","qev_mx_check_running",
              "qev_mx_retry","qev_queued","qev_retry","qev_verifying","qev_mx_checking",
              "qev_api_key_missing"}
INVALID={"qev_blocked","qev_email_syntax_invalid","qev_mx_blocked"}
ACTOR="lanjing_intake_dependency_recovery"

def table(conn,name):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone())

def enabled():
    import os
    return os.environ.get("CRM_PROSPECT_POST_PROMOTION_V3")=="1"

def business_evidence(conn,cid,*,repository=None,receipt_root=None):
    """Same stored-evidence contract as the Intake first-touch worker."""
    progress=PROGRESS.project(conn,cid,repository=repository,receipt_root=receipt_root)
    if not progress:return {"ready":False,"missing":["intake_link"],"reason":"intake_link_unverified"}
    missing=[s["key"] for s in progress["stages"][:3] if not s["done"]]
    return {"ready":not missing,"missing":missing,
            "reason":"intake_business_evidence_ready" if not missing else "intake_business_"+missing[0]+"_missing"}

def _move(conn,j,stage,reason,contact_id=None,delay=0,*,repository=None):
    stamp=now_str()
    due=(dt.datetime.fromisoformat(stamp)+dt.timedelta(minutes=delay)).strftime("%Y-%m-%d %H:%M:%S")
    if j["stage"]==stage and j["last_error"]==reason and contact_id in (None,j["contact_id"]):
        return False
    changed=repository.move(j,stage,reason,contact_id,due,stamp) if repository else conn.execute("""UPDATE crm_intake_trial_jobs SET stage=?,last_error=?,contact_id=COALESCE(?,contact_id),
        next_attempt_at=?,updated_at=? WHERE customer_id=? AND stage=? AND IFNULL(last_error,'')=?
        AND outbox_id IS NULL""",(stage,reason,contact_id,due,stamp,j["customer_id"],j["stage"],j["last_error"] or "")).rowcount
    if changed:SV.log_change(conn,"crm_intake_trial_jobs",j["customer_id"],"dependency_state",j["stage"],stage,
        reason=reason,actor=ACTOR,evidence={"contact_id":contact_id or j["contact_id"]},write_row=repository.audit_row if repository else None)
    return bool(changed)

def _soft_customer(conn,cid,*,repository=None):
    import lanjing_intake_trial_service as TRIAL
    c=TRIAL._entry(conn,cid,repository=repository)
    if not c or c.get("stop_reason") or c.get("stop_note") or TRIAL.HARD_STOP.search(str(c.get("notes") or "")):return None
    return c

def _qev_job(conn,cid,*,repository=None):
    r=repository.trial_job(cid) if repository else conn.execute("SELECT * FROM crm_intake_trial_jobs WHERE customer_id=?",(cid,)).fetchone()
    return dict(r) if r else None

def _alternative(conn,j,c,invalid_contact_id=None,*,repository=None):
    import lanjing_intake_trial_service as TRIAL
    cid=c["id"]
    invalid_id=invalid_contact_id or j["contact_id"]
    replacement=TRIAL._candidate(conn,c,repository=repository)
    if replacement and replacement["id"]!=invalid_id:
        _move(conn,j,"pending","qev_invalid_alternative_available",replacement["id"],repository=repository)
        return "alternative_ready"
    # Existing Intake research worker gets one new source-discovery pass per
    # definitively invalid selected contact. No reset of paid/website attempts.
    old=repository.research_job(cid) if repository else conn.execute("""SELECT id FROM crm_intake_research_jobs WHERE customer_id=?
        ORDER BY created_at DESC LIMIT 1""",(cid,)).fetchone()
    if old:
        ref="qev_invalid_replacement:"+str(invalid_id or "")
        seen=repository.research_seen(old["id"],ref) if repository else conn.execute("""SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs'
            AND entity_id=? AND field='qev_invalid_replacement' AND new_value=?""",(old["id"],ref)).fetchone()
        if not seen:
            changed=repository.retry_research(old["id"],now_str()) if repository else conn.execute("""UPDATE crm_intake_research_jobs SET status='retry',due_at=?,
                last_error='qev_invalid_alternative_source_research',updated_at=?
                WHERE id=? AND status IN ('done','needs_human','auto_deferred','evidence_exhausted')""",
                (now_str(),now_str(),old["id"])).rowcount
            if changed:
                SV.log_change(conn,"crm_intake_research_jobs",old["id"],"qev_invalid_replacement",None,ref,
                    reason="exact invalid address; bounded independent alternative-source research",actor=ACTOR,write_row=repository.audit_row if repository else None)
    _move(conn,j,"contact_research_pending","official_contact_missing_or_suppressed",invalid_id,delay=60,repository=repository)
    return "alternative_research"

def reconcile_qev(conn,limit=200,*,repository=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Intake dependency connection mismatch")
    evidence=repository.identity if repository else None
    qev_repo=repository.qev_repo if repository else None
    if repository is None and (not table(conn,"crm_intake_trial_jobs") or not table(conn,"crm_qev_verifications")):return {}
    rows=repository.due_qev() if repository else conn.execute("""SELECT j.* FROM crm_intake_trial_jobs j JOIN customers c ON c.id=j.customer_id
        WHERE c.source_primary='Customer Intake' AND c.excluded=1 AND c.status='待背调'
        AND c.exclude_reason=? AND IFNULL(c.merged_into,'')='' AND j.outbox_id IS NULL
        AND (j.stage IN (?,?) OR (j.stage IN ('needs_human','retry') AND j.last_error LIKE 'copy_generation:qev_%'))
        ORDER BY j.updated_at,j.customer_id""",(INTAKE.HOLD,WAIT,REVIEW)).fetchall()
    counts=Counter()
    for row in rows:
        if sum(counts.values())>=limit:break
        j=dict(row);cid=j["customer_id"];c=_soft_customer(conn,cid,repository=repository)
        if not c:continue
        if (repository.has_outbox(cid) if repository else conn.execute("SELECT 1 FROM email_outbox WHERE customer_id=? LIMIT 1",(cid,)).fetchone()):continue
        ct=repository.contact(cid,j["contact_id"]) if repository else conn.execute("SELECT * FROM contacts WHERE customer_id=? AND id=?",(cid,j["contact_id"])).fetchone()
        if not ct or ct["is_do_not_send"] or ct["verify_result"] in ("退信","封禁","无MX","语法非法"):
            if _move(conn,j,REVIEW,"qev_contact_changed_or_restricted",repository=repository):counts["contact_review"]+=1
            continue
        addr=Q.normalize(ct["email"])
        if not addr:
            counts[_alternative(conn,j,c,repository=repository)]+=1;continue
        q=evidence.qev(addr) if evidence else conn.execute("SELECT * FROM crm_qev_verifications WHERE email=?",(addr,)).fetchone()
        proof=Q.assess_cached(conn,q,addr,customer_id=cid,contact_id=ct["id"],repository=evidence)
        if proof["allowed"]:
            if _move(conn,j,"pending","qev_verified_resume",ct["id"],repository=repository):counts["resumed"]+=1
        elif Q.explicitly_invalid(conn,addr,repository=evidence) or (q and q["status"]=="mx_blocked"):
            counts[_alternative(conn,j,c,repository=repository)]+=1
        elif q and Q.attempt_policy(conn,addr,q,repository=qev_repo)['has_attempt'] and q['status']=='retry' and not Q.attempt_policy(conn,addr,q,repository=qev_repo)['retryable']:
            if _move(conn,j,REVIEW,"qev_technical_attempts_exhausted_or_manual_review",repository=repository):counts["evidence_review"]+=1
        elif q and (q["status"] in ("uncertain","historical_reachable") or (q["verdict"] is not None and not proof["allowed"])):
            if _move(conn,j,REVIEW,proof.get("reason") or "qev_uncertain",repository=repository):counts["evidence_review"]+=1
        else:
            if _move(conn,j,WAIT,"qev_verification_pending",ct["id"],delay=7,repository=repository):counts["waiting"]+=1
            # Never issue a paid call here. Queue once if there is no durable
            # verification record; Q.gate owns one-attempt/receipt protections.
            if q is None and Q.required():
                if repository:repository.admit(addr,cid,ct["id"])
                else:Q.gate(conn,addr,customer_id=cid,contact_id=ct["id"],lane="intake_dependency_recovery")
    return dict(counts)

def category_audit(conn,owner=None,*,due_only=False,limit=None,repository=None,receipt_root=None):
    if repository is not None and repository.conn is not conn:raise ValueError("Intake dependency connection mismatch")
    rows=repository.category_rows(owner,due_only=due_only,limit=limit,stamp=now_str()) if repository else conn.execute("""SELECT j.customer_id,c.owner_user_id,c.country,c.domain,r.id research_id,
        r.status research_status,r.attempts,r.last_error research_error
        FROM crm_intake_trial_jobs j JOIN customers c ON c.id=j.customer_id
        LEFT JOIN crm_intake_research_jobs r ON r.customer_id=c.id
        WHERE j.stage='category_evidence_waiting' AND j.outbox_id IS NULL
        AND c.source_primary='Customer Intake' AND c.excluded=1 AND c.status='待背调'
        AND c.exclude_reason=? AND IFNULL(c.merged_into,'')=''
        AND (? IS NULL OR c.owner_user_id=?)""" +
        (" AND (j.next_attempt_at<=? OR c.updated_at>j.updated_at OR r.updated_at>j.updated_at)" if due_only else "") +
        " ORDER BY j.next_attempt_at,j.customer_id" + (" LIMIT ?" if limit is not None else ""),
        (INTAKE.HOLD,owner,owner,*([now_str()] if due_only else []),*([limit] if limit is not None else []))).fetchall()
    result=[]
    for raw in rows:
        r=dict(raw);e=business_evidence(conn,r["customer_id"],repository=repository,receipt_root=receipt_root) if repository else business_evidence(conn,r["customer_id"]);m=e["missing"]
        reason="ready" if e["ready"] else "official_evidence_missing" if "official" in m else "industry_evidence_missing" if "industry" in m else "identity_fields_missing"
        result.append({**r,**e,"route":reason})
    return result

def reconcile_business(conn,limit=3,*,repository=None,receipt_root=None):
    """Recover ready rows on *all* saved evidence, then bounded official
    category recrawl only for actual first-party category gaps. Other
    identity/domain failures remain explicit, with their own research worker.
    """
    counts=Counter();stamp=now_str()
    if repository is not None and repository.conn is not conn:raise ValueError("Intake dependency connection mismatch")
    audit_kw={"write_row":repository.audit_row} if repository else {}
    for r in (category_audit(conn,due_only=True,limit=30,repository=repository,receipt_root=receipt_root) if repository else category_audit(conn,due_only=True,limit=30)):
        cid=r["customer_id"]
        if r["ready"]:
            j=_qev_job(conn,cid,repository=repository)
            if _move(conn,j,"pending","business_evidence_ready_resume",repository=repository):
                counts["resumed"]+=1
                if repository:repository.wake_procurement(cid,stamp)
                elif table(conn,"crm_procurement_research"):
                    conn.execute("""UPDATE crm_procurement_research SET next_due_at=?,last_error='intake_business_evidence_ready',updated_at=?
                        WHERE customer_id=? AND status='deferred' AND last_error LIKE 'intake_business_%_missing'""",(stamp,stamp,cid))
        elif r["route"]=="identity_fields_missing" and not r["country"] and r["domain"] and r["research_status"]=="done" and counts["country_recheck"]<limit:
            seen=repository.category_seen(r["research_id"],"country") if repository else conn.execute("""SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs'
                AND entity_id=? AND field='v3_intake_country_recheck'""",(r["research_id"],)).fetchone()
            if not seen:
                changed=repository.category_retry(r["research_id"],stamp,"country") if repository else conn.execute("""UPDATE crm_intake_research_jobs SET status='retry',due_at=?,updated_at=?,
                    last_error='v3_intake_country_recheck' WHERE id=? AND status='done'""",(stamp,stamp,r["research_id"])).rowcount
                if changed:
                    SV.log_change(conn,"crm_intake_research_jobs",r["research_id"],"v3_intake_country_recheck",None,"one_exact_site_office_geo_check",
                        reason="existing official business evidence; verify only missing country using same company website",actor=ACTOR,**audit_kw)
                    counts["country_recheck"]+=1
        elif r["route"]=="industry_evidence_missing" and r["research_status"]=="done" and r["research_id"] and counts["recrawl"]<limit:
            seen=repository.category_seen(r["research_id"],"industry") if repository else conn.execute("""SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs'
               AND entity_id=? AND field IN ('v3_intake_category_refresh','official_sector_catalogue_recovery')""",(r["research_id"],)).fetchone()
            if seen:
                _category_checkpoint(conn,cid,stamp,repository=repository);continue
            changed=repository.category_retry(r["research_id"],stamp,"industry") if repository else conn.execute("""UPDATE crm_intake_research_jobs SET status='retry',due_at=?,updated_at=?,
                last_error='official_sector_catalogue_retry' WHERE id=? AND status='done'""",(stamp,stamp,r["research_id"])).rowcount
            if changed:
                SV.log_change(conn,"crm_intake_research_jobs",r["research_id"],"v3_intake_category_refresh",None,"one_bounded_category_recrawl",
                    reason="saved first-party evidence lacks business classification; reuse production catalogue crawler once",actor=ACTOR,**audit_kw)
                counts["recrawl"]+=1
        if not r["ready"]:
            if r["research_status"]=="done" and ((r["route"]=="identity_fields_missing" and counts["country_recheck"]>=limit) or (r["route"]=="industry_evidence_missing" and counts["recrawl"]>=limit)):
                # Only still unqueued jobs remain due; already scheduled
                # rows have the durable one-off marker.
                if not (repository.category_seen(r["research_id"],"any") if repository else conn.execute("SELECT 1 FROM change_log WHERE entity='crm_intake_research_jobs' AND entity_id=? AND field IN ('v3_intake_country_recheck','v3_intake_category_refresh','official_sector_catalogue_recovery')",(r["research_id"],)).fetchone()):
                    continue
            _category_checkpoint(conn,cid,stamp,repository=repository)
    return dict(counts)

def _category_checkpoint(conn,cid,stamp,*,repository=None):
    # Rotate genuinely unresolved customers; any newer saved evidence
    # overrides the checkpoint. Do not spin over the same first 60 rows.
    next_at=(dt.datetime.fromisoformat(stamp)+dt.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    if repository:repository.category_checkpoint(cid,next_at,stamp)
    else:conn.execute("""UPDATE crm_intake_trial_jobs SET next_attempt_at=?,updated_at=?
        WHERE customer_id=? AND stage='category_evidence_waiting'""",(next_at,stamp,cid))

def recover_known_domain_country(conn,c,*,resolver=None,repository=None):
    """Independently verify same existing company site; no domain/country
    guess, no erasure of existing business evidence."""
    if repository is not None and (repository.conn is not conn or resolver is None):raise ValueError("Explicit isolated country resolver required")
    from urllib.parse import urlsplit
    from zoneinfo import ZoneInfo
    import prospect_source_identity_resolver as RES
    domain=PROGRESS._host(c.get("domain"))
    if c.get("country") or not domain:return {"ok":False,"reason":"country_or_domain_changed"}
    home="https://"+domain+"/"
    if resolver and repository is None:
        result=resolver({"company_name":c["name"],"source_url":home},country="")
    else:
        result=(resolver or RES.resolve_official_site)({"company_name":c["name"],"source_url":home,
            "evidence_urls":[home]},country="",search_queries=[],site_check_cap=1)
    found=result.get("resolution") or {};proof=found.get("evidence") or {};geo=proof.get("office_geo") or {}
    url=urlsplit(str(geo.get("source_url") or ""))
    if (result.get("status")!="verified" or found.get("confidence")!="high" or not proof.get("homepage_match")
        or int(proof.get("website_pages_checked") or 0)<1 or PROGRESS._host(found.get("domain"))!=domain
        or geo.get("evidence_kind")!="verified_first_party_office_address" or url.scheme!="https"
        or PROGRESS._host(url.netloc)!=domain or not geo.get("country") or not geo.get("tz")):
        return {"ok":False,"reason":"same_site_office_geo_unverified"}
    try:ZoneInfo(geo["tz"])
    except (ValueError,KeyError):return {"ok":False,"reason":"invalid_office_timezone"}
    if (repository.domain_collision(c["id"],c["domain"]) if repository else conn.execute("SELECT 1 FROM customers WHERE id<>? AND IFNULL(merged_into,'')='' AND lower(trim(domain))=lower(trim(?)) LIMIT 1",(c["id"],c["domain"])).fetchone()):
        return {"ok":False,"reason":"official_domain_collision"}
    changed=repository.save_country(c,geo["country"],geo["tz"],now_str()) if repository else conn.execute("""UPDATE customers SET country=?,tz=CASE WHEN trim(IFNULL(tz,''))='' THEN ? ELSE tz END,updated_at=?
        WHERE id=? AND domain=? AND trim(IFNULL(country,''))='' AND source_primary='Customer Intake'
        AND excluded=1 AND status='待背调' AND exclude_reason=? AND IFNULL(merged_into,'')=''""",
        (geo["country"],geo["tz"],now_str(),c["id"],c["domain"],INTAKE.HOLD)).rowcount
    if changed:
        SV.log_change(conn,"customers",c["id"],"country",None,geo["country"],reason="verified first-party office address",actor=ACTOR,evidence={"source_url":geo["source_url"],"excerpt":str(geo.get("excerpt") or "")[:260]},write_row=repository.audit_row if repository else None)
        if not c.get("tz"):SV.log_change(conn,"customers",c["id"],"tz",None,geo["tz"],reason="verified first-party office address",actor=ACTOR,write_row=repository.audit_row if repository else None)
    return {"ok":bool(changed),"reason":"country_verified" if changed else "identity_changed"}

def release_old_reservations(conn,now=None):
    """Only exact obsolete reserve delays, while owner has real capacity."""
    import lanjing_procurement_contact_research_service as P
    from prospect_promotion_repository import PromotionRepository
    repo=PromotionRepository(conn,dialect="sqlite")
    now=now or now_str()
    return _release_old_reservations(conn,now,repository=repo,
        budget_for_owner=lambda owner:P._provider_research_budget(conn,now,owner_user_id=owner))


def _release_old_reservations(conn,now,*,repository,budget_for_owner):
    """Shared database subtransaction under the original Worker lock."""
    import procurement_schedule_policy as S
    if repository.conn is not conn:raise ValueError("Reservation repository connection mismatch")
    changed=0;budgets={}
    for r in repository.rows("schedule_old_reservations",now,now):
        owner=r["owner_user_id"]
        if owner not in budgets:budgets[owner]=S.reserve_budget(budget_for_owner(owner),False)["eligible"]
        if not budgets[owner]:continue
        n=repository._lookup("schedule_release_old_reservation",now,now,r["customer_id"]).rowcount
        if n:SV.log_change(conn,"customers",r["customer_id"],"procurement_budget_wait","manual_budget_reserved","manual_reservation_removed",reason="configured cap now shared without hidden reservation",actor=ACTOR,write_row=repository.audit_row)
        changed+=n
    return changed
