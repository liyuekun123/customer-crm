"""V3-08: shared, read-only first-touch state and atomic preparation claims.

No external request, approval, scheduling or dispatch. Existing workers own
all business execution. A lost model response must not create another draft.
"""
import datetime as dt
import json
import re
from db import now_str
import customer_lifecycle_service as CLS
import lanjing_contact_priority as PURPOSE
import prospect_product_readiness_v3 as PRODUCT
import task_gate_service as GATE

VERSION="prospect-first-touch-v3"
MARKER=re.compile(r"^agent_source=prospect:([^:\n]+):initial\s*$",re.M)
AUTO_ACTORS={"agent","daily_acquisition","worker"}
WAIT_STATES={"prospect_quota_wait","needs_human","loop_frozen","prospect_draft_running","awaiting_approval","awaiting_email_approval","awaiting_whatsapp_approval","provider_paused"}
def inbound(conn,cid,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    return bool(repo._lookup("post_inbound",*(cid,)).fetchone()
        or repo._lookup("post_inbound_events",*(cid,)).fetchone())

def communication(conn,cid,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    return inbound(conn,cid,repository=repo) or bool(repo._lookup("post_communication",*(cid,)).fetchone())

def tasks(conn,cid,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    return [dict(x) for x in repo._lookup("post_existing_tasks",*(cid,))]

def outboxes(conn,cid,*,repository=None):
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    return [(channel,dict(row)) for channel,table in (("email","email_outbox"),("whatsapp","whatsapp_outbox"))
            for row in repo._lookup("post_"+table,cid)]

def routes(conn,cid,*,repository=None):
    """Actual CRM email recipients, not just old candidate scores or MX."""
    from prospect_promotion_repository import PromotionRepository
    repo=repository or PromotionRepository(conn,dialect="sqlite")
    return sorted([dict(x) for x in repo._lookup("post_routes",*(cid,)) if PURPOSE.cold_referral_eligible(dict(x))
        and not x["is_do_not_send"] and x["email_mx"]!=0],key=PURPOSE.priority)

def official_research_route(candidate,contact):
    """Reuse only saved first-party CRM evidence; MX is not role evidence."""
    domain=PRODUCT.host(candidate.get("domain") or candidate.get("website"))
    email=str(contact.get("email") or "").strip().lower()
    source=str(contact.get("source") or "")
    if not source.startswith("Agent官网研究:"):return False
    return bool(domain and email.count("@")==1 and email.rsplit("@",1)[1]==domain
        and PRODUCT.host(source.split(":",1)[1])==domain
        and email in str(contact.get("notes") or "").lower()
        and PURPOSE.cold_referral_eligible(contact) and not contact.get("is_do_not_send")
        and contact.get("email_mx")!=0 and contact.get("email_status") not in {"hard_bounce","invalid"})

def legacy_routes(conn,candidate,cid):
    # Both selector and executor share these exact linked/same-domain routes.
    import prospect_category_promotion_service as CATEGORY
    accepted=[dict(x) for x in conn.execute("SELECT * FROM prospect_contacts WHERE candidate_id=? AND verification_status='accepted'",(candidate["id"],))]
    result=[]
    for f in routes(conn,cid):
        linked=any(CATEGORY.eligible_contact(x,candidate.get("domain") or candidate.get("website"))
            and str(x.get("email") or "").lower()==str(f.get("email") or "").lower()
            and str(f.get("notes") or "").startswith(f"Prospect {candidate['id']} / contact {x['id']}") for x in accepted)
        if f.get("email_status") in {"hard_bounce","invalid"}:continue
        if linked or official_research_route(candidate,f):result.append(f)
    return result

def v2_review_required(cid):
    import prospect_research_v2_worker as B
    return B._enabled() and B.cohort_allows(cid)

def state(conn,cid,*,task_id=None,allow_recovery=False,allow_claimed=False,repository=None):
    if repository is not None:
        from postgres_recovery_draft_preflight import RecoveryDraftPort,RecoveryClaimPort,RecoverySwapPort
        if type(repository) not in (RecoveryDraftPort,RecoveryClaimPort,RecoverySwapPort) or repository.conn is not conn or allow_recovery or allow_claimed:
            raise PermissionError("Isolated ordinary first-touch state required")
    repo=repository.procurement if repository else None
    c=repository.first_touch_customer(cid) if repository else conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
    if not c:return {"state":"missing_customer","eligible":False}
    if c["excluded"] or c["merged_into"]:return {"state":"excluded_or_merged","eligible":False}
    if inbound(conn,cid,repository=repo):return {"state":"reply_received","eligible":False}
    boxes=outboxes(conn,cid,repository=repo)
    if any(x.get("sent_at") or x.get("status") in {"sent","sent_archive_failed"} for _,x in boxes):
        return {"state":"sent","eligible":False}
    if communication(conn,cid,repository=repo):return {"state":"existing_communication","eligible":False}
    if boxes:
        if len(boxes)>1:return {"state":"multiple_outbox_history","eligible":False}
        channel,row=boxes[0];status=row["status"]
        if status=="awaiting_approval":label="awaiting_approval"
        elif status in {"approved","scheduled","sending","queued"}:label="approved_or_scheduled"
        elif status in {"failed","cancelled","rejected"}:label="outbox_terminal_review"
        else:label="outbox_review"
        return {"state":label,"eligible":False,"outbox_id":row["id"],"channel":channel,"outbox_status":status}
    guard=CLS.automatic_outreach_guard(conn,cid,repository=repository.lifecycle if repository else None)
    if not guard["allowed"]:return {"state":"lifecycle_blocked","eligible":False,"reason":guard["blocked"]}
    if PRODUCT.research_only_admission(conn,cid,repository=repository) or v2_review_required(cid):
        return {"state":"research_or_human_review_required","eligible":False}
    import prospect_post_promotion_v3 as POST
    if POST.enabled() and not POST.evidence(conn,cid,repository=repo)["ready"]:
        return {"state":"business_evidence_review","eligible":False}
    import prospect_procurement_first_v3 as PROCUREMENT_STAGE
    if PROCUREMENT_STAGE.enabled():
        procurement=PROCUREMENT_STAGE.assessment(conn,cid,repository=repo,evidence=repository.identity if repository else None)
        if procurement["scoped"] and not procurement["ready"]:
            return {"state":"procurement_research_wait","eligible":False,
                    "procurement_state":procurement["state"],"next_due_at":procurement.get("next_due_at")}
    ts=tasks(conn,cid,repository=repo)
    if len(ts)>1:return {"state":"duplicate_initial_tasks","eligible":False}
    if ts:
        t=ts[0]
        if task_id and t["id"]!=task_id:return {"state":"different_initial_task","eligible":False}
        if t["status"]!="open" or not t["is_send"]:return {"state":"initial_task_terminal_review","eligible":False,"task_id":t["id"]}
        if t["processing_state"] in WAIT_STATES and not (allow_recovery and t["processing_state"]=="needs_human"):
            return {"state":t["processing_state"],"eligible":False,"task_id":t["id"]}
        if not allow_claimed and t["lease_until"] and str(t["lease_until"])>now_str():
            return {"state":"leased","eligible":False,"task_id":t["id"]}
        if t["processing_state"]=="deferred" and str(t["next_worker_at"] or "")>now_str():
            return {"state":"retry_scheduled","eligible":False,"task_id":t["id"]}
        if repository and repository.open_task_gate(t["id"]):
            return {"state":"gate_recovery","eligible":False,"task_id":t["id"]}
        gate=None if repository else GATE.current_gate(conn,t["id"])
        if gate:
            recovery=GATE.recovery_state(gate)
            # Existing recovery worker owns all unresolved gates.
            if not allow_recovery or recovery.get("exhausted"):
                return {"state":"gate_recovery","eligible":False,"task_id":t["id"],"gate_state":recovery.get("state")}
        return {"state":"task_ready","eligible":True,"task_id":t["id"]}
    return {"state":"task_missing","eligible":True}

def claim(conn,cid,tid,*,allow_recovery=False,allow_claimed=False):
    """Called after commit, before model request. Lock and re-read all paths."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        result=state(conn,cid,task_id=tid,allow_recovery=allow_recovery,allow_claimed=allow_claimed)
        if not result["eligible"] or result["state"]!="task_ready":
            conn.rollback();return result
        changed=claim_transition(conn,cid,tid)
        conn.commit()
        return {"state":"claimed","eligible":bool(changed)}
    except Exception:
        conn.rollback();raise

def claim_transition(conn,cid,tid,*,repository=None,token=None,snapshot=None):
    """Original running-state transition; caller owns admission transaction."""
    if repository is not None:
        from postgres_recovery_draft_preflight import RecoveryClaimPort
        if type(repository) is not RecoveryClaimPort or repository.conn is not conn or not token:
            raise PermissionError("Explicit ordinary claim transaction required")
        return repository.claim_first_touch(cid,tid,token,now_str(),snapshot)
    return conn.execute("""UPDATE tasks SET processing_state='prospect_draft_running',updated_at=?
        WHERE id=? AND customer_id=? AND status='open' AND is_send=1""",(now_str(),tid,cid)).rowcount


def recheck_claim(conn,customer,contact,tid,*,channel="email",repository=None):
    """Caller holds write lock; no stale recipient/owner, reply or duplicate."""
    cid=customer["id"]
    if repository is not None:
        from postgres_recovery_draft_preflight import RecoveryDraftPort,RecoveryClaimPort,RecoverySwapPort
        if type(repository) not in (RecoveryDraftPort,RecoveryClaimPort,RecoverySwapPort) or repository.conn is not conn or channel!="email":
            raise PermissionError("Ordinary claimed task repository required")
    repo=repository.procurement if repository else None
    t=repository._read("SELECT id,status,processing_state FROM tasks WHERE id=%s AND customer_id=%s",tid,cid).fetchone() if repository else conn.execute("SELECT * FROM tasks WHERE id=? AND customer_id=?",(tid,cid)).fetchone()
    c=repository.first_touch_customer(cid) if repository else conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
    r=repository.writing_contact({"customer_id":cid,"selected_contact_id":contact["id"]}) if repository else conn.execute("SELECT * FROM contacts WHERE id=? AND customer_id=?",(contact["id"],cid)).fetchone()
    if not t or t["status"]!="open" or t["processing_state"]!="prospect_draft_running":return "claim_changed"
    if not c or c["owner_user_id"]!=customer.get("owner_user_id") or c["excluded"] or c["merged_into"]:return "owner_or_customer_changed"
    if inbound(conn,cid,repository=repo):return "reply_received"
    if communication(conn,cid,repository=repo) or outboxes(conn,cid,repository=repo) or len(tasks(conn,cid,repository=repo))!=1:return "existing_communication_or_initial_work"
    if not CLS.automatic_outreach_guard(conn,cid,repository=repository.lifecycle if repository else None)["allowed"]:return "lifecycle_changed"
    if not r or (channel=="email" and (r["email"]!=contact.get("email") or r["email_mx"]!=1 or r["verify_result"]!="通过")) or (channel=="whatsapp" and r["whatsapp"]!=contact.get("whatsapp")) or r["is_do_not_send"] or not PURPOSE.cold_referral_eligible(dict(r)):
        return "recipient_changed_or_suppressed"
    if channel=="email":
        import prospect_procurement_first_v3 as PROCUREMENT_STAGE
        if not PROCUREMENT_STAGE.admission(conn,cid,dict(r),**({"repository":repo,"evidence":repository.identity} if repository else {}))["allowed"]:
            return "procurement_recipient_changed"
    return None

def finish(conn,tid,*,state,reason=None):
    # Preserve original marker and source; a terminal claim cannot be replayed.
    import database_access as DB_ACCESS
    nl=DB_ACCESS.sql_for(conn,sqlite="char(10)",pg="chr(10)")
    conn.execute(f"""UPDATE tasks SET processing_state=?,updated_at=?,
        note=COALESCE(note,'') || CASE WHEN CAST(? AS TEXT) IS NULL THEN '' ELSE {nl}||'v3_first_touch_result='||CAST(? AS TEXT) END
        WHERE id=? AND status='open' AND processing_state='prospect_draft_running'""",
        (state,now_str(),reason,reason,tid))

def promote_next_action(conn,cid,candidate,task_id,*,actor,category_mode,research_only,repository=None):
    """Atomic conversion of the just-created research task, not a second task."""
    if actor not in AUTO_ACTORS or category_mode or research_only or v2_review_required(cid):return "research"
    import prospect_post_promotion_v3 as POST
    if POST.enabled() and not POST.evidence(conn,cid,repository=repository)["ready"]:return "research"
    import prospect_procurement_first_v3 as PROCUREMENT_STAGE
    if PROCUREMENT_STAGE.enabled():
        a=PROCUREMENT_STAGE.assessment(conn,cid,repository=repository)
        if a["scoped"] and not a["ready"]:return "research"
    if not routes(conn,cid,repository=repository):return "research"
    if repository is not None and getattr(repository,"index",False) and not getattr(conn,"_is_pg_compat",False):
        raise NotImplementedError("PostgreSQL first-touch preparation lifecycle not yet integrated")
    c=conn.execute("SELECT * FROM customers WHERE id=?",(cid,)).fetchone()
    if not c or c["excluded"] or c["merged_into"] or communication(conn,cid) or outboxes(conn,cid) or tasks(conn,cid):return "research"
    if not CLS.automatic_outreach_guard(conn,cid)["allowed"]:return "research"
    marker=f"agent_source=prospect:{candidate}:initial\nagent_channel=email\nV3-08: 仅准备待审批草稿；不得自动发送。"
    import task_rule_policy as TRP
    stamp=now_str()
    rule=TRP.normalize_task_rule(task_type="first_touch",trigger_type="due_at",trigger_at=stamp,
        max_attempts=2,requires_approval=True,auto_policy="prepare_email",worker_state="pending",next_worker_at=stamp,
        policy={"on_reply":"analyze_reply","on_no_reply":"prepare_followup","on_bounce":"disable_bounced_contact",
                "on_no_contact":"research_contact","after_max_attempts":"low_frequency","channel":"email",
                "allow_channel_switch":False,"requires_approval":True})
    conn.execute("""UPDATE tasks SET task_type='first_touch',processing_state='idle',kind='action',priority='A',
        is_send=1,requires_approval=1,action='首轮开发：核实有效联系人并准备待审批邮件',
        rule_version=?,trigger_type=?,trigger_at=?,attempt_index=?,max_attempts=?,auto_policy=?,policy_json=?,worker_state=?,
        note=?,due_date=?,next_worker_at=?,updated_at=? WHERE id=? AND customer_id=?
        AND task_type IN ('prospect_business_research_v2','prospect_post_promotion_v3')""",
        (rule["rule_version"],rule["trigger_type"],rule["trigger_at"],rule["attempt_index"],rule["max_attempts"],
         rule["auto_policy"],rule["policy_json"],rule["worker_state"],marker,stamp,stamp,stamp,task_id,cid))
    return "first_touch"

def retire_stale(conn,*,limit=20):
    """Existing normal scheduler invokes this, never the engineering agent.
    Close only open undrafted prospect initial tasks after verified replies.
    Quarantine uncertain claims, retain source notes and audit.
    """
    cutoff=(dt.datetime.fromisoformat(now_str())-dt.timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
    import database_access as DB_ACCESS
    nl=DB_ACCESS.sql_for(conn,sqlite="char(10)",pg="chr(10)")
    rows=[dict(x) for x in conn.execute("""SELECT * FROM tasks WHERE status='open'
        AND note LIKE ?
        ORDER BY updated_at,id""",("agent_source=prospect:%:initial\n%",))]
    n=0
    for t in rows:
        if n>=limit:break
        cid=t["customer_id"]
        if inbound(conn,cid) and not outboxes(conn,cid):
            GATE.resolve_gate(conn,t["id"],reason="Verified inbound reply supersedes cold first touch",actor="daily_acquisition")
            conn.execute(f"""UPDATE tasks SET status='closed',processing_state='done',is_send=0,claimed_by=NULL,claimed_at=NULL,lease_until=NULL,next_worker_at=NULL,
                done_at=?,updated_at=?,note=note||{nl}||'v3_first_touch_result=reply_received'
                WHERE id=? AND status='open'""",(now_str(),now_str(),t["id"]));n+=1
        elif t["processing_state"]=="prospect_draft_running" and str(t["updated_at"] or "")<cutoff and not outboxes(conn,cid):
            finish(conn,t["id"],state="needs_human",reason="provider_result_uncertain_after_timeout");n+=1
    return n
